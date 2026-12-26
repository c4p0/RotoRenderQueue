# RotoRenderQueue

**English** | [Español](README.es.md)

A Linux queue that mattes a whole folder of clips with
[Sammie-Roto-2](https://github.com/Zarxrax/Sammie-Roto-2). There are three ways to say what
to select, and they can be combined:

- **By text**: write `person`, for example, and the queue finds it in every video. No points
  have to be added first.
- **Saved projects**: prepare the clips in Sammie, save them as `.sammie` projects, and the
  queue renders the whole folder.
- **By hand**: when the text does not work on a clip, the queue opens Sammie to select it,
  one clip after another, and renders them all later.

Requirements:

- Linux with Python 3.10+.
- A Sammie-Roto-2 that has `sammie/headless.py` and, to select by hand,
  `sammie/select_points.py`. To select by text it needs text search installed (the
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
| `mode` | Which inputs to use: `mixed`, `projects` or `auto` |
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

Other options:

| Option | What it does |
| --- | --- |
| `--select` | Selects by text and opens Sammie with the clips to review |
| `--select "shot_03*"` | Opens the clips that match, even if their selection looks good |
| `--select --render` | The same, and then renders everything |
| `--only "scene_03/*"` | Uses only the clips that match |
| `--redo "shot_03*"` | Renders finished clips again. The previous output is moved to `replaced/` |
| `--redo-changed` | The same, but only for the finished clips whose input file changed |
| `--status` | Only prints the state of the queue as JSON, also while it runs |
| `--model MatAnyone2` | Uses another matting model for all the clips |

Patterns are compared with the path of the clip inside the input folder, with its extension.
Write them in quotes. To select again a clip that is already rendered:
`--select "shot_03*" --render --redo "shot_03*"`.

Clips added to the input folder, or replaced, while the queue renders are rendered at the end of
the same run.

### From Sammie

The **Queue** menu of [this Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/feat/text-search)
adds the open project to the input folder, starts the queue, shows how each clip is going and stops
it. The first time it asks for the folder of RotoRenderQueue and for `config.yaml`, whose `mode` has
to be `projects` or `mixed`. The queue goes on if Sammie is closed. It starts with `--redo-changed`,
so a finished project that is added again is rendered again, and its previous output goes to
`replaced/`.

## Input

`mode` chooses what is used from the input folder:

- `mixed` (default): videos and `.sammie` projects.
- `projects`: only `.sammie` projects, with the points and settings saved in them.
  `selection` and `settings` are not needed. A project without points is left to review.
- `auto`: only videos, selected by text.

About each kind of file:

- `.mov .mp4 .m4v .mkv .avi .webm` videos: selected by text with `selection` and
  `settings`, which `exceptions` can change for some clips.
- `.sammie` projects: they use their saved points and settings. If they have no points,
  the text is searched for, except in `projects` mode. Only an exception or `--model` changes their settings.
- In `mixed` mode, if a video has a `.sammie` with the same name next to it, the project is used.

## Clips to review

If nothing is found, or the number of objects is not the one in `expected`, the clip is
marked `review`: it is not rendered and the queue goes on. There are several ways to solve it:

- Select it by hand with `--select`.
- Give several texts, as in `text: ["person", "dancer"]`: each one is only tried if the
  previous ones were not clear.
- Add an exception with another text, or without `expected`.

Then run the queue again.

### Selecting by hand

`--select` first makes the automatic selection of the clips that are not rendered yet. Then it
opens Sammie with each unclear one, with what was found already marked. Correct the points
and use the buttons at the top:

- **Save and next**: keeps the points and goes to the next clip.
- **Skip**: leaves the clip to review.
- **Finish**: closes the window. What was saved is kept, and `--select` continues with the rest.

Only the points are kept, in `selections/` inside the output folder: the input folder is not
changed, and the clip is rendered with the settings of the queue, not the ones moved in the
window. To go back to the automatic selection, delete the clip's file there. If the video
changes, it has to be selected again.

The window uses its own session, so the one open in Sammie is not touched. It needs a desktop:
over SSH, `--select` only gives an error.

### Limits of selecting by text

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
validated again. If its input, selection or settings change, use `--redo` to render it
again. Ctrl+C stops the queue cleanly, and running it again continues where it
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
