#!/bin/bash

# No `set -x`: traced commands would put the installed-callback token and other
# secrets in the container log.

CONFIG_FLAG="/etc/app_configured"
DATA_DIR="/app/data"
SETUP_MARKER="${DATA_DIR}/.appbox_setup_done"
# In the volume from a new install's first start until its admin is confirmed
# to be the owner's, so an interrupted setup is not taken for an older install.
INSTALL_PENDING="${DATA_DIR}/.appbox_install_pending"
APP_USER="1000:1000"
LOCAL_URL="http://localhost:3001"
READY_URL="${LOCAL_URL}/api/entry-page"
CALLBACK_PENDING_FLAG="/etc/appbox_callback_pending"
CALLBACK_HELPER="/usr/local/bin/appbox-installed-callback"
KUMA_ADMIN="/usr/local/bin/appbox-kuma-admin"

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

# Uptime Kuma 2 serves a database setup page until a database is chosen; its
# /api/entry-page then answers {"type":"setup-database"}. Choose SQLite if it
# asks, then wait for the main server.
ensure_database() {
    local attempts=90
    local i=0
    local info page

    while [[ "${i}" -lt "${attempts}" ]]; do
        page=$(curl -sf "${READY_URL}" 2>/dev/null)
        if [[ -n "${page}" && "${page}" != *'"setup-database"'* ]]; then
            return 0
        fi

        info=$(curl -sf "${LOCAL_URL}/setup-database-info" 2>/dev/null)
        if [[ "${info}" == *'"needSetup":true'* && "${info}" != *'"runningSetup":true'* ]]; then
            curl -fsS -o /dev/null \
                -H "Content-Type: application/json" \
                -X POST "${LOCAL_URL}/setup-database" \
                --data '{"dbConfig":{"type":"sqlite"}}' 2>/dev/null
        fi

        i=$((i + 1))
        sleep 2
    done

    echo "ERROR: Uptime Kuma did not finish starting"
    return 1
}

# Create the admin account from USERNAME and PASSWORD. Returns 0 once Uptime
# Kuma reports a user and, on a new install, that user logs in with USERNAME
# and PASSWORD. An install made before SETUP_MARKER existed keeps its admin
# as it is. Only Uptime Kuma's needSetup answer decides that an admin exists:
# a refused setup while it still needs one means the account was rejected.
ensure_admin_user() {
    local attempts=30
    local i=0
    local result

    while [[ "${i}" -lt "${attempts}" ]]; do
        case "$("${KUMA_ADMIN}" need-setup 2>/dev/null)" in
            false)
                if [[ ! -f "${INSTALL_PENDING}" ]]; then
                    echo "Uptime Kuma already has an admin account, skipping admin creation"
                    return 0
                fi
                result=$("${KUMA_ADMIN}" login 2>/dev/null)
                if [[ "${result}" == "ok" ]]; then
                    echo "The admin login works"
                    return 0
                fi
                if [[ "${result}" == "rejected" ]]; then
                    echo "ERROR: Uptime Kuma's admin account is not the owner's"
                    return 1
                fi
                ;;
            true)
                result=$("${KUMA_ADMIN}" setup 2>/dev/null)
                if [[ "${result}" == "ok" ]]; then
                    echo "Admin user created successfully"
                    [[ -f "${INSTALL_PENDING}" ]] || return 0
                fi
                if [[ "${result}" == "rejected" && "$("${KUMA_ADMIN}" need-setup 2>/dev/null)" == "true" ]]; then
                    echo "ERROR: Uptime Kuma rejected the admin account and still has no admin"
                    return 1
                fi
                ;;
        esac

        i=$((i + 1))
        sleep 2
    done

    echo "ERROR: Uptime Kuma still has no admin account after ${attempts} attempts"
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
fi

# Setup runs while the callback is pending and SETUP_MARKER is missing: on a
# fresh install, after a restart part-way through it, after a failed attempt,
# and once on the first update of an install made before the marker existed
# (where it only finds the existing admin). It listens on 127.0.0.1 only.
# Without the owner's admin it fails closed: no marker, no callback, and the
# container exits so Uptime Kuma is not left serving its open setup page.
# Docker restarts it (unless-stopped) and setup runs again.
if [[ -f "${CALLBACK_PENDING_FLAG}" && ! -f "${SETUP_MARKER}" ]]; then
    echo "Setting up Uptime Kuma..."

    if [[ -f "${INSTALL_PENDING}" ]]; then
        # An earlier attempt did not finish. Uptime Kuma cannot resume a
        # half-created database, so start again with a new one.
        rm -f "${DATA_DIR}"/kuma.db* "${DATA_DIR}/db-config.json"
    elif [[ ! -e "${DATA_DIR}/kuma.db" && ! -e "${DATA_DIR}/db-config.json" ]]; then
        touch "${INSTALL_PENDING}"
    fi

    UPTIME_KUMA_HOST=127.0.0.1 gosu "${APP_USER}" "$@" &
    APP_PID=$!

    if ensure_database && ensure_admin_user; then
        gosu "${APP_USER}" touch "${SETUP_MARKER}"
        rm -f "${INSTALL_PENDING}"
    fi

    kill "${APP_PID}" 2>/dev/null || true
    wait "${APP_PID}" 2>/dev/null || true

    if [[ ! -f "${SETUP_MARKER}" ]]; then
        echo "ERROR: admin setup failed; the install is not reported as finished. It is retried on the next start."
        exit 1
    fi
else
    echo "Existing setup found, skipping admin creation"
fi

if [[ -f "${CALLBACK_PENDING_FLAG}" ]]; then
    send_pending_callback &
fi

exec gosu "${APP_USER}" "$@"
