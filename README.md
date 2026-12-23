# Uptime Kuma Appbox App

This repository packages [Uptime Kuma](https://github.com/louislam/uptime-kuma) for Appbox.
It is based on the Appbox example app pattern and configured for Uptime Kuma v2.

## Files

- `appbox.yml` - Appbox app definition (metadata, ports, env, volumes, install fields)
- `Dockerfile` - wraps the upstream Uptime Kuma image with Appbox lifecycle scripts
- `entrypoint.sh` - handles fresh install, upgrade detection, callback, and startup
- `moduser.sh` - password recovery utility required by Appbox

## Runtime behavior

The first boot of an image marks the Appbox installed callback as pending. While
it is pending and the persistent setup marker `/app/data/.appbox_setup_done` is
missing, `entrypoint.sh` starts Uptime Kuma in the background on 127.0.0.1,
chooses SQLite if Uptime Kuma asks for a database, and makes sure the admin
account exists. `appbox-kuma-admin` asks Uptime Kuma over its socket.io API
(`needSetup`) whether a user exists and, if not, creates the admin from
`USERNAME` and `PASSWORD`. The credentials come from the environment, so any
characters `complexPassword` allows work. Uptime Kuma listens on its public
address only after setup is done.

- **Fresh install:** the admin is created, logs in, and the marker is written.
  `/app/data/.appbox_install_pending` marks the volume until then. A start that
  finds it discards the unfinished database and sets up a new one.
- **First update of an install made before the marker existed:** Uptime Kuma
  already has a user, so nothing is created and only the marker is written.
- **Restart part-way through first boot:** setup runs again.
- **Admin setup fails** (Uptime Kuma refuses the account, never answers, or has
  an admin that `USERNAME` and `PASSWORD` do not log in): the
  install fails closed. No marker is written, no callback is sent, the pending
  flag stays and the container exits 1, so the setup page is never served.
  Docker restarts it (`unless-stopped`) and setup runs again.
- **Restart after setup:** Uptime Kuma starts directly.

`appbox-installed-callback` sends the pending callback in the background once
Uptime Kuma answers:

- `https://api.cylo.net/v1/apps/installed/${INSTANCE_ID}`

Uptime Kuma starts whether or not the callback is accepted. Network errors, 408, 429
and 5xx are retried with backoff; any other status (for example 401 when the instance
is no longer waiting for a callback) is logged once and not retried.

For local development, set `SKIP_APPBOX_CALLBACK=1` to skip the callback.
`tests/test-installed-callback.sh` tests the helper and the entrypoint (with a stub
`appbox-kuma-admin`) against a local mock API (bash, curl and python3; no Docker).
`scripts/release-gate.py <image>` is the builder release gate: fresh install with a
special-character password, restart, a killed setup that finishes on the next start,
an unfinished install that has another admin, upgrades from the previous releases on
the same volume, password reset, and a rejected admin that fails closed and is
retried. On every first start it checks that the container's own address accepts no
connection until the setup marker exists.

## Local test

Build:

```bash
docker build -t uptime-kuma-appbox .
```

Fresh install:

```bash
docker volume create uptime-kuma-data
docker run --rm \
  -e USERNAME=admin \
  -e PASSWORD='TestPass123!' \
  -e INSTANCE_ID=test-local \
  -e SKIP_APPBOX_CALLBACK=1 \
  -v uptime-kuma-data:/app/data \
  -p 3001:3001 \
  uptime-kuma-appbox
```

Password recovery test:

```bash
docker exec <container_name> /moduser.sh "NewPassword456!"
```

## Notes

- Main app process runs as UID/GID `1000:1000`.
- Persistent data is stored in `/app/data`.
- Internal service port is `3001`.
