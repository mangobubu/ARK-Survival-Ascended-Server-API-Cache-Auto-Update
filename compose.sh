#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"

# Let Compose read .env itself, including quoting and shell overrides.
requested=${ASA_REGION:-}
if [[ -z $requested ]]; then
    requested=$(docker compose config --environment | sed -n 's/^ASA_REGION=//p')
fi
region=$(bash scripts/source-region.sh "${requested:-auto}")
export ASA_REGION=$region
if [[ $region == cn ]]; then
    export ASA_DEFAULT_REGISTRY=m.daocloud.io/docker.io
else
    export ASA_DEFAULT_REGISTRY=docker.io
fi
echo "ASA source region: $region" >&2
exec docker compose "$@"
