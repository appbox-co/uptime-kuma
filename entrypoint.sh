#!/bin/bash

set -x

CONFIG_FLAG="/etc/app_configured"
DATA_DB="/app/data/kuma.db"
APP_USER="1000:1000"
LOCAL_URL="http://localhost:3001"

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

callback_installed() {
    if [[ "${SKIP_APPBOX_CALLBACK:-0}" == "1" ]]; then
        echo "Skipping Appbox callback because SKIP_APPBOX_CALLBACK=1"
        return 0
    fi

    local callback_url="https://api.cylo.net/v1/apps/installed/${INSTANCE_ID}"
    local headers=(
        -H "Accept: application/json"
        -H "Content-Type:application/json"
    )

    if [[ -n "${CALLBACK_TOKEN:-}" ]]; then
        headers+=(-H "Authorization: Bearer ${CALLBACK_TOKEN}")
    fi

    until curl -fsS -o /dev/null "${headers[@]}" -X POST "${callback_url}"; do
        sleep 5
    done
}

if [[ ! -f "${CONFIG_FLAG}" ]]; then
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

    callback_installed
fi

exec gosu "${APP_USER}" "$@"
