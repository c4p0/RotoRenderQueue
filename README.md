# RotoRenderQueue

**English** | [Español](README.es.md)

A Linux queue that mattes a whole folder of videos with
[Sammie-Roto-2](https://github.com/Zarxrax/Sammie-Roto-2), without opening its interface.
Say what to select with a text, such as `person`, and the queue finds it, tracks it and
extracts the matte of every clip. No points have to be added first.

Requirements:

- Linux with Python 3.10+.
- A Sammie-Roto-2 that has `sammie/headless.py`, with text search installed (the
  installer asks about it). Missing models are downloaded the first time.
- This package's dependencies.

```bash
./scripts/dependencies.sh --install
cp config.example.yaml config.yaml   # then change the paths
```

The main keys of `config.yaml` (`config.example.yaml` explains all of them):

| Key | Meaning |
| --- | --- |
| `language` | Language of the messages, reports and preview: `en` or `es` |
| `input_dir` | Folder with the videos and projects |
| `output_dir` | Output folder |
| `sammie_path` | Sammie-Roto-2 folder |
| `outputs` | `combined`, `separate`, `exr`: one or more |
| `selection` | What to select: `text`, `objects`, `expected` number and `threshold` |
| `settings` | Sammie settings |
| `exceptions` | A different selection or settings for some clips |
| `exclude` | Files to leave out |

The reasons and warnings that come from Sammie are always in English.

## Usage

```bash
# 1. See what will be selected, in a few seconds per clip
./.venv/bin/python roto_render_queue/main.py --config config.yaml --preview

# 2. Render
./.venv/bin/python roto_render_queue/main.py --config config.yaml
```

The first step creates `preview/index.html` in the output folder, with an image of
the selection of every clip and the unclear ones first.

## Input

- `.mov .mp4 .m4v .mkv .avi .webm` videos: selected by text with `selection` and
  `settings`, which `exceptions` can change for some clips.
- `.sammie` projects: they use their saved points and settings. If they have no points,
  the text is searched for. Only an exception or `--model` changes their settings.
- If a video has a `.sammie` with the same name next to it, the project is used.

## Clips to review

If nothing is found, or the number of objects is not the one in `expected`, the clip is
marked `review`: it is not rendered and the queue goes on. To solve it, add an exception,
or open the video in Sammie, add the points and save the project next to the video with
the same name. Then run the queue again.

Limits of selecting by text:

- Five frames spread over the clip are searched, but the selection is made on only one:
  the first, unless the detection is quite a bit more certain on another. If someone
  enters later, the preview and the report warn that the number of objects changes.
- Each video must be a single shot. If it has cuts, the matte fails around them.
- It finds people and whole things. With a garment (`red shirt`) it selects the person.

## Output

Each clip has its own folder, `<output folder>/<clip path without extension>/`, with a
`report.txt` and a subfolder for each option in `outputs`:

- `combined`: `combined/`, RGB `uint8` PNG without alpha, with all the objects.
- `separate`: `object_0/`, `object_1/`…, the same for each object.
- `exr`: `exr/`, 16-bit EXR with all the objects in RGB and a layer for each object
  (`Object_0.Y`…). Sammie's matte is 8-bit, so this is no more precise than the PNG: the
  advantage is having everything in one file per frame.

Frames are numbered from `0000`. The output folder also gets `queue_summary.md` and
`queue_summary.json`.

The queue never overwrites an output. A finished clip is skipped after its files are
validated again. If its input, selection or settings change, move or delete its folder to
render it again. Ctrl+C stops the queue cleanly, and running it again continues where it
left off.

Exit codes: `0` all good, `1` some failure, `2` invalid configuration, `3` there are
clips to review, `130` interrupted.

## Coming from an earlier version

Configurations with the first key names, in Spanish (`directorio_base`, `seleccion`…), still
work, and show the messages in Spanish unless `language` says otherwise. Finished clips stay
valid. Some files have a new name: `report.txt`, `queue_summary.*` and `preview/` were
`reporte.txt`, `resumen_cola.*` and `vista_previa/`.

To change a configuration to the new names, keep the same state file: for example,
`state_file: "estado_cola.json"`.

From the Samosa version, which is no longer used, start from `config.example.yaml`:
`sammie_path` replaces `servidor_samosa`, and `settings.matany_model` replaces
`modelo_matting`. Move the old `estado_cola.json` somewhere else. Each clip now has its own output folder: before,
`scene/shot.sammie` was written to `scene/`, and now it goes to `scene/shot/`.

## Tests without a GPU

```bash
./.venv/bin/python -m unittest -v
```

They use a simulated Sammie. The contract between the two programs is in
[API_NOTES.md](API_NOTES.md).
