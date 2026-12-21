#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/litellm-gateway"
secrets_file="$config_dir/secrets.env"
host="${GATEWAY_HOST:-127.0.0.1}"
port="${GATEWAY_PORT:-8002}"
image="litellm-gateway:local"

docker_cmd=(docker)
if [[ "${DOCKER_WITH_SUDO:-0}" == 1 ]]; then
    docker_cmd=(sudo docker)
fi

if ! "${docker_cmd[@]}" info --format '{{.ServerVersion}}' >/dev/null; then
    printf '%s\n' 'Se necesita acceso a Docker Engine para construir y arrancar el gateway.' >&2
    exit 1
fi

umask 077
mkdir -p -- "$config_dir"
if [[ ! -e "$secrets_file" ]]; then
    master_key="$(openssl rand -hex 32)"
    inference_key="$(openssl rand -hex 32)"
    (set -o noclobber; printf 'LITELLM_MASTER_KEY=sk-%s\nGATEWAY_INFERENCE_KEY=%s\n' \
        "$master_key" "$inference_key" > "$secrets_file")
fi
chmod 600 -- "$secrets_file"

"${docker_cmd[@]}" build --tag "$image" "$project_dir"
exec "${docker_cmd[@]}" run --rm --name litellm-gateway-local \
    --network host --security-opt no-new-privileges \
    --env-file "$secrets_file" \
    --env "GATEWAY_HOST=$host" --env "GATEWAY_PORT=$port" \
    --mount "type=bind,source=$project_dir/config.yaml,target=/opt/litellm-gateway/config.yaml,readonly" \
    "$image"
