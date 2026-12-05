#!/bin/sh
set -eu

if [ "$(id -u)" = 0 ]; then
    data_dir=/var/lib/asa-cache
    uid=$(stat -c %u "$data_dir")
    gid=$(stat -c %g "$data_dir")
    if [ "$uid" = 0 ]; then
        uid=$(id -u asa-cache)
        gid=$(id -g asa-cache)
    fi
    # Keep user-owned mounts and Docker Desktop's writable shared files as-is.
    # On a fresh Linux bind mount Docker creates a root-owned data directory.
    find "$data_dir" -xdev ! -uid "$uid" ! -perm -0007 \
        -exec chown -h "$uid:$gid" {} +
    # Compose uses "published" for its managed volume and a host path for a bind mount.
    if [ "${ASA_SITE_CACHE_DIR:-}" = published ]; then
        python3 -I /usr/local/lib/asa-cache/prepare_published.py "$uid" "$gid" ||
            echo "WARNING Continuing Steam polling with the current publication permissions" >&2
    fi
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs /usr/local/bin/asa-cache "$@"
fi
exec /usr/local/bin/asa-cache "$@"
