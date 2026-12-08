#!/bin/sh
set -eu

if [ ! -s /run/secrets/grafana_admin_password ] || [ ! -s /run/secrets/grafana_secret_key ]; then
    echo 'Grafana admin password and encryption key must be configured' >&2
    exit 1
fi

umask 077
mkdir -p "$GF_PATHS_PROVISIONING"
cp -R /etc/alttab/provisioning/. "$GF_PATHS_PROVISIONING/"

token=$(cat /run/secrets/telegram_bot_token)
chat_id=$(cat /run/secrets/telegram_chat_id)
if [ -z "$token" ] && [ -z "$chat_id" ]; then
    cp /etc/alttab/notifications-disabled.yml "$GF_PATHS_PROVISIONING/alerting/notifications.yml"
elif [ "$(printf '%s\n' "$token" | grep -Ex '[0-9]+:[A-Za-z0-9_-]+')" = "$token" ] &&
     [ "$(printf '%s\n' "$chat_id" | grep -Ex -- '-?[0-9]+')" = "$chat_id" ] &&
     [ -n "$token" ] && [ -n "$chat_id" ]; then
    # Grafana's provisioning interpolation coerces numeric chat IDs to YAML integers.
    printf '%s\n' "$token" "$chat_id" | awk '
        NR == FNR { secret[NR] = $0; next }
        { sub(/@TELEGRAM_TOKEN@/, secret[1]); sub(/@TELEGRAM_CHAT@/, secret[2]); print }
    ' - /etc/alttab/notifications-telegram.yml > "$GF_PATHS_PROVISIONING/alerting/notifications.yml"
else
    echo 'Configure both Telegram alert secrets or leave both empty' >&2
    exit 1
fi

umask 022
exec /run.sh "$@"
