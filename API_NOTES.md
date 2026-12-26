# Contract with Sammie

**English** | [Español](API_NOTES.es.md)

The queue runs one process per clip, in Sammie's folder and with its Python:

```text
.venv/bin/python -m sammie.headless - --cancel-on-eof
```

The full description of the job is at the start of `sammie/headless.py` in Sammie-Roto-2.

## Job

One JSON line on standard input, which stays open. If the queue dies, the input closes
and Sammie cancels the job.

```json
{
  "input": "/videos/plano.mov",
  "session_dir": "<staging>/session",
  "output_dir": "<staging>/output",
  "output_name": "plano",
  "outputs": ["combined", "separate", "exr"],
  "preview_path": "<salidas>/vista_previa/plano.mov.jpg",
  "selection": {"text": "person", "objects": "all", "expected": 1, "threshold": 0.35},
  "settings": {"sam_model": "Large", "grow": 18, "matany_model": "VideoMaMa"}
}
```

`<staging>` is the queue's temporary folder for the clip, and `<salidas>` the output
folder.

`--preview` adds `"detect_only": true` and leaves out the output keys. Before starting,
the queue validates each combination of settings with `--check`, which loads no models.

## Messages

One JSON line per message on standard output: `{"event": "progress", "stage", "percent"}`
and, at the end, one `{"event": "result", "status": ...}`:

- `complete` (code 0): `total_frames`, `width`, `height`, `frames_written`, `outputs`, `objects`,
  `selected_frame`, `source`, `settings`, `warnings`.
- `review` (3): the selection is unclear; `reason` says why. It is not retried.
- `error` (1): `reason`. It is retried `reintentos_trabajo` times.
- `cancelled` (130).

Sammie's standard error goes to `cola_sammie.sammie.log`, next to `archivo_log`.

## What the queue verifies

- That the folders of the requested outputs are there, and no others.
- Frames, dimensions and names against the result, and that they are mattes with `R=G=B`:
  `uint8` PNG, or EXR with values from 0 to 1. Only the RGB channels of the EXR are read.
- That the input has not changed during the render (SHA-256).
- That Sammie is not silent for more than `tiempo_sin_progreso` seconds. To cancel, it
  sends SIGTERM, waits 20 seconds and ends the whole process group with SIGKILL.
