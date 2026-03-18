#!/bin/bash

NEW_PASSWORD="$1"

if [[ -z "${NEW_PASSWORD}" ]]; then
    echo "Usage: /moduser.sh <new_password>"
    exit 1
fi

cd /app || exit 1
npm run reset-password -- --new-password="${NEW_PASSWORD}"
