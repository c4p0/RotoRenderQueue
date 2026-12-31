# Contrato con Sammie

[English](API_NOTES.md) | **Español**

La cola ejecuta un proceso por plano, en la carpeta de Sammie y con su Python:

```text
.venv/bin/python -m sammie.headless - --cancel-on-eof
```

La descripción completa del trabajo está al principio de `sammie/headless.py`, en
Sammie-Roto-2.

## Trabajo

Una línea JSON por la entrada estándar, que queda abierta. Si la cola muere, la entrada se
cierra y Sammie cancela el trabajo.

```json
{
  "input": "/videos/shot.mov",
  "session_dir": "<staging>/session",
  "output_dir": "<staging>/output",
  "output_name": "shot",
  "outputs": ["combined", "separate", "exr"],
  "preview_path": "<output_dir>/preview/shot.mov.jpg",
  "selection": {"text": "person", "objects": "all", "expected": 1, "threshold": 0.35},
  "settings": {"sam_model": "Large", "grow": 18, "matany_model": "VideoMaMa"}
}
```

`text` también puede ser una lista, para probarlos en orden. En un plano seleccionado a mano se
añade `points` con los puntos y `selection` es `null`. También es `null` en el modo `projects`.

`<staging>` es la carpeta temporal del plano en la cola, y `<output_dir>` la de salidas.

`--preview` añade `"detect_only": true` y no envía las claves de salida. Antes de empezar,
la cola valida cada combinación de ajustes con `--check`, que no carga modelos.

## Mensajes

Una línea JSON por mensaje en la salida estándar: `{"event": "progress", "stage", "percent"}`
y, al final, uno `{"event": "result", "status": ...}`:

- `complete` (código 0): `total_frames`, `width`, `height`, `frames_written`, `outputs`, `objects`,
  `selected_frame`, `source`, `settings`, `warnings`. Si se buscó un texto, también `points`.
- `review` (3): la selección no está clara; `reason` explica por qué y `points` tiene lo encontrado. No se reintenta.
- `error` (1): `reason`. Se reintenta `job_retries` veces. Si la GPU se quedó sin memoria
  mientras otros programas ocupaban 1 GiB o más, la cola espera antes hasta `gpu_wait` segundos a que la
  memoria siga libre y repite el trabajo sin contarlo como reintento. La etapa es entonces
  `waiting_for_gpu`. Si se acaba el tiempo, el plano falla sin más reintentos.
- `cancelled` (130).

La salida de error de Sammie va a `sammie_queue.sammie.log`, junto a `log_file`.

## Selección a mano

`--select` abre una sola ventana para todos los planos:

```text
.venv/bin/python -m sammie.select_points -
```

El trabajo se describe al principio de `sammie/select_points.py`:

```json
{
  "session_dir": "<staging>/session",
  "language": "en",
  "clips": [
    {"input": "/videos/shot.mov", "name": "shot.mov", "reason": "Nothing was found",
     "points": [], "settings": {"sam_model": "Large"}}
  ]
}
```

Cada plano da un mensaje `saved` con sus `points`, `skipped`, o `failed` con un `reason`, y la
cola escribe cada selección en cuanto llega. No hay límite de tiempo.

## Estado para otros programas

`main.py --config config.yaml --status` escribe un objeto JSON. No cambia nada y se puede usar
mientras la cola funciona. Si la configuración o el estado no son válidos, escribe el motivo en la
salida de errores y termina con `2`.

- `input_dir`, `output_dir`, `log_file`, `mode`: de la configuración.
- `running`, `pid`: si hay una cola usando ese archivo de estado. `SIGTERM` la detiene de forma
  ordenada.
- `state`: `pending`, `running`, `complete`, `review`, `failed` o `interrupted`, con un `message`.
- `waiting`: mientras la cola funciona pero no puede empezar un plano, `reason` (`in_use`, `hours` o
  `machine`) y `message`. Si no, `null`.
- `clips`: lista con `name`, `status`, `stage` y `percent` (solo mientras renderiza), `error`,
  `warnings` y `output_dir`. `status` es `pending`, `running`, `completed`, `review`, `failed`,
  `interrupted` o `changed`: el archivo de entrada es más nuevo que lo que se sabe de él.

## Lo que la cola comprueba

- Que estén las carpetas de las salidas pedidas y ninguna más.
- Frames, dimensiones y nombres contra el resultado, y que sean mattes con `R=G=B`: PNG
  `uint8`, o EXR con valores de 0 a 1. De los EXR solo se leen los canales RGB.
- Que la entrada no haya cambiado durante el render (SHA-256).
- Que Sammie no pase más de `stall_timeout` segundos en silencio. Al cancelar envía
  SIGTERM, espera 20 segundos y termina con SIGKILL a todo el grupo de procesos.

## Comprobaciones del equipo

Antes de cada plano, y cuando uno falla, la cola ejecuta con el Python de Sammie un script corto que usa la
GPU con PyTorch. Se omite si no hay una tarjeta NVIDIA con su driver, si `CUDA_VISIBLE_DEVICES` está vacía o
es `-1`, con un PyTorch que no es para CUDA y con el ajuste `force_cpu` de Sammie. Tras un fallo ejecuta
también `--check` con el mismo trabajo: si no hay respuesta, el problema no es el plano.

## Carpeta de trabajos

Cada máquina dice en `waiting`, dentro de su archivo de `workers/`, por qué no toma trabajos. Un trabajo que
devuelve por un problema propio queda como `interrupted`, con la cuenta en `machine_failures`.

El formato de la carpeta compartida está descrito al principio de
[roto_render_queue/job_folder.py](roto_render_queue/job_folder.py). Sammie-Roto-2 tiene el mismo archivo
en `sammie/job_folder.py`: un cambio debe hacerse en los dos, con otra `VERSION` si la anterior no puede
leerlo.
