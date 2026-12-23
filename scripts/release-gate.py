#!/usr/bin/env python3
"""Disposable builder tests for the exact Uptime Kuma release image."""
import atexit
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

EXPECTED = 'repo.cylo.net/uptime-kuma:2.2.1-2'
# The releases that instances run. "2" writes no setup marker.
PREVIOUS = ['repo.cylo.net/uptime-kuma:2.2.1-1', 'repo.cylo.net/uptime-kuma:2']
KUMA_VERSION = '2.2.1'
RUN = 'uptime-kuma-release-' + secrets.token_hex(6)
LABEL = 'appbox.release-gate=' + RUN
# The builder's cleanup rules: label everything with the job id when given.
JOB = os.environ.get('CYLO_JOB', '')
JOB_LABELS = ['--label', 'cylo.job=' + JOB] if re.fullmatch(r'[A-Za-z0-9]{1,32}', JOB) else []
USERNAME = 'gateadmin'
# complexPassword allows " \ ' and $; the fresh install must cope with them.
PASSWORD = secrets.token_urlsafe(24) + ' "\\\'$!aA1'
# The previous image's moduser and setup are not under test, so the upgrade
# baseline uses a URL-safe password.
BASELINE_PASSWORD = secrets.token_urlsafe(24) + '!aA1'
WEAK_PASSWORD = 'weak'   # Uptime Kuma refuses it as too weak
CALLBACK_PORT = '18080'
CALLBACK_TOKEN = secrets.token_hex(20)
CALLBACK_INSTANCE = 'gate' + secrets.token_hex(4)
MARKER = '/app/data/.appbox_setup_done'
INSTALL_PENDING = '/app/data/.appbox_install_pending'
# Mock Appbox API inside the candidate container: logs each installed
# callback's path and X-Cylo-Callback-Token, answers 200.
CALLBACK_MOCK = r'''
import http.server, json, sys
log = sys.argv[2]
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length:
            self.rfile.read(length)
        with open(log, 'a') as f:
            f.write(json.dumps({'path': self.path, 'token': self.headers.get('X-Cylo-Callback-Token', '')}) + '\n')
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()
'''
# Log in over Uptime Kuma's socket.io API with KUMA_USER / KUMA_PASS from the
# environment; prints "ok" or "fail".
LOGIN = r'''
const { io } = require(require.resolve('socket.io-client', { paths: ['/app'] }));
const s = io('http://localhost:3001', { reconnection: false, timeout: 30000 });
const t = setTimeout(() => process.exit(1), 30000);
s.on('connect_error', () => process.exit(1));
s.on('connect', () => s.emit('login', { username: process.env.KUMA_USER, password: process.env.KUMA_PASS, token: '' },
    (res) => { clearTimeout(t); console.log(res && res.ok ? 'ok' : 'fail'); s.close(); process.exit(0); }));
'''
STOP_TIMEOUT = 1200
containers, volumes = [], []


def command(args, data=None, timeout=120, env=None):
    p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout, env=env)
    if p.returncode:
        raise RuntimeError('Command failed: ' + ' '.join(args[:3]) + ' exit=' + str(p.returncode))
    return p.stdout.strip()


def cleanup():
    for name in reversed(containers):
        p = subprocess.run(['docker', 'inspect', '--format', '{{index .Config.Labels "appbox.release-gate"}}', name], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip() == RUN:
            subprocess.run(['docker', 'rm', '-fv', name], capture_output=True)
    for name in volumes:
        p = subprocess.run(['docker', 'volume', 'inspect', '--format', '{{index .Labels "appbox.release-gate"}}', name], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip() == RUN:
            subprocess.run(['docker', 'volume', 'rm', name], capture_output=True)


def failure_diagnostics():
    for name in containers:
        p = subprocess.run(['docker', 'logs', '--tail', '80', name], capture_output=True, text=True)
        lines = []
        for line in (p.stdout + p.stderr).splitlines():
            if not re.search(r'error|fatal|warn|admin|setup|ready|started|listening', line, re.I):
                continue
            if re.search(r'password|token|cookie|authorization|https?://', line, re.I):
                continue
            lines.append(re.sub(r'[A-Za-z0-9_+/=-]{40,}', '[REDACTED]', line)[:400])
        if lines:
            print(name + ' filtered diagnostics:\n' + '\n'.join(lines[-20:]), file=sys.stderr)


atexit.register(cleanup)


class SetupProbe(threading.Thread):
    """Asks a container's own address, the one the Appbox proxy connects to,
    over and over whether Uptime Kuma's setup is open.

    seen counts the answers: "closed" (nothing listens), "open" (the database
    or admin setup page), "done" (it has an admin) and "busy" (no clear answer).
    """

    def __init__(self, name):
        super().__init__(daemon=True)
        self.name_, self.seen, self.stopping = name, {}, threading.Event()
        self.start()

    def run(self):
        while not self.stopping.is_set():
            answer = self.ask()
            self.seen[answer] = self.seen.get(answer, 0) + 1
            time.sleep(0.02)

    def ask(self):
        ip = subprocess.run(['docker', 'inspect', '--format', '{{.NetworkSettings.Networks.bridge.IPAddress}}',
                             self.name_], capture_output=True, text=True).stdout.strip()
        if not ip or ip == 'invalid IP':
            return 'closed'
        self.base = 'http://' + ip + ':3001'
        try:
            if 'setup-database' in self.http('/api/entry-page'):
                return 'open'
            # needSetup over socket.io's polling transport: open a session,
            # join the default namespace, emit, and read until the reply.
            session = '/socket.io/?EIO=4&transport=polling'
            session += '&sid=' + json.loads(self.http(session)[1:])['sid']
            self.http(session, b'40')
            self.http(session, b'420["needSetup"]')
            for _ in range(5):
                reply = re.search(r'430\[(true|false)\]', self.http(session))
                if reply:
                    return 'open' if reply.group(1) == 'true' else 'done'
            return 'busy'
        except urllib.error.HTTPError:
            return 'busy'
        except urllib.error.URLError as error:
            return 'closed' if isinstance(error.reason, ConnectionRefusedError) else 'busy'
        except OSError:
            return 'busy'

    def http(self, path, data=None):
        request = urllib.request.Request(self.base + path, data=data, headers={'Content-Type': 'text/plain'})
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.read().decode()

    def finish(self, *expected):
        self.stopping.set()
        self.join()
        if 'closed' not in self.seen or not set(expected) <= set(self.seen) or (
                'open' in self.seen) != ('open' in expected):
            raise RuntimeError(self.name_ + ' setup probe saw ' + str(self.seen) + ', expected ' + str(expected))
        print('PASS setup probe ' + self.name_[len(RUN) + 1:] + ': ' + str(self.seen), flush=True)


def volume(phase):
    name = RUN + '-' + phase + '-data'
    command(['docker', 'volume', 'create', '--label', LABEL] + JOB_LABELS + [name])
    volumes.append(name)
    return name


def launch(phase, image, data, password, callback_log=None, username=USERNAME):
    # Candidate phases send the installed callback to a mock API inside the
    # container. The previous image posts to the live API in a loop, so its
    # callback stays disabled.
    name = RUN + '-' + phase
    containers.append(name)
    args = ['docker', 'run', '-d', '--platform', 'linux/amd64', '--name', name, '--label', LABEL] + JOB_LABELS + [
            '--memory', '1g', '-p', '127.0.0.1::3001', '-e', 'USERNAME=' + username, '-e', 'PASSWORD',
            '-e', 'UPTIME_KUMA_HOST=0.0.0.0', '-e', 'UPTIME_KUMA_PORT=3001', '-e', 'VIRTUAL_PORT=3001',
            '-v', data + ':/app/data']
    if callback_log:
        args += ['-e', 'INSTANCE_ID=' + CALLBACK_INSTANCE, '-e', 'CALLBACK_TOKEN',
                 '-e', 'APPBOX_CALLBACK_BASE=http://127.0.0.1:' + CALLBACK_PORT]
    else:
        args += ['-e', 'SKIP_APPBOX_CALLBACK=1', '-e', 'INSTANCE_ID=' + RUN]
    command(args + [image], env={**os.environ, 'PASSWORD': password, 'CALLBACK_TOKEN': CALLBACK_TOKEN})
    if callback_log:
        start_callback_mock(name, callback_log)
    return name


def start_callback_mock(name, log):
    subprocess.run(['docker', 'exec', '-d', '-u', '1000:1000', name, 'python3', '-c', CALLBACK_MOCK, CALLBACK_PORT, log],
                   capture_output=True)


def callbacks(name, log):
    p = subprocess.run(['docker', 'cp', name + ':' + log, '-'], capture_output=True)
    if p.returncode:
        return []
    # docker cp - writes a tar stream; the log is the only member.
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        member = tar.next()
        text = tar.extractfile(member).read().decode() if member else ''
    return [json.loads(line) for line in text.splitlines()]


def expect_callbacks(name, log, count, settle=20):
    deadline = time.monotonic() + 180
    while count and len(callbacks(name, log)) < count and time.monotonic() < deadline:
        time.sleep(3)
    time.sleep(settle)
    seen = callbacks(name, log)
    if len(seen) != count:
        raise RuntimeError('Expected ' + str(count) + ' installed callback(s), saw ' + str(len(seen)))
    for entry in seen:
        if entry['path'] != '/v1/apps/installed/' + CALLBACK_INSTANCE or entry['token'] != CALLBACK_TOKEN:
            raise RuntimeError('Installed callback had the wrong path or token')


def login(name, password, username=USERNAME):
    p = subprocess.run(['docker', 'exec', '-i', '-u', '1000:1000', '-e', 'KUMA_USER=' + username, '-e', 'KUMA_PASS',
                        name, 'node', '-'], input=LOGIN, capture_output=True, text=True, timeout=60,
                       env={**os.environ, 'KUMA_PASS': password})
    return p.stdout.strip() if p.returncode == 0 else 'error'


def processes(name):
    # The slim base image has no ps; docker top lists the container's
    # processes (the builder runs Docker without user namespaces) and needs a
    # pid column. Uptime Kuma renames its process to "uptime-kuma".
    return [line.split() for line in command(['docker', 'top', name, '-o', 'pid,uid,comm']).splitlines()[1:]]


def wait_ready(name, password, candidate=True, username=USERNAME):
    # A candidate first runs a temporary Uptime Kuma for setup; wait until the
    # entrypoint has exec'd the real one (and written the setup marker).
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        state = command(['docker', 'inspect', '--format', '{{.State.Status}}', name])
        if state != 'running':
            raise RuntimeError(name + ' state=' + state)
        page = subprocess.run(['docker', 'exec', name, 'curl', '-sf', 'http://localhost:3001/api/entry-page'],
                              capture_output=True, text=True).stdout
        finished = not candidate or (
            not any(row[-1] == 'entrypoint.sh' for row in processes(name)) and has_marker(name))
        if '"entryPage"' in page and finished and login(name, password, username) == 'ok':
            return
        time.sleep(3)
    raise RuntimeError(name + ' failed readiness/login within 600 seconds')


def has_marker(name_or_volume, is_volume=False):
    if is_volume:
        p = subprocess.run(['docker', 'run', '--rm', '--label', LABEL] + JOB_LABELS + [
                            '-v', name_or_volume + ':/app/data', '--entrypoint', 'test', EXPECTED, '-f', MARKER],
                           capture_output=True)
    else:
        p = subprocess.run(['docker', 'exec', name_or_volume, 'test', '-f', MARKER], capture_output=True)
    return p.returncode == 0


def secrets_absent_from_log(name):
    p = subprocess.run(['docker', 'logs', name], capture_output=True, text=True)
    output = p.stdout + p.stderr
    # The first characters are letters and digits, so escaping cannot hide them.
    if any(secret[:20] in output for secret in (PASSWORD, BASELINE_PASSWORD, CALLBACK_TOKEN)):
        raise RuntimeError('A credential appeared in the container log')


def verify_runtime(name):
    version = command(['docker', 'exec', name, 'node', '-p', 'require("/app/package.json").version'])
    if version != KUMA_VERSION:
        raise RuntimeError('Unexpected Uptime Kuma version ' + version)
    kuma = [row for row in processes(name) if row[-1] in ('uptime-kuma', 'node')]
    if not kuma or any(row[1] != '1000' for row in kuma):
        raise RuntimeError('Uptime Kuma is not running as UID 1000')
    print('PASS runtime: Uptime Kuma ' + version + ' running as UID 1000', flush=True)


def wait_exit(name, failures):
    # The candidate exits once admin setup has failed closed.
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        state = command(['docker', 'inspect', '--format', '{{.State.Status}} {{.State.ExitCode}}', name])
        logs = subprocess.run(['docker', 'logs', name], capture_output=True, text=True)
        seen = (logs.stdout + logs.stderr).count('ERROR: admin setup failed')
        if state.startswith('exited') and seen >= failures:
            if state != 'exited 1':
                raise RuntimeError(name + ' ended as ' + state + ' after a rejected admin')
            return
        time.sleep(3)
    raise RuntimeError(name + ' did not fail closed within 600 seconds')


def upgrade(previous):
    # The first start of the new image on a volume that the previous one used.
    # An install without a setup marker keeps its admin and gets the marker.
    tag = previous.rsplit(':', 1)[1]
    command(['docker', 'pull', previous], timeout=900)
    old_id = command(['docker', 'image', 'inspect', '--format', '{{index .RepoDigests 0}}', previous])
    print('Previous image: ' + old_id, flush=True)
    data = volume('upgrade-' + tag)
    probe = SetupProbe(RUN + '-baseline-' + tag)
    old = launch('baseline-' + tag, old_id, data, BASELINE_PASSWORD)
    wait_ready(old, BASELINE_PASSWORD, candidate=False)
    time.sleep(5)
    probe.finish('closed', 'open', 'done')   # the control for the probe
    command(['docker', 'stop', '-t', '30', old], timeout=STOP_TIMEOUT)
    marked = has_marker(data, is_volume=True)
    log = '/tmp/gate-callback-upgrade.log'
    probe = SetupProbe(RUN + '-upgrade-' + tag)
    upgraded = launch('upgrade-' + tag, EXPECTED, data, BASELINE_PASSWORD, log)
    wait_ready(upgraded, BASELINE_PASSWORD)
    probe.finish('closed', 'done')
    logs = subprocess.run(['docker', 'logs', upgraded], capture_output=True, text=True)
    message = 'Existing setup found' if marked else 'Uptime Kuma already has an admin account'
    if message not in logs.stdout + logs.stderr:
        raise RuntimeError('Upgrade did not recognise the existing admin')
    if not has_marker(upgraded):
        raise RuntimeError('Setup marker missing after the upgrade')
    expect_callbacks(upgraded, log, 1)
    verify_runtime(upgraded)
    secrets_absent_from_log(upgraded)
    print('PASS ' + tag + ' to ' + EXPECTED.rsplit(':', 1)[1] +
          ' upgrade: existing admin kept, setup marker, login works, exactly one callback', flush=True)
    return upgraded


def main():
    if len(sys.argv) != 2 or sys.argv[1] != EXPECTED:
        raise RuntimeError('Unexpected image reference')
    if command(['docker', 'image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', EXPECTED]) != 'linux/amd64':
        raise RuntimeError('Incorrect image architecture')
    tests = Path(__file__).resolve().parent.parent / 'tests' / 'test-installed-callback.sh'
    result = subprocess.run(['bash', str(tests)], capture_output=True, text=True, timeout=900)
    if result.returncode:
        print(result.stdout[-3000:], file=sys.stderr, flush=True)
        raise RuntimeError('tests/test-installed-callback.sh failed')
    print('PASS tests/test-installed-callback.sh', flush=True)

    # Fresh install with a password containing " \ ' $ and a space.
    fresh_data = volume('fresh')
    probe = SetupProbe(RUN + '-fresh')
    fresh = launch('fresh', EXPECTED, fresh_data, PASSWORD, '/tmp/gate-callback-fresh.log')
    wait_ready(fresh, PASSWORD)
    probe.finish('closed', 'done')
    if not has_marker(fresh):
        raise RuntimeError('Setup marker missing after a fresh install')
    expect_callbacks(fresh, '/tmp/gate-callback-fresh.log', 1)
    verify_runtime(fresh)
    print('PASS fresh install: admin password with " \\ \' $ and a space logs in, setup marker, exactly one installed callback', flush=True)

    command(['docker', 'restart', '-t', '30', fresh], timeout=STOP_TIMEOUT)
    start_callback_mock(fresh, '/tmp/gate-callback-restart.log')
    wait_ready(fresh, PASSWORD)
    expect_callbacks(fresh, '/tmp/gate-callback-restart.log', 0, settle=30)
    secrets_absent_from_log(fresh)
    print('PASS restart: login works, no second callback, no credentials in the log', flush=True)
    command(['docker', 'stop', '-t', '30', fresh], timeout=STOP_TIMEOUT)

    # The same volume as an install that has not finished, with another owner:
    # the admin it already has must not survive.
    command(['docker', 'run', '--rm', '--label', LABEL] + JOB_LABELS + ['-v', fresh_data + ':/app/data',
             '--entrypoint', 'sh', EXPECTED, '-c', 'rm ' + MARKER + ' && touch ' + INSTALL_PENDING])
    probe = SetupProbe(RUN + '-other')
    other = launch('other', EXPECTED, fresh_data, PASSWORD, '/tmp/gate-callback-other.log', username='someoneelse')
    wait_ready(other, PASSWORD, username='someoneelse')
    probe.finish('closed', 'done')
    if login(other, PASSWORD) != 'fail':
        raise RuntimeError('An admin from before the install finished still logs in')
    expect_callbacks(other, '/tmp/gate-callback-other.log', 1)
    print('PASS unfinished install with another admin: only the owner logs in, exactly one callback', flush=True)

    # Killed during setup: the next start finishes it.
    probe = SetupProbe(RUN + '-interrupted')
    interrupted = launch('interrupted', EXPECTED, volume('interrupted'), PASSWORD, '/tmp/gate-callback-interrupted.log')
    while subprocess.run(['docker', 'exec', interrupted, 'test', '-s', '/app/data/kuma.db'], capture_output=True).returncode:
        time.sleep(0.1)
    command(['docker', 'kill', interrupted])
    if subprocess.run(['docker', 'cp', interrupted + ':' + INSTALL_PENDING, '-'], capture_output=True).returncode:
        raise RuntimeError('Setup finished before the container was killed')
    command(['docker', 'start', interrupted])
    start_callback_mock(interrupted, '/tmp/gate-callback-interrupted.log')
    wait_ready(interrupted, PASSWORD)
    probe.finish('closed', 'done')
    expect_callbacks(interrupted, '/tmp/gate-callback-interrupted.log', 1)
    secrets_absent_from_log(interrupted)
    print('PASS setup killed part-way: the next start finishes it, login works, exactly one callback', flush=True)

    upgraded = [upgrade(previous) for previous in PREVIOUS][0]

    new_password = secrets.token_urlsafe(24) + '"\\\'$!bB2'
    command(['docker', 'exec', upgraded, '/moduser.sh', new_password], timeout=300)
    if login(upgraded, new_password) != 'ok' or login(upgraded, BASELINE_PASSWORD) != 'fail':
        raise RuntimeError('Password reset did not replace the old password')
    print('PASS password reset: new login succeeds, old login rejected', flush=True)
    command(['docker', 'stop', '-t', '30', upgraded], timeout=STOP_TIMEOUT)

    # Uptime Kuma refuses the admin account: the install must fail closed and
    # retry on the next start, and a container re-created on the same volume
    # with valid details finishes it.
    data = volume('rejected')
    probe = SetupProbe(RUN + '-rejected')
    rejected = launch('rejected', EXPECTED, data, WEAK_PASSWORD, '/tmp/gate-callback-rejected.log')
    wait_exit(rejected, 1)
    if has_marker(data, is_volume=True):
        raise RuntimeError('Setup marker written without an admin account')
    if callbacks(rejected, '/tmp/gate-callback-rejected.log'):
        raise RuntimeError('Installed callback sent without an admin account')
    if subprocess.run(['docker', 'cp', rejected + ':/etc/appbox_callback_pending', '-'], capture_output=True).returncode:
        raise RuntimeError('Pending callback flag lost after a rejected admin')
    print('PASS rejected admin: container exited 1, no marker, no callback, pending flag kept', flush=True)
    command(['docker', 'start', rejected])
    wait_exit(rejected, 2)
    probe.finish('closed')
    if has_marker(data, is_volume=True):
        raise RuntimeError('Setup marker written after a second rejected attempt')
    secrets_absent_from_log(rejected)
    print('PASS rejected admin after restart: setup retried and failed closed again', flush=True)

    retried = launch('retried', EXPECTED, data, PASSWORD, '/tmp/gate-callback-retried.log')
    wait_ready(retried, PASSWORD)
    logs = subprocess.run(['docker', 'logs', retried], capture_output=True, text=True)
    if 'Admin user created successfully' not in logs.stdout + logs.stderr:
        raise RuntimeError('Re-created container did not create the admin')
    if not has_marker(retried):
        raise RuntimeError('Setup marker missing after the retried install')
    expect_callbacks(retried, '/tmp/gate-callback-retried.log', 1)
    secrets_absent_from_log(retried)
    print('PASS re-created after a rejected admin: admin created, login works, marker, exactly one callback', flush=True)

    spec = importlib.util.spec_from_file_location('registry_check', Path(__file__).with_name('registry-check.py'))
    registry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(registry)
    registry.registry_absent(EXPECTED)
    print('Release gate passed for ' + EXPECTED, flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('RELEASE GATE FAILED: ' + str(error), file=sys.stderr, flush=True)
        failure_diagnostics()
        sys.exit(1)
