#!/bin/sh
set -eu

port=${ALTTAB_METRICS_PORT:-0}
case "$port" in
    ''|*[!0-9]*|??????*) echo 'Monitoring requires a numeric METRICS_PORT in range 1–65535' >&2; exit 1 ;;
esac
if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ] || [ "$port" -eq "$ALTTAB_MINIAPP_PORT" ]; then
    echo 'Monitoring requires a nonzero METRICS_PORT distinct from MINIAPP_PORT' >&2
    exit 1
fi

mkdir -p /tmp/alttab-targets
printf '[{"targets":["partyup:%s"]}]\n' "$port" > /tmp/alttab-targets/backend.json
if [ -n "${ALTTAB_NODE_EXPORTER_HOST:-}" ]; then
    printf '[{"targets":["%s:9100"]}]\n' "$ALTTAB_NODE_EXPORTER_HOST" > /tmp/alttab-targets/node.json
fi
exec /bin/prometheus "$@"
