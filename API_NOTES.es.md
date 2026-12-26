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
- `error` (1): `reason`. Se reintenta `job_retries` veces.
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

## Lo que la cola comprueba

- Que estén las carpetas de las salidas pedidas y ninguna más.
- Frames, dimensiones y nombres contra el resultado, y que sean mattes con `R=G=B`: PNG
  `uint8`, o EXR con valores de 0 a 1. De los EXR solo se leen los canales RGB.
- Que la entrada no haya cambiado durante el render (SHA-256).
- Que Sammie no pase más de `stall_timeout` segundos en silencio. Al cancelar envía
  SIGTERM, espera 20 segundos y termina con SIGKILL a todo el grupo de procesos.
