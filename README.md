# Gateway Docker de LiteLLM y Ollama

Una sola clave Bearer da acceso al catálogo, al chat y a la gestión de modelos de todas las instancias Ollama configuradas. El gateway conserva los alias de vLLM y los nombres `ollama_chat/<modelo>` que usan los clientes existentes. Quien tenga la clave de inferencia puede también descargar, copiar y eliminar modelos.

## Arquitectura

```mermaid
flowchart LR
    Client["Cliente con clave Bearer"]
    HTTPS["HTTPS del dominio<br/>cuando existe un proxy de entrada"]
    subgraph Host["Ubuntu"]
        Systemd["systemd"] --> Docker["Docker con red del host"]
        Docker --> Gateway["Filtro ASGI"]
        Config["config.yaml<br/>Alias, instancias y destinos"] -.-> Gateway
        Secrets["secrets.env<br/>Fuera del repositorio"] -.-> Gateway
        Gateway -->|"Chat general"| LiteLLM["LiteLLM Proxy"]
        LiteLLM --> VLLM1["vLLM 8001"]
        LiteLLM --> VLLM2["vLLM 8010"]
        LiteLLM --> Ollama1["ollama1 · 11434"]
        Gateway -->|"Catálogo general y rutas de ollama1"| Ollama1
        Gateway -->|"Rutas de ollama2"| Ollama2["ollama2 · 11435"]
    end
    Client --> HTTPS --> Gateway
    Client -->|"Prueba local"| Gateway
```

El contenedor escucha en el puerto `8000` en producción. La prueba rápida usa `127.0.0.1:8002`. Los procesos Ollama y vLLM se ejecutan por separado y deben poder alcanzarse desde Ubuntu.

## Despliegue en Ubuntu con Bash

Desde `litellm-gateway/`, revisa [config.yaml](config.yaml). `model_name` conserva el alias público del vLLM. `litellm_params.model` lleva el prefijo `hosted_vllm/` y el identificador real que devuelve ese backend en `/v1/models`. Si vLLM requiere su propia clave, configura `api_key: os.environ/VLLM_API_KEY` en ese destino y añade la credencial al archivo de secretos.

```bash
sudo ./deploy.sh --config ./config.yaml
```

El script instala Docker Engine si falta, construye la imagen con `uv`, monta el YAML en solo lectura e instala una unidad systemd que inicia Docker en cada arranque. En el primer despliegue escucha en `127.0.0.1:8000` por defecto. En actualizaciones conserva la IP y el puerto existentes. Para el PC que recibe la redirección de `https://vllm-aire.gsi.upm.es`, estos son los valores explícitos:

```bash
sudo ./deploy.sh --config ./config.yaml --host 138.4.3.184 --port 8000
```

En una instalación nueva, completa `sudoedit /etc/litellm-gateway/secrets.env` con dos valores distintos y vuelve a ejecutar el comando. El archivo queda con permisos `0600`. Usa un valor aleatorio con prefijo `sk-` para `LITELLM_MASTER_KEY` y la clave de cliente que vayas a distribuir para `GATEWAY_INFERENCE_KEY`. Puedes obtener material aleatorio con `openssl rand -hex 32`. El script conserva las claves de una instalación existente.

El despliegue confirma que el contenedor está ejecutando la imagen recién construida y que `/v1/models` y `/ollama/ollama1/v1/models` devuelven `401` sin clave. Después, prueba el listado con tu clave para verificar también el acceso al backend.

```bash
sudo systemctl status litellm-gateway.service --no-pager
sudo journalctl -u litellm-gateway.service -n 50 --no-pager
sudo ss -ltnp 'sport = :8000'
```

Si hay un proxy HTTPS delante del gateway, configura su destino al host y puerto anteriores. Si usas UFW, permite TCP 8000 desde la IP de ese proxy, por ejemplo con `sudo ufw allow from IP_DEL_PROXY to IP_DEL_GATEWAY port 8000 proto tcp`, sustituyendo ambas IP. Comprueba que `curl -i https://vllm-aire.gsi.upm.es/v1/models` devuelve `401` sin clave.

### Migrar o actualizar el servicio existente

Compara tu YAML activo en `/opt/litellm-gateway/config.yaml` con el del repositorio y conserva los alias y destinos de vLLM que utilice tu equipo. El YAML nuevo lleva `ollama_instances` y una sola entrada `ollama_chat/*`. Pásalo explícitamente con `--config` para migrar un YAML anterior. En despliegues posteriores, omitir `--config` conserva el YAML activo.

El script sustituye la unidad y retira el override antiguo `docker.conf` después de guardar una copia. Si el gateway nuevo falla al arrancar, restaura la definición anterior. Para revertir manualmente la última actualización:

```bash
sudo ./deploy.sh --rollback
```

La reversión restaura el YAML, la imagen seleccionada, la red y la unidad anterior. Conserva los archivos de credenciales. Mantén las imágenes Docker anteriores en el host mientras quieras poder volver a ellas.

### Desplegar con Ansible

El playbook ejecuta el mismo script en el equipo de destino. Desde `litellm-gateway/`, para desplegar en este PC:

```bash
ansible-playbook -i localhost, -c local -K deploy.yml \
  -e "gateway_config=$PWD/config.yaml"
```

Para desplegar por SSH en otro Ubuntu desde el directorio `litellm-gateway/`, sustituye la IP de ejemplo `192.0.2.10` y el usuario `ubuntu` por los del servidor nuevo.

```bash
ansible-playbook -i '192.0.2.10,' -u ubuntu -K deploy.yml \
  -e "gateway_config=$PWD/config.yaml" \
  -e gateway_host=192.0.2.10 -e gateway_port=8000
```

`gateway_config` es el archivo del controlador Ansible que se transfiere al servidor. Si los backends están en otro equipo, cambia en ese YAML las direcciones `127.0.0.1` por las direcciones alcanzables desde el Ubuntu de destino. `gateway_host` y `gateway_port` son opcionales. Si omites ambos en una instalación nueva, el gateway escucha en `127.0.0.1:8000`. Revisa la regla del firewall del nuevo servidor si vas a acceder desde otra máquina.

El playbook conserva las credenciales del servidor. En el primer despliegue, abre allí `/etc/litellm-gateway/secrets.env` con `sudoedit`, completa las dos claves y ejecuta de nuevo el playbook. Usa `--syntax-check` para comprobar la sintaxis. El modo `--check` omite la instalación, la compilación Docker y el arranque.

## Añadir instancias de Ollama

Edita el YAML y aplica el cambio con `sudo ./deploy.sh --config ./config.yaml`. El alias `ollama1` es el predeterminado y el ancla YAML comparte su URL con la ruta general `ollama_chat/*`.

```yaml
ollama_instances:
  ollama1: &default_ollama http://127.0.0.1:11434
  ollama2: http://127.0.0.1:11435
```

El listado general `GET /v1/models` combina los alias configurados de vLLM con los modelos instalados en `ollama1` en ese momento, usando el prefijo `ollama_chat/`. Cuando `ollama1` no responde, el listado sigue devolviendo los alias de vLLM. Las altas y bajas de **modelos** se reflejan en la siguiente petición de listado. Las altas de **instancias** se aplican al desplegar el YAML.

## Consultar y gestionar modelos

Usa el valor de `GATEWAY_INFERENCE_KEY` como Bearer. La clave maestra se queda en el servidor.

| Método | Ruta | Operación |
|---|---|---|
| GET | `/v1/models` | Alias vLLM y catálogo vivo de Ollama predeterminado |
| POST | `/v1/chat/completions` | Chat con vLLM u Ollama predeterminado, con SSE si se solicita |
| GET | `/ollama/<instancia>/v1/models` | Catálogo OpenAI de esa instancia |
| POST | `/ollama/<instancia>/v1/chat/completions` | Chat OpenAI con esa instancia, usando «llama3.2:1b» |
| GET | `/ollama/<instancia>/api/tags` y `/ollama/<instancia>/api/ps` | Modelos instalados y cargados |
| POST | `/ollama/<instancia>/api/show` | Detalles de un modelo |
| POST | `/ollama/<instancia>/api/pull` | Descargar un modelo, con progreso NDJSON |
| POST | `/ollama/<instancia>/api/generate` | Generar, precargar o liberar memoria con `keep_alive` |
| POST | `/ollama/<instancia>/api/copy` | Copiar un modelo |
| DELETE | `/ollama/<instancia>/api/delete` | Eliminar un modelo |

```bash
BASE=https://vllm-aire.gsi.upm.es  # o la URL local del gateway
read -rsp 'Clave del gateway: ' GATEWAY_KEY
echo
auth=(-H "Authorization: Bearer $GATEWAY_KEY")
json=(-H 'Content-Type: application/json')

curl -fsS "${auth[@]}" "$BASE/v1/models"
curl -fsS "${auth[@]}" "$BASE/ollama/ollama1/api/tags"
curl -fsS "${auth[@]}" "$BASE/ollama/ollama1/api/ps"

# Descargar un modelo de prueba y mostrar el progreso.
curl -fsSN "${auth[@]}" "${json[@]}" "$BASE/ollama/ollama1/api/pull" \
  -d '{"model":"qwen2.5:0.5b"}'

# Cargar en memoria y después liberar la memoria.
curl -fsS "${auth[@]}" "${json[@]}" "$BASE/ollama/ollama1/api/generate" \
  -d '{"model":"qwen2.5:0.5b","keep_alive":"10m","stream":false}'
curl -fsS "${auth[@]}" "${json[@]}" "$BASE/ollama/ollama1/api/generate" \
  -d '{"model":"qwen2.5:0.5b","keep_alive":0,"stream":false}'

# Ejecutar solo si se quiere eliminar ese modelo de esta instancia.
curl -fsS "${auth[@]}" "${json[@]}" -X DELETE "$BASE/ollama/ollama1/api/delete" \
  -d '{"model":"qwen2.5:0.5b"}'
unset GATEWAY_KEY auth
```

Para gestionar una segunda instancia, usa su alias en la URL y el nombre que Ollama conoce, sin el prefijo `ollama_chat/`. El gateway envía las operaciones únicamente a los destinos del YAML. Un método o alias fuera del catálogo devuelve `404`. Una petición a una ruta publicada sin la clave correcta devuelve `401`. [API nativa de Ollama](https://docs.ollama.com/api) · [Carga y descarga de memoria](https://docs.ollama.com/faq#how-can-i-preload-a-model-into-ram-to-get-faster-inference)

## Pruebas

Para arrancar una prueba Docker en primer plano sin cambiar el servicio activo:

```bash
DOCKER_WITH_SUDO=1 ./run-local-docker.sh
```

Este lanzamiento usa `127.0.0.1:8002` y las claves de prueba en `${XDG_CONFIG_HOME:-$HOME/.config}/litellm-gateway/secrets.env`. Para probar el cliente de referencia contra el servicio de producción, ejecuta desde `GSI-api-example/`:

```bash
read -rsp 'Clave del gateway: ' GATEWAY_KEY
echo
API_URL=https://vllm-aire.gsi.upm.es/v1 API_KEY="$GATEWAY_KEY" uv run probar_modelos.py
unset GATEWAY_KEY
```

Cambia la URL por `http://127.0.0.1:8002/v1` para probar el lanzador y usa su clave. Comprueba que un modelo descartable aparece y desaparece del listado tras la descarga y el borrado, que una segunda instancia conserva su catálogo y que vLLM sigue respondiendo si Ollama está caído.

Las pruebas de integración usan servidores simulados dentro de un contenedor separado. Desde `litellm-gateway/`:

```bash
sudo docker build -t litellm-gateway:test .
sudo docker run --rm --network none \
  --mount "type=bind,source=$PWD/tests,target=/opt/litellm-gateway/tests,readonly" \
  --mount "type=bind,source=$PWD/config.yaml,target=/opt/litellm-gateway/config.yaml,readonly" \
  litellm-gateway:test python -m unittest discover -s tests -v
```
