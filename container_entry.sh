#!/bin/bash
# Container start: hand the writable folders to an ordinary account, then run Noctiflux as it.
#
#   PUID / PGID          account numbers to run as (default 1000:1000)
#   NOCTIFLUX_RUN_AS     set to "root" to stay root, for Docker Mods that install system packages
#
# A container started with `--user` is already unprivileged and is left as it is.
set -euo pipefail

if [ "$(id -u)" != 0 ] || [ "${NOCTIFLUX_RUN_AS:-}" = root ]; then
    exec "$@"
fi

uid="${PUID:-1000}"
gid="${PGID:-1000}"
case "$uid$gid" in
    *[!0-9]*|"") echo "PUID and PGID must be numbers." >&2; exit 64 ;;
esac
if [ "$uid" = 0 ]; then
    echo "PUID 0 is root. Set NOCTIFLUX_RUN_AS=root if that is what you want." >&2
    exit 64
fi

home=/tmp/noctiflux-home
for folder in "${NOCTIFLUX_DATA:-/data}" /app/common "${NOCTIFLUX_MOD_STATE:-/var/lib/noctiflux-mods}" "$home"; do
    mkdir -p "$folder"
    if [ "$(stat -c %u:%g "$folder")" != "$uid:$gid" ]; then
        chown -R "$uid:$gid" "$folder"
    fi
done

export HOME="$home"
exec setpriv --reuid "$uid" --regid "$gid" --clear-groups "$@"
