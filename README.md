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

![A frame of a clip and, next to it, the matte of the rabbit](docs/example.jpg)

A frame and its matte, made by the queue with the text `rabbit`, `objects: largest` and `grow: 0`.
Image: [Big Buck Bunny](https://peach.blender.org/), © 2008 Blender Foundation, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/); the matte was added.

Requirements:

- Linux with Python 3.10+.
- [This Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue), the
  `render-queue` branch of a fork. The original one does not have `sammie/headless.py` or
  `sammie/select_points.py`, which the queue needs. To select by text, answer yes to text search in
  its installer. Missing models are downloaded the first time.
- This package's dependencies.

```bash
git clone -b render-queue https://github.com/c4p0/Sammie-Roto-2.git
bash Sammie-Roto-2/install.sh

git clone https://github.com/c4p0/RotoRenderQueue.git
cd RotoRenderQueue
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

To refine the edges of the mattes, add `matany_refine: true` to `settings`. It works with
`matany_model: MatAnyone2` or `MatAnyone-E`, and the other models ignore it. It needs the same optional
install of Sammie as text search, and a copy of `render-queue` from December 30, 2026 or later: older ones
reject the setting. It helps most with 1080p video, and matting takes several times longer. See
[Refine edges](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue#refine-edges-optional).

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
| `--watch` | Does not end: waits for new clips and renders them, until it is stopped |
| `--status` | Only prints the state of the queue as JSON, also while it runs |
| `--model MatAnyone2` | Uses another matting model for all the clips |

Patterns are compared with the path of the clip inside the input folder, with its extension.
Write them in quotes. To select again a clip that is already rendered:
`--select "shot_03*" --render --redo "shot_03*"`.

Clips added to the input folder, or replaced, while the queue renders are rendered at the end of
the same run.

### From Sammie

The **Queue** menu of [this Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue)
adds the open project to the input folder, starts the queue, shows how each clip is going and stops
it. The first time it asks for the folder of RotoRenderQueue and for `config.yaml`, whose `mode` has
to be `projects` or `mixed`. The queue goes on if Sammie is closed. It starts with `--redo-changed`,
so a finished project that is added again is rendered again, and its previous output goes to
`replaced/`.

![The Render Queue window with four clips: one finished, one that needs review, one rendering and one waiting](docs/queue-status.png)

**Queue > Queue Status** while the queue renders.

## Several computers

With a shared folder (NFS, SMB or any other), the stations only prepare the clips and other machines
render them. The same folder works for one computer, for several stations with one render machine,
and for several render machines that share the work.

Nothing listens on the network: everything is done with files in that folder. Whoever can write in
it can change the queue, so give access only to the team.

Every station and render machine has to be able to read and write what the others create there. If they
use different users, put them in the same group, give the folder to it with `chmod 2775`, and use
`umask 002`; or mount the folder with the same user everywhere. A job that a machine cannot use is
left out, with a message in its log, and the others go on.

### Render machine

It needs Linux, this repository and [the same Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue).

```bash
cp worker.example.yaml worker.yaml   # then change the paths
./.venv/bin/python roto_render_queue/worker.py --config worker.yaml --create   # only once, with the folder empty
./.venv/bin/python roto_render_queue/worker.py --config worker.yaml
```

It waits for jobs until it is stopped; with `--once` it ends when there are none. To start it with
the computer, use [scripts/roto-render-worker.service](scripts/roto-render-worker.service).

| Key | Meaning |
| --- | --- |
| `jobs_dir` | The shared folder, with the path that it has on this machine |
| `work_dir` | Local folder for the temporary files. A different one for each program that renders |
| `name` | Name shown in Sammie |
| `models`, `max_resolution` | What this machine can render. The rest is left for others |
| `output_dir` | Where the mattes go. By default, next to each job in the shared folder |

For more render machines, repeat the same on each one with the same shared folder, without `--create`.

### Stations

In [this Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue), choose **Queue >
Queue Settings > Send to the render machines of a shared folder**. RotoRenderQueue is not needed there.

- **Add to Queue** copies the project to the shared folder. Two clips with the same name do not collide.
- **Queue Status** shows the clips of everybody and the machines, and can cancel, repeat, give
  priority, delete and pause.

### What happens if something fails

- **A machine is stopped** in an orderly way: its clip goes back to the queue at once.
- **A machine dies**: after 3 minutes without news, another one that is free starts its clip again.
  If it is the only one, it does it when it comes back. A clip that is left halfway 3 times is
  marked as failed.
- **The network fails**: the machine goes on rendering and delivers the result when it comes back.
  If another machine took the clip meanwhile, only one result is kept.
- **The clocks of the computers differ**: it does not matter.

The finished jobs stay in the shared folder, with their projects, until somebody deletes them.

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
- Hidden folders and recycle bins are not looked at. Linked folders are not followed, and the log says so.
- A file that cannot be used, because it is a link, it cannot be read or its name is not UTF-8, is marked
  as failed, and the others are rendered.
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

The queue never overwrites an output. A finished clip is skipped if its files are the same, by
their size and date, and otherwise they are validated again. Two queues cannot use the same output
folder at once. If its input, selection or settings change, use `--redo` to render it
again. Ctrl+C stops the queue cleanly, and running it again continues where it
left off.

The logs are rotated at 10 MB, and the last three are kept.

Exit codes: `0` all good, `1` some failure, `2` invalid configuration, `3` there are
clips to review, `130` interrupted.

If a clip runs out of GPU memory because other programs are using it, the queue waits up to
`gpu_wait` seconds (1800 by default) for the memory to be free, and tries again. If the clip does
not fit even with the GPU for itself, it fails without waiting.

## When it renders

By default, a new clip starts as soon as the previous one ends. With these keys, of `config.yaml` or
`worker.yaml`, it can wait:

| Key | Meaning |
| --- | --- |
| `only_when_idle: 15` | Only after 15 minutes without keyboard or mouse, for a computer that somebody also works on |
| `render_hours: "20:00-07:00"` | Only at these hours of the computer |
| `min_free_gb: 2` | Only with this space free in the disks where it writes. 2 by default |

The clip that is being rendered always ends, even if somebody comes back or the hours are over: stopping it
would lose what is done. `--status` and the windows of Sammie tell why the queue waits.

`only_when_idle` needs an X11 session. With Wayland, or if the session cannot be read, the log warns and the
queue renders without looking at it. The service of a render machine may need this once, inside the desktop
session: `systemctl --user import-environment DISPLAY XAUTHORITY`, and then to be started again.

### If the computer has a problem

Before each clip, the queue checks the free space and, with an NVIDIA card, that the GPU works. Otherwise
Sammie would go on with the processor, which takes hours. If a clip fails, it also checks that Sammie runs.
When the problem is the computer and not the clip, the clip is not marked as failed:

- **The queue of one computer** stops with the reason, and the clips wait for the next run. With `--watch`,
  it looks again every minute and goes on when it is solved.
- **A render machine** gives its clip back and takes no more until it is solved, so the others render them.

If the computer fails 3 times with the same clip, that clip is marked as failed.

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
