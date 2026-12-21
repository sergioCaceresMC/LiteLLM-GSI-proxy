#!/usr/bin/env bash
set -Eeuo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
settings_dir=/etc/litellm-gateway
config_file=/opt/litellm-gateway/config.yaml
unit=litellm-gateway.service
unit_file="/etc/systemd/system/$unit"
legacy_override="/etc/systemd/system/$unit.d/docker.conf"
backup_dir=/var/backups/litellm-gateway
secrets_file="$settings_dir/secrets.env"
managed_files=("$config_file" "$unit_file" "$legacy_override" "$settings_dir/network.env" "$settings_dir/image.env")
config_source=""
host=""
port=""
rollback=false

fail() { printf '%s\n' "$*" >&2; exit 1; }

while (( $# )); do
    case "$1" in
        --config) config_source="$(realpath -e -- "${2:?Falta el archivo YAML}")"; shift 2 ;;
        --host) host="${2:?Falta la dirección IP}"; shift 2 ;;
        --port) port="${2:?Falta el puerto}"; shift 2 ;;
        --rollback) rollback=true; shift ;;
        *) fail "Uso: sudo $0 [--config ARCHIVO] [--host IP] [--port PUERTO] | --rollback" ;;
    esac
done

(( EUID == 0 )) || fail "Ejecuta este script con sudo."
umask 077
install -d -m 0700 "$backup_dir" "$settings_dir"
exec 9>"$settings_dir/deploy.lock"
flock -n 9 || fail "Ya hay un despliegue en curso."

atomic_install() {
    local source="$1" destination="$2" mode="$3" staged
    staged="$(mktemp "${destination}.XXXXXX")"
    install -m "$mode" "$source" "$staged"
    mv -fT -- "$staged" "$destination"
}

restore_files() {
    local source="$1" file mode
    if [[ ! -f "$source/enabled" && -f "$unit_file" ]]; then
        systemctl disable "$unit"
    fi
    for file in "${managed_files[@]}"; do
        if [[ -f "$source$file" ]]; then
            mode="$(stat -c %a "$source$file")"
            install -d "$(dirname -- "$file")"
            atomic_install "$source$file" "$file" "$mode"
        else
            rm -f -- "$file"
        fi
    done
    systemctl daemon-reload
    if [[ -f "$source/active" ]]; then
        systemctl start "$unit"
    fi
    if [[ -f "$source/enabled" ]]; then
        systemctl enable "$unit"
    fi
}

if $rollback; then
    [[ -d "$backup_dir/previous" ]] || fail "No hay un despliegue anterior guardado."
    systemctl stop "$unit"
    restore_files "$backup_dir/previous"
    exit
fi

if ! command -v docker >/dev/null || ! command -v curl >/dev/null; then
    packages=()
    command -v docker >/dev/null || packages+=(docker.io)
    command -v curl >/dev/null || packages+=(curl)
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}"
fi
systemctl enable --now docker.service
docker info >/dev/null

read_setting() {
    local setting="$1"
    if [[ -f "$settings_dir/network.env" ]]; then
        sed -n "s/^$setting=//p" "$settings_dir/network.env" | tail -n 1
    fi
}

[[ -n "$host" ]] || host="$(read_setting GATEWAY_HOST)"
[[ -n "$port" ]] || port="$(read_setting GATEWAY_PORT)"
host="${host:-127.0.0.1}"
port="${port:-8000}"
[[ "$host" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fail "Usa una dirección IPv4 para --host."
IFS=. read -r -a octets <<< "$host"
for octet in "${octets[@]}"; do
    (( 10#$octet <= 255 )) || fail "Dirección IPv4 no válida."
done
[[ "$port" =~ ^[0-9]{1,5}$ ]] && (( 10#$port >= 1 && 10#$port <= 65535 )) ||
    fail "Puerto no válido."
port="$((10#$port))"

if [[ -z "$config_source" ]]; then
    config_source="$project_dir/config.yaml"
    if [[ -f "$config_file" ]]; then
        config_source="$config_file"
    fi
fi
[[ -f "$config_source" ]] || fail "No se encuentra el YAML de configuración."

work="$(mktemp -d "$backup_dir/.deploy.XXXXXX")"
trap 'rm -rf -- "$work"' EXIT
cp -- "$config_source" "$work/config.yaml"
chmod 0644 "$work/config.yaml"
printf 'GATEWAY_HOST=%s\nGATEWAY_PORT=%s\n' "$host" "$port" > "$work/network.env"

if [[ ! -e "$secrets_file" ]]; then
    (set -o noclobber; printf 'LITELLM_MASTER_KEY=\nGATEWAY_INFERENCE_KEY=\n' > "$secrets_file")
fi
chmod 0600 "$secrets_file"

build="$(docker build -q "$project_dir")"
image="$(docker image inspect --format '{{.Id}}' "$build")"
docker image tag "$image" "litellm-gateway:deploy-${image#sha256:}"
printf 'GATEWAY_IMAGE=%s\n' "$image" > "$work/image.env"

check_config=(docker run --rm --network none
    --mount "type=bind,source=$work/config.yaml,target=$config_file,readonly")
"${check_config[@]}" "$image" python -c 'from gateway import load_config; load_config()' ||
    fail "YAML inválido. Para migrar un YAML anterior, revisa el ejemplo y pásalo con --config."

keys_ready=false
if docker run --rm --network none --env-file "$secrets_file" "$image" python -c '
import os, sys
master = os.environ.get("LITELLM_MASTER_KEY", "")
client = os.environ.get("GATEWAY_INFERENCE_KEY", "")
sys.exit(0 if master and client and master != client else 1)
'; then
    keys_ready=true
elif [[ -f "$unit_file" ]]; then
    fail "Revisa las claves de $secrets_file antes de actualizar la unidad existente."
fi

if $keys_ready && [[ ! -e "$legacy_override" ]] &&
    cmp -s "$work/config.yaml" "$config_file" &&
    cmp -s "$work/network.env" "$settings_dir/network.env" &&
    cmp -s "$work/image.env" "$settings_dir/image.env" &&
    cmp -s "$project_dir/$unit" "$unit_file" &&
    systemctl is-active --quiet "$unit" && systemctl is-enabled --quiet "$unit"; then
    printf '%s\n' "El gateway ya está instalado y activo."
    exit
fi

snapshot="$work/snapshot"
mkdir -- "$snapshot"
for file in "${managed_files[@]}"; do
    if [[ -f "$file" ]]; then
        cp --parents -p -- "$file" "$snapshot"
    fi
done
if systemctl is-active --quiet "$unit"; then touch "$snapshot/active"; fi
if systemctl is-enabled --quiet "$unit"; then touch "$snapshot/enabled"; fi

rollback_failed_install() {
    trap - ERR
    printf '%s\n' "El despliegue falló. Restaurando la configuración anterior." >&2
    systemctl stop "$unit" || true
    restore_files "$snapshot"
    exit 1
}
trap rollback_failed_install ERR

if [[ -f "$unit_file" ]]; then
    systemctl stop "$unit"
fi
install -d -m 0755 "$(dirname -- "$config_file")"
atomic_install "$work/config.yaml" "$config_file" 0644
atomic_install "$work/network.env" "$settings_dir/network.env" 0600
atomic_install "$work/image.env" "$settings_dir/image.env" 0600
atomic_install "$project_dir/$unit" "$unit_file" 0644
rm -f -- "$legacy_override"
systemctl daemon-reload

if $keys_ready; then
    systemctl enable --now "$unit"
    probe_host="$host"
    [[ "$host" != 0.0.0.0 ]] || probe_host=127.0.0.1
    ready=false
    for ((attempt=0; attempt<45; attempt++)); do
        status="$(curl --noproxy '*' -s --max-time 2 -o /dev/null -w '%{http_code}' \
            "http://$probe_host:$port/v1/models" || true)"
        if [[ "$status" == 401 ]] && systemctl is-active --quiet "$unit"; then
            ready=true
            break
        fi
        sleep 2
    done
    if ! $ready; then
        journalctl -u "$unit" -n 20 --no-pager >&2 || true
        rollback_failed_install
    fi
else
    printf 'Completa %s con dos claves distintas y ejecuta el despliegue de nuevo.\n' "$secrets_file"
fi

trap - ERR
if [[ -f "$snapshot$unit_file" ]]; then
    rm -rf -- "$backup_dir/previous"
    mv -- "$snapshot" "$backup_dir/previous"
fi
