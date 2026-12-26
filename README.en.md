# RotoRenderQueue

[Español](README.md) | **English**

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

The configuration keys, the console messages and the reports are in Spanish. These are
the main keys:

| Key | Meaning |
| --- | --- |
| `directorio_base` | Folder with the videos and projects |
| `directorio_salida_base` | Output folder |
| `ruta_sammie` | Sammie-Roto-2 folder |
| `salidas` | Outputs: `juntos` (together), `separados` (separate), `exr` |
| `seleccion` | What to select: `texto` (text), `objetos` (objects), `esperados` (expected number), `umbral` (threshold) |
| `ajustes` | Sammie settings |
| `excepciones` | A different selection or settings for some clips |
| `excluir` | Files to leave out |

## Usage

```bash
# 1. See what will be selected, in a few seconds per clip
./.venv/bin/python roto_render_queue/main.py --config config.yaml --preview

# 2. Render
./.venv/bin/python roto_render_queue/main.py --config config.yaml
```

The first step creates `vista_previa/index.html` in the output folder, with an image of
the selection of every clip and the unclear ones first.

## Input

- `.mov .mp4 .m4v .mkv .avi .webm` videos: selected by text with `seleccion` and
  `ajustes`, which `excepciones` can change for some clips.
- `.sammie` projects: they use their saved points and settings. If they have no points,
  the text is searched for. Only an exception or `--modelo` changes their settings.
- If a video has a `.sammie` with the same name next to it, the project is used.

## Clips to review

If nothing is found, or the number of objects is not the one in `esperados`, the clip is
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
`reporte.txt` and a subfolder for each option in `salidas`:

- `juntos`: `combined/`, RGB `uint8` PNG without alpha, with all the objects.
- `separados`: `object_0/`, `object_1/`…, the same for each object.
- `exr`: `exr/`, 16-bit EXR with all the objects in RGB and a layer for each object
  (`Object_0.Y`…). Sammie's matte is 8-bit, so this is no more precise than the PNG: the
  advantage is having everything in one file per frame.

Frames are numbered from `0000`. The output folder also gets `resumen_cola.md` and
`resumen_cola.json`.

The queue never overwrites an output. A finished clip is skipped after its files are
validated again. If its input, selection or settings change, move or delete its folder to
render it again. Ctrl+C stops the queue cleanly, and running it again continues where it
left off.

Exit codes: `0` all good, `1` some failure, `2` invalid configuration, `3` there are
clips to review, `130` interrupted.

## Coming from the Samosa version

Samosa is no longer used. Start from `config.example.yaml`: `ruta_sammie` replaces
`servidor_samosa`, and `ajustes.matany_model` replaces `modelo_matting`. Move the old
`estado_cola.json` somewhere else. Each clip now has its own output folder: before,
`toma/plano.sammie` was written to `toma/`, and now it goes to `toma/plano/`.

## Tests without a GPU

```bash
./.venv/bin/python -m unittest -v
```

They use a simulated Sammie. The contract between the two programs is in
[API_NOTES.md](API_NOTES.md) (in Spanish).
