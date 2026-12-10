#!/usr/bin/env bash
set -euo pipefail

directory=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/secrets
umask 077
mkdir -p -- "$directory"
chmod 700 -- "$directory"

for name in grafana_admin_password grafana_secret_key postgres_exporter_password; do
    if [[ ! -e "$directory/$name" ]]; then
        value=$(openssl rand -hex 32)
        printf '%s\n' "$value" > "$directory/$name"
    fi
done
for name in telegram_bot_token telegram_chat_id; do
    if [[ ! -e "$directory/$name" ]]; then
        touch -- "$directory/$name"
    fi
done
# Compose bind-mounts file secrets as-is. The parent stays private on the host,
# and the files must be readable by the distinct non-root container users.
chmod 644 -- "$directory"/{grafana_admin_password,grafana_secret_key,postgres_exporter_password,telegram_bot_token,telegram_chat_id}
