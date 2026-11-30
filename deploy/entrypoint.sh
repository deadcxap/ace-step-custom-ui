#!/bin/sh
set -eu

runtime_uid=panel
runtime_gid=panel
if [ "${HOST_OS:-}" = Unraid ]; then
    runtime_uid=99
    runtime_gid=100
    umask 0002
fi

# Docker --user already chose the process identity and supplementary groups.
current_uid=$(/usr/bin/id -u)
if [ "$current_uid" != 0 ]; then
    exec /usr/bin/setpriv --no-new-privs -- "$@"
fi

exec /usr/bin/setpriv --reuid="$runtime_uid" --regid="$runtime_gid" \
    --clear-groups --bounding-set=-all --inh-caps=-all --ambient-caps=-all \
    --no-new-privs -- "$@"
