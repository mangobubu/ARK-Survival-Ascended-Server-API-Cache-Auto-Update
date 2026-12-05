#!/usr/bin/env bash
set -euo pipefail

case "${1:-auto}" in
    cn|global) printf '%s\n' "$1"; exit 0 ;;
    auto) ;;
    *) echo 'ASA_REGION must be auto, cn or global.' >&2; exit 2 ;;
esac

# Ubuntu's minimal image has apt-helper before it has curl or CA certificates.
probe() {
    if command -v curl >/dev/null; then
        curl -fsS --connect-timeout 2 --max-time 4 --max-filesize 8192 "$1" 2>/dev/null
    elif command -v wget >/dev/null; then
        timeout 4 wget -qO- "$1"
    else
        local file="$probe_dir/response"
        rm -f -- "$file"
        timeout 4 /usr/lib/apt/apt-helper -o Acquire::Retries=0 download-file "$1" "$file" >/dev/null 2>&1 &&
            head -c 8192 "$file"
    fi
}

probe_dir=$(mktemp -d)
trap 'rm -rf -- "$probe_dir"' EXIT
scheme=https
if [[ ! -s /etc/ssl/certs/ca-certificates.crt && -x /usr/lib/apt/apt-helper ]]; then
    scheme=http
fi
if reply=$(probe "$scheme://myip.ipip.net/") && [[ $reply == '当前 IP：'*'来自于：'* ]]; then
    location=${reply##*来自于：}
    read -r country province _ <<< "$location"
    case "$country $province" in
        *香港*|*澳门*|*澳門*|*台湾*|*臺灣*|*台灣*) echo global; exit 0 ;;
        中国\ *) echo cn; exit 0 ;;
        ' '*|*未知*|*保留*|*局域网*) ;;
        *) echo global; exit 0 ;;
    esac
fi
if country=$(probe 'https://ipinfo.io/country'); then
    case "${country%$'\r'}" in
        CN) echo cn; exit 0 ;;
        XX|ZZ) ;;
        [A-Z][A-Z]) echo global; exit 0 ;;
    esac
fi
echo 'Could not identify the egress region. Set ASA_REGION=cn or ASA_REGION=global.' >&2
exit 1
