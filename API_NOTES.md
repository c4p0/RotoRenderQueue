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

`text` can also be a list, to try them in order. For a clip selected by hand, `points` is added
with the points and `selection` is `null`. It is also `null` in `projects` mode.

`<staging>` is the queue's temporary folder for the clip, and `<output_dir>` the output
folder.

`--preview` adds `"detect_only": true` and leaves out the output keys. Before starting,
the queue validates each combination of settings with `--check`, which loads no models.

## Messages

One JSON line per message on standard output: `{"event": "progress", "stage", "percent"}`
and, at the end, one `{"event": "result", "status": ...}`:

- `complete` (code 0): `total_frames`, `width`, `height`, `frames_written`, `outputs`, `objects`,
  `selected_frame`, `source`, `settings`, `warnings`. If a text was searched, also `points`.
- `review` (3): the selection is unclear; `reason` says why, and `points` has what was found. It is not retried.
- `error` (1): `reason`. It is retried `job_retries` times. If the GPU ran out of memory
  while other programs had 1 GiB of it or more, the queue first waits up to `gpu_wait` seconds for the
  memory to stay free, and runs the job again without counting it as a retry. The stage is then
  `waiting_for_gpu`. If the time runs out, the clip fails without more retries.
- `cancelled` (130).

Sammie's standard error goes to `sammie_queue.sammie.log`, next to `log_file`.

## Selecting by hand

`--select` opens one window for all the clips:

```text
.venv/bin/python -m sammie.select_points -
```

The job is described at the start of `sammie/select_points.py`:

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

Each clip gives a `saved` message with its `points`, `skipped`, or `failed` with a `reason`, and
the queue writes each selection as soon as it arrives. There is no time limit.

## State for other programs

`main.py --config config.yaml --status` prints one JSON object. It changes nothing, and it can be
used while the queue runs. If the configuration or the state are not valid, it prints the reason to
standard error and exits with `2`.

- `input_dir`, `output_dir`, `log_file`, `mode`: from the configuration.
- `running`, `pid`: whether a queue is using this state file. `SIGTERM` stops it cleanly.
- `state`: `pending`, `running`, `complete`, `review`, `failed` or `interrupted`, with a `message`.
- `waiting`: while the queue runs but cannot start a clip, `reason` (`in_use`, `hours` or `machine`) and
  `message`. Otherwise, `null`.
- `clips`: a list with `name`, `status`, `stage` and `percent` (only while it renders), `error`,
  `warnings` and `output_dir`. `status` is `pending`, `running`, `completed`, `review`, `failed`,
  `interrupted` or `changed`: the input file is newer than what is known about it.

## What the queue verifies

- That the folders of the requested outputs are there, and no others.
- Frames, dimensions and names against the result, and that they are mattes with `R=G=B`:
  `uint8` PNG, or EXR with values from 0 to 1. Only the RGB channels of the EXR are read.
- That the input has not changed during the render (SHA-256).
- That Sammie is not silent for more than `stall_timeout` seconds. To cancel, it
  sends SIGTERM, waits 20 seconds and ends the whole process group with SIGKILL.

## Checks of the computer

Before each clip, and after one fails, the queue runs a short script with Sammie's Python that uses the GPU
with PyTorch. It is left out without an NVIDIA card with its driver, with `CUDA_VISIBLE_DEVICES` empty or
`-1`, with a PyTorch that is not for CUDA, and with the `force_cpu` setting of Sammie. After a failure, it
also runs `--check` with the same job: if there is no answer, the problem is not the clip.

## Folder of jobs

Each machine tells in `waiting`, inside its file of `workers/`, why it takes no jobs. A job that it gives back
because of a problem of its own is left as `interrupted`, with the count in `machine_failures`.

The format of the shared folder is described at the top of
[roto_render_queue/job_folder.py](roto_render_queue/job_folder.py). Sammie-Roto-2 has the same file in
`sammie/job_folder.py`: a change has to be made in both, with another `VERSION` if the old one cannot
read it.
