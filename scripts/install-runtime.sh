#!/usr/bin/env bash
set -euo pipefail

arch=$(dpkg --print-architecture)
case "$arch" in
    amd64)
        sha256=a999dec66b4850fc961bd50366696d23c2d0fad7b18790e6a5647b2f19097a53
        ;;
    arm64)
        sha256=d9fb612ccebc1db8eeea3b4045d2221ec70431381393ce908fb72f01d4f9c812
        ;;
    *)
        echo 'Supported Ubuntu architectures are amd64 and arm64.' >&2
        exit 1
        ;;
esac

script_dir=$(cd -- "$(dirname -- "$0")" && pwd)
release=DepotDownloader_3.4.0
archive="$script_dir/../vendor/$release/$arch.zip"
region=global
work_dir="$(mktemp -d)"
trap 'rm -rf -- "$work_dir"' EXIT

if [[ ${1:-} == --docker ]]; then
    archive=${2:?Missing DepotDownloader build input}
    region=$(bash "$script_dir/source-region.sh" "${ASA_REGION:-auto}")
    echo "ASA source region: $region" >&2
    if [[ $region == cn ]]; then
        . /etc/os-release
        mirror_path=ubuntu
        if [[ $arch == arm64 ]]; then mirror_path=ubuntu-ports; fi
        # Ubuntu's base image installs the CA bundle with this first signed APT transaction.
        mirror="http://mirrors.tuna.tsinghua.edu.cn/$mirror_path"
        echo "APT mirror: $mirror" >&2
        cat > /etc/apt/sources.list.d/ubuntu.sources <<EOF
Types: deb
URIs: $mirror
Suites: $VERSION_CODENAME $VERSION_CODENAME-updates $VERSION_CODENAME-backports $VERSION_CODENAME-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
    fi
fi

echo "Checking bundled $release ($arch)" >&2
printf '%s  %s\n' "$sha256" "$archive" | sha256sum --check
apt-get -o APT::Update::Error-Mode=any update
apt-get install -y --no-install-recommends python3 ca-certificates curl unzip icu-devtools
if [[ $region == cn ]]; then
    sed -i 's|^URIs: http://|URIs: https://|' /etc/apt/sources.list.d/ubuntu.sources
fi
unzip -p "$archive" DepotDownloader > "$work_dir/DepotDownloader"
install -D -m 0755 "$work_dir/DepotDownloader" /usr/local/lib/asa-cache/DepotDownloader
unzip -p "$archive" LICENSE > "$work_dir/LICENSE"
install -D -m 0644 "$work_dir/LICENSE" /usr/local/share/doc/DepotDownloader/LICENSE
