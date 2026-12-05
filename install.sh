#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
    echo 'Run this installer with sudo bash install.sh' >&2
    exit 1
fi

project_dir="$(cd -- "$(dirname -- "$0")" && pwd)"
bash "$project_dir/scripts/install-runtime.sh"

if ! id -u asa-cache >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/asa-cache --no-create-home \
        --shell /usr/sbin/nologin asa-cache
fi
install -d -m 0750 -o asa-cache -g asa-cache /var/lib/asa-cache
install -d -m 0755 /usr/local/bin
install -m 0755 "$project_dir/asa_cache.py" /usr/local/lib/asa-cache/asa_cache.py
install -m 0644 "$project_dir/cache_files.py" "$project_dir/public_catalog.py" /usr/local/lib/asa-cache/
install -m 0755 "$project_dir/publish_cache.py" /usr/local/lib/asa-cache/publish_cache.py
ln -sfnT publish_cache.py /usr/local/lib/asa-cache/publish-cache
ln -sfnT /usr/local/lib/asa-cache/asa_cache.py /usr/local/bin/asa-cache
install -m 0644 "$project_dir/systemd/asa-cache.service" "$project_dir/systemd/asa-cache.timer" /etc/systemd/system/
echo 'Installed asa-cache. Activate the systemd timer using the commands in readme.md.'
