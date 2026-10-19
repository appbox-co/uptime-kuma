#!/bin/bash

set -x

CONFIG_FLAG="/etc/app_configured"
DATA_DB="/app/data/kuma.db"
APP_USER="1000:1000"
LOCAL_URL="http://localhost:3001"
READY_URL="${LOCAL_URL}/api/entry-page"
CALLBACK_PENDING_FLAG="/etc/appbox_callback_pending"
CALLBACK_HELPER="/usr/local/bin/appbox-installed-callback"

wait_for_http() {
    local url="$1"
    local attempts="${2:-60}"
    local sleep_seconds="${3:-2}"
    local i=0

    until curl -sf "${url}" >/dev/null 2>&1; do
        i=$((i + 1))
        if [[ "${i}" -ge "${attempts}" ]]; then
            echo "Timed out waiting for ${url}"
            return 1
        fi
        sleep "${sleep_seconds}"
    done
}

setup_sqlite_database() {
    wait_for_http "${LOCAL_URL}/setup-database-info" 90 2 || return 1

    curl -fsS -o /dev/null \
        -H "Content-Type: application/json" \
        -X POST "${LOCAL_URL}/setup-database" \
        --data '{"dbConfig":{"type":"sqlite"}}'
}

create_admin_user() {
    local attempts=30
    local sleep_seconds=2
    local i=0

    while [[ "${i}" -lt "${attempts}" ]]; do
        node -e "
const { io } = require('socket.io-client');
const socket = io('${LOCAL_URL}', { reconnection: false, timeout: 30000 });

socket.on('connect', () => {
    socket.emit('setup', process.env.USERNAME, process.env.PASSWORD, (res) => {
        if (!res.ok) {
            console.error('Setup failed:', res.msg);
        } else {
            console.log('Admin user created successfully');
        }
        socket.disconnect();
        process.exit(res.ok ? 0 : 1);
    });
});

socket.on('connect_error', (err) => {
    console.error('Socket connection failed:', err.message);
    process.exit(1);
});
"
        if [[ $? -eq 0 ]]; then
            return 0
        fi

        i=$((i + 1))
        sleep "${sleep_seconds}"
    done

    return 1
}

# Send the pending installed callback once the app answers. This runs in the
# background: the API rejects a callback for an instance that is no longer
# waiting for one (401 after a migration or after the platform called back),
# and waiting for it in front of `exec` used to keep Uptime Kuma down.
send_pending_callback() {
    set +e

    if ! wait_for_http "${READY_URL}" 150 2; then
        echo "WARNING: Uptime Kuma did not answer ${READY_URL}; sending the installed callback anyway."
    fi

    "${CALLBACK_HELPER}"
    rm -f "${CALLBACK_PENDING_FLAG}"
}

if [[ ! -f "${CONFIG_FLAG}" ]]; then
    # Pending first: a container that stops before CONFIG_FLAG exists still
    # sends the callback on its next start.
    touch "${CALLBACK_PENDING_FLAG}"
    touch "${CONFIG_FLAG}"

    if [[ ! -f "${DATA_DB}" ]]; then
        echo "Fresh install detected, bootstrapping Uptime Kuma..."

        gosu "${APP_USER}" "$@" &
        APP_PID=$!

        if ! setup_sqlite_database; then
            echo "WARNING: Failed to initialize SQLite database via /setup-database."
        fi

        # After DB config, Kuma restarts into the main server process.
        wait_for_http "${LOCAL_URL}/api/entry-page" 90 2 || true

        if ! create_admin_user; then
            echo "WARNING: Admin setup failed. Manual setup may be required."
        fi

        kill "${APP_PID}" 2>/dev/null || true
        wait "${APP_PID}" 2>/dev/null || true
    else
        echo "Upgrade detected: existing data found at ${DATA_DB}"
        echo "Skipping user creation."
    fi
fi

if [[ -f "${CALLBACK_PENDING_FLAG}" ]]; then
    send_pending_callback &
fi

exec gosu "${APP_USER}" "$@"
