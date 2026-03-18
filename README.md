# Uptime Kuma Appbox App

This repository packages [Uptime Kuma](https://github.com/louislam/uptime-kuma) for Appbox.
It is based on the Appbox example app pattern and configured for Uptime Kuma v2.

## Files

- `appbox.yml` - Appbox app definition (metadata, ports, env, volumes, install fields)
- `Dockerfile` - wraps the upstream Uptime Kuma image with Appbox lifecycle scripts
- `entrypoint.sh` - handles fresh install, upgrade detection, callback, and startup
- `moduser.sh` - password recovery utility required by Appbox

## Runtime behavior

`entrypoint.sh` supports three startup states:

1. Fresh install (`/app/data/kuma.db` missing): starts app, creates admin via setup API, then restarts cleanly.
2. Upgrade (`/app/data/kuma.db` exists, `/etc/app_configured` missing): skips admin creation and continues.
3. Restart (`/etc/app_configured` exists): starts directly.

After setup, it posts the Appbox install callback to:

- `https://api.cylo.net/v1/apps/installed/${INSTANCE_ID}`

For local development only, set `SKIP_APPBOX_CALLBACK=1` to avoid waiting on the callback loop.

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
