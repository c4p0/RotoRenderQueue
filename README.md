# RotoRenderQueue

## Español

RotoRenderQueue es una cola Linux/headless portable para procesar proyectos
`.sammie` guardados por Sammie-Roto-2 mediante el servicio headless de Samosa.
Procesa en serie, reanuda resultados válidos y conserva la salida previa cuando
una salida existente es desconocida o inválida.

Requisitos:

- Linux con Python 3.10+ y un entorno de Sammie-Roto-2 disponible.
- Un checkout de Samosa cuyo `backend/service.py` implemente
  `/api/project/load`.
- Dependencias de este paquete instaladas con `scripts/dependencies.sh`.

Instalación y comprobación:

```bash
./scripts/dependencies.sh --configure
./scripts/dependencies.sh --install
./scripts/dependencies.sh --check
```

Copia `config.example.yaml` a `config.yaml` y sustituye los placeholders por
rutas absolutas del host. La configuración es estricta: valida loopback IPv4,
modelo, formato, directorios no solapados, ejecutable y Python de Sammie.

Ejecución:

```bash
./.venv/bin/python roto_render_queue/main.py --config config.yaml
```

El contrato de salida es PNG RGB `uint8` sin alfa, `R=G=B`, tipo API
`Matting-Matte`, `object_id=-1` y frames contiguos desde `0000`. Cada intento
se escribe en `.staging`, se valida, recibe `reporte.txt` y se promociona de
forma atómica. La cola escribe `resumen_cola.json` y `resumen_cola.md` en el
directorio de salidas.

El estado v2 usa SHA-256 del proyecto y huella de configuración. Un proyecto
completado se omite solo tras validar de nuevo toda su salida. SIGINT/SIGTERM
interrumpe de forma ordenada y devuelve `130`; fallos agotados devuelven `1`.

Tests sin GPU:

```bash
./.venv/bin/python -m unittest -v
```

La suite usa `tests/fixtures/fake_samosa_service.py`, que comprueba el
contrato HTTP real y escribe PNG válidos; no importa Torch ni necesita CUDA.
Consulta [API_NOTES.md](API_NOTES.md) para el contrato detallado.

## English

RotoRenderQueue is a portable Linux/headless queue for saved `.sammie`
projects from Sammie-Roto-2, driven through Samosa's headless service. It is
serial, resumable, and preserves an existing output when that output is
unknown or invalid.

Requirements:

- Linux with Python 3.10+ and an available Sammie-Roto-2 environment.
- A Samosa checkout whose `backend/service.py` implements
  `/api/project/load`.
- This package's dependencies installed with `scripts/dependencies.sh`.

Copy `config.example.yaml` to `config.yaml` and replace its placeholders with
absolute paths for the host. The strict configuration validates IPv4 loopback,
model, format, non-overlapping directories, the Samosa executable, and the
Sammie Python interpreter.

The queue sends `Matting-Matte` PNG export requests with `object_id=-1`. It
validates a contiguous RGB `uint8` sequence with equal channels and expected
dimensions, writes attempts under `.staging`, adds `reporte.txt`, and performs
atomic promotion. Aggregate JSON and Markdown reports are written to the
output root.

State v2 records the project SHA-256 and configuration fingerprint. A completed
project is skipped only after the entire final output is revalidated. SIGINT
and SIGTERM perform ordered interruption and return `130`; exhausted project
failures return `1`.

Run the no-GPU tests with:

```bash
./.venv/bin/python -m unittest -v
```

The suite uses the included fake service, verifies the real HTTP contract, and
does not import Torch or require CUDA. See [API_NOTES.md](API_NOTES.md) for the
request lifecycle and response requirements.
