#!/usr/bin/env python3
"""Resumable serial queue that mattes videos and projects with Sammie-Roto-2, without its interface."""

from __future__ import annotations

import argparse
import copy
import errno
import fcntl
import fnmatch
import hashlib
import html
import json
import logging
import logging.handlers
import math
import os
import queue as queues
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")  # OpenCV reads it when imported

import cv2
import numpy as np
import yaml

if __package__:
    from .availability import MAX_MACHINE_FAILURES, Availability, parse_hours
    from .messages import set_language, tr
else:
    from availability import MAX_MACHINE_FAILURES, Availability, parse_hours
    from messages import set_language, tr


MATTING_MODELS = {"VideoMaMa", "MatAnyone", "MatAnyone2", "MatAnyone-E"}
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm"}
PROJECT_EXTENSION = ".sammie"
OUTPUT_TYPE = "Matting-Matte"
OUTPUTS = ("combined", "separate", "exr")
SAMMIE_MODULE = "sammie.headless"
SELECT_MODULE = "sammie.select_points"
MODES = {  # Which inputs are used
    "mixed": VIDEO_EXTENSIONS | {PROJECT_EXTENSION},
    "projects": {PROJECT_EXTENSION},
    "auto": VIDEO_EXTENSIONS,
}
LANGUAGES = ("en", "es")
AVAILABILITY = {"only_when_idle": 0, "render_hours": None, "min_free_gb": 2}  # When a computer renders, by default
# Names in the first configurations, which were in Spanish
OLD_KEYS = {
    "directorio_base": "input_dir", "directorio_salida_base": "output_dir", "ruta_sammie": "sammie_path",
    "salidas": "outputs", "seleccion": "selection", "ajustes": "settings", "excepciones": "exceptions",
    "excluir": "exclude", "reintentos_trabajo": "job_retries", "tiempo_sin_progreso": "stall_timeout",
    "archivo_estado": "state_file", "archivo_log": "log_file", "patron": "pattern", "texto": "text",
    "objetos": "objects", "esperados": "expected", "umbral": "threshold",
}
OLD_VALUES = {"juntos": "combined", "separados": "separate", "todos": "all", "mayor": "largest"}
CHECK_TIMEOUT = 60.0
SETTLE_SECONDS = 10  # A new input that changed more recently may still be being copied
WATCH_SECONDS = 5  # Between two looks for new clips with --watch
WATCH_RETRY_SECONDS = 30  # After an error with --watch
MAX_LOOKS = 3  # Times that a run takes a clip whose file keeps changing
CANCEL_TIMEOUT = 20.0
GPU_CHECK_SECONDS = 10.0  # Between two looks at the free memory of the GPU
GPU_CHECKS = 3            # Looks in a row with enough free memory before trying again
OTHER_PROGRAMS_BYTES = 2**30     # With less in use by others, such as the desktop, waiting is useless
MEMORY_MARGIN_BYTES = 512 * 2**20  # More free memory than there was when it ran out
KILL_TIMEOUT = 5.0
# With the Python of Sammie. The last line is empty if the GPU works, or if Sammie does not use it
GPU_SCRIPT = """
import torch
problem = ""
try:
    from sammie.settings_manager import get_settings_manager
    force_cpu = get_settings_manager().get_app_setting("force_cpu", 0)
except Exception:
    force_cpu = False
if torch.version.cuda and not force_cpu:
    try:
        torch.zeros(1, device="cuda")
    except Exception as e:
        if "out of memory" not in str(e).lower():  # other programs are using it, and that is waited for later
            problem = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
print("\\n" + problem)
"""
STATE_SCHEMA_VERSION = 3
PREVIEW_DIR_NAME = "preview"
REPORT_NAME = "report.txt"
OLD_REPORT_NAME = "reporte.txt"  # Still accepted in outputs that are already finished
STAGING_DIR_NAME = ".staging"
SELECTIONS_DIR_NAME = "selections"
REPLACED_DIR_NAME = "replaced"
RECYCLE_BINS = {"$recycle.bin", "#recycle", "@recycle", "@eadir"}  # Of Windows and of some network disks
SYSTEM_FILES = {".ds_store", "thumbs.db", "ehthumbs.db", "desktop.ini", ".directory"}
LOG_BYTES = 10 * 2**20  # Each log is rotated at this size
OLD_LOGS = 3
# Some file systems only keep the time of a change with a precision of 2 seconds
TRUSTED_AGE_SECONDS = 3


class QueueError(RuntimeError):
    """Expected operating error of the queue."""


class ConfigError(QueueError):
    """Invalid configuration."""


class LockHeld(QueueError):
    """Another instance is working."""


class InterruptedRun(QueueError):
    """Interruption requested by the user or the system."""


class ReviewNeeded(QueueError):
    """The automatic selection is unclear and a person has to look at it."""


class InputChanged(QueueError):
    """The input is not the one that was looked at, so trying again with the same data is useless."""


class GpuBusy(QueueError):
    """Other programs kept the memory of the GPU for as long as it can be waited for."""


class MachineProblem(QueueError):
    """This computer cannot render now, so its clips have to wait instead of failing."""


@dataclass(frozen=True)
class ClipOverride:
    pattern: str
    selection: dict[str, object]
    settings: dict[str, object]


@dataclass(frozen=True)
class QueueConfig:
    language: str
    mode: str
    base_dir: Path
    output_base: Path
    sammie_root: Path
    python: Path
    selection: dict[str, object]
    settings: dict[str, object]
    overrides: tuple[ClipOverride, ...]
    exclude: tuple[str, ...]
    outputs: tuple[str, ...]
    model_override: str | None
    job_retries: int
    stall_timeout: float
    gpu_wait: float
    only_when_idle: float
    render_hours: str | None
    min_free_gb: float
    state_file: Path
    log_file: Path


@dataclass(frozen=True)
class Project:
    """A clip: a video, or a .sammie project."""
    identifier: str
    path: Path
    output_dir: Path
    selection: dict[str, object] = field(default_factory=dict)
    settings: dict[str, object] = field(default_factory=dict)
    outputs: tuple[str, ...] = ("combined",)
    search: bool = True  # Search for the text if there are no points
    points: tuple[dict[str, object], ...] | None = None  # Selected by hand with --select
    points_input_hash: str | None = None
    problem: str | None = None  # Why it cannot be used. It fails without stopping the others

    @property
    def is_project(self) -> bool:
        return self.path.suffix.lower() == PROJECT_EXTENSION

    def fingerprint(self) -> str:
        """Hash of everything that changes the result, besides the input file."""
        # These names stay as they were: changing them would invalidate the finished clips
        payload = {
            "seleccion": self.selection,
            "ajustes": self.settings,
            "tipo_salida": OUTPUT_TYPE,
            "salidas": self.outputs,
        }
        if self.points is not None:  # The text does not matter then
            payload["seleccion"] = None
            payload["puntos"] = self.points
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SequenceReport:
    frame_count: int
    total_bytes: int
    width: int
    height: int


@dataclass(frozen=True)
class RunSummary:
    discovered: int
    completed: int
    skipped: int
    failed: int
    review: int = 0


REPORT_JSON_NAME = "queue_summary.json"
REPORT_MARKDOWN_NAME = "queue_summary.md"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _elapsed_seconds(started_at: object, finished_at: object) -> float:
    if not isinstance(started_at, str) or not isinstance(finished_at, str):
        return 0.0
    try:
        started = datetime.fromisoformat(started_at)
        finished = datetime.fromisoformat(finished_at)
    except ValueError:
        return 0.0
    return max(0.0, (finished - started).total_seconds())


def _duration_text(seconds: float) -> str:
    whole = max(0, int(seconds))
    hours, remainder = divmod(whole, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _mapping(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ConfigError(tr("{name} must be a YAML mapping", name=name))
    return value


def _check_keys(mapping: dict[str, object], required: set[str], optional: set[str], name: str) -> None:
    missing = sorted(required - set(mapping))
    unknown = sorted(set(mapping) - required - optional)
    if missing or unknown:
        parts = []
        if missing:
            parts.append(tr("missing: ") + ", ".join(missing))
        if unknown:
            parts.append(tr("not allowed: ") + ", ".join(unknown))
        raise ConfigError(tr("Invalid keys in {name} ({problems})", name=name, problems="; ".join(parts)))


def _string(mapping: dict[str, object], key: str) -> str:
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(tr("{key} must be a non-empty text", key=key))
    return value.strip()


def _number(mapping: dict[str, object], key: str, *, allow_zero: bool) -> float:
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(tr("{key} must be a number", key=key))
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(tr("{key} must be finite", key=key))
    if number < 0 or (not allow_zero and number == 0):
        qualifier = tr("zero or more") if allow_zero else tr("more than zero")
        raise ConfigError(tr("{key} must be {qualifier}", key=key, qualifier=qualifier))
    return number


def _integer(mapping: dict[str, object], key: str, *, allow_zero: bool) -> int:
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(tr("{key} must be an integer", key=key))
    if value < 0 or (not allow_zero and value == 0):
        qualifier = tr("zero or more") if allow_zero else tr("more than zero")
        raise ConfigError(tr("{key} must be {qualifier}", key=key, qualifier=qualifier))
    return value


def _hours(mapping: dict[str, object], key: str) -> str | None:
    value = mapping[key]
    if value is not None and (not isinstance(value, str) or parse_hours(value) is None):
        raise ConfigError(tr('{key} must be like "20:00-07:00"', key=key))
    return value


def _absolute_path(mapping: dict[str, object], key: str) -> Path:
    path = Path(_string(mapping, key)).expanduser()
    if not path.is_absolute():
        raise ConfigError(tr("{key} must be an absolute path", key=key))
    return path.resolve(strict=False)


def _config_relative_path(mapping: dict[str, object], key: str, config_dir: Path) -> Path:
    path = Path(_string(mapping, key)).expanduser()
    if not path.is_absolute():
        path = config_dir / path
    return path.resolve(strict=False)


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _current_names(mapping: dict[str, object], name: str) -> dict[str, object]:
    """Accept the Spanish names of the first version for the keys and their values."""
    result: dict[str, object] = {}
    for key, value in mapping.items():
        new_key = OLD_KEYS.get(key, key)
        if new_key in result:
            raise ConfigError(tr("{name}.{key} is repeated, with its old name and the new one", name=name, key=new_key))
        if new_key in ("outputs", "objects"):
            if isinstance(value, str):
                value = OLD_VALUES.get(value, value)
            elif isinstance(value, list):
                value = [OLD_VALUES.get(item, item) if isinstance(item, str) else item for item in value]
        result[new_key] = value
    return result


def _selection(value: object, name: str) -> dict[str, object]:
    """Validate a selection from the configuration."""
    data = _current_names(_mapping(value, name), name)
    _check_keys(data, set(), {"text", "objects", "expected", "threshold"}, name)
    result: dict[str, object] = {}
    if "text" in data:
        texts = data["text"]
        if isinstance(texts, list) and texts and all(isinstance(text, str) and text.strip() for text in texts):
            result["text"] = [text.strip() for text in texts]
        else:
            result["text"] = _string(data, "text")
    if "objects" in data:
        objects = data["objects"]
        if objects in ("all", "largest") or (
            isinstance(objects, int) and not isinstance(objects, bool) and objects >= 1
        ):
            result["objects"] = objects
        else:
            raise ConfigError(tr("{name}.objects must be all, largest or a number from 1", name=name))
    if "expected" in data:
        result["expected"] = (
            None if data["expected"] is None else _integer(data, "expected", allow_zero=False)
        )
    if "threshold" in data:
        threshold = _number(data, "threshold", allow_zero=False)
        if threshold >= 1:
            raise ConfigError(tr("{name}.threshold must be less than 1", name=name))
        result["threshold"] = threshold
    return result


def _text_list(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ConfigError(tr("{name} must be a list of texts", name=name))
    return tuple(value)


def _find_python(sammie_root: Path) -> Path:
    for folder in (".venv", "venv"):
        python = sammie_root / folder / "bin" / "python"
        if python.is_file() and os.access(python, os.X_OK):
            return python
    raise ConfigError(tr("There is no executable interpreter in {folder}/.venv/bin/python", folder=sammie_root))


def load_config(config_path: Path, model_override: str | None = None) -> QueueConfig:
    set_language("en")
    try:
        path = config_path.expanduser().resolve(strict=True)
        config_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(tr("The configuration {path} cannot be read: {error}", path=config_path, error=exc)) from exc
    try:
        loaded = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise ConfigError(tr("Invalid YAML in {path}: {error}", path=path, error=exc)) from exc
    data = _mapping(loaded, "configuration")
    old_names = any(key in data for key in OLD_KEYS)
    language = data.get("language", "es" if old_names else "en")
    if language not in LANGUAGES:
        raise ConfigError(tr("language must be one of: {names}", names=", ".join(LANGUAGES)))
    set_language(str(language))
    if "servidor_samosa" in data:
        raise ConfigError(
            tr(
                "The configuration is from the Samosa version. The queue now uses Sammie directly: "
                "start from config.example.yaml, with sammie_path instead of servidor_samosa and "
                "settings.matany_model instead of modelo_matting",
            )
        )
    data = _current_names(data, "configuration")
    mode = data.get("mode", "mixed")
    if not isinstance(mode, str) or mode not in MODES:
        raise ConfigError(tr("mode must be one of: {names}", names=", ".join(MODES)))
    # Saved projects already have their points and settings
    for_videos = {"selection", "settings"}
    _check_keys(
        data,
        {"input_dir", "output_dir", "sammie_path"} | (set() if mode == "projects" else for_videos),
        for_videos | {"language", "mode", "outputs", "exceptions", "exclude", "job_retries", "stall_timeout",
         "gpu_wait", "state_file", "log_file"} | set(AVAILABILITY),
        "configuration",
    )
    data = {
        "selection": {}, "settings": {}, "outputs": ["combined"], "exceptions": [], "exclude": [],
        "job_retries": 1, "stall_timeout": 1800, "gpu_wait": 1800, **AVAILABILITY,
        "state_file": "estado_cola.json" if old_names else "queue_state.json",
        "log_file": "cola_sammie.log" if old_names else "sammie_queue.log",
        **data,
    }

    base_dir = _absolute_path(data, "input_dir")
    output_base = _absolute_path(data, "output_dir")
    if not base_dir.is_dir():
        raise ConfigError(tr("input_dir does not exist or is not a folder: {path}", path=base_dir))
    if _paths_overlap(base_dir, output_base):
        raise ConfigError(tr("input_dir and output_dir cannot overlap"))

    sammie_root = _absolute_path(data, "sammie_path")
    if not (sammie_root / "sammie" / "headless.py").is_file():
        raise ConfigError(tr(
            "sammie_path does not contain a Sammie-Roto-2 with sammie/headless.py: {path}",
            path=sammie_root,
        ))

    if model_override is not None and model_override not in MATTING_MODELS:
        raise ConfigError(tr("matting model not allowed: {model}", model=model_override))
    if not isinstance(data["exceptions"], list):
        raise ConfigError(tr("exceptions must be a list"))
    overrides = []
    for index, value in enumerate(data["exceptions"], start=1):
        name = f"exceptions[{index}]"
        item = _current_names(_mapping(value, name), name)
        _check_keys(item, {"pattern"}, {"selection", "settings"}, name)
        overrides.append(ClipOverride(
            _string(item, "pattern"),
            _selection(item.get("selection", {}), f"{name}.selection"),
            _mapping(item.get("settings", {}), f"{name}.settings"),
        ))
    selection = _selection(data["selection"], "selection")
    if "text" not in selection and mode != "projects":
        raise ConfigError(tr("selection.text is required"))

    outputs = _text_list(data["outputs"], "outputs")
    if not outputs or set(outputs) - set(OUTPUTS):
        raise ConfigError(tr("outputs must have one or more of: {names}", names=", ".join(OUTPUTS)))

    config_dir = path.parent
    state_file = _config_relative_path(data, "state_file", config_dir)
    log_file = _config_relative_path(data, "log_file", config_dir)
    if state_file == log_file:
        raise ConfigError(tr("state_file and log_file must be different"))
    return QueueConfig(
        language=str(language),
        mode=mode,
        base_dir=base_dir,
        output_base=output_base,
        sammie_root=sammie_root,
        python=_find_python(sammie_root),
        selection=selection,
        settings=_mapping(data["settings"], "settings"),
        overrides=tuple(overrides),
        exclude=_text_list(data["exclude"], "exclude"),
        outputs=tuple(name for name in OUTPUTS if name in outputs),
        model_override=model_override,
        job_retries=_integer(data, "job_retries", allow_zero=True),
        stall_timeout=_number(data, "stall_timeout", allow_zero=False),
        gpu_wait=_number(data, "gpu_wait", allow_zero=True),
        only_when_idle=_number(data, "only_when_idle", allow_zero=True),
        render_hours=_hours(data, "render_hours"),
        min_free_gb=_number(data, "min_free_gb", allow_zero=True),
        state_file=state_file,
        log_file=log_file,
    )


def configure_logging(path: Path) -> logging.Logger:
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("sammie_batch_queue")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z"
    )
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    file_handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=LOG_BYTES, backupCount=OLD_LOGS, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(console)
    logger.addHandler(file_handler)
    return logger


def _clip_options(
    config: QueueConfig, identifier: str, is_project: bool
) -> tuple[dict[str, object], dict[str, object]]:
    """Selection and settings of a clip. The last matching exception wins."""
    selection = dict(config.selection)
    # A project already has the settings it was prepared with
    settings = {} if is_project else dict(config.settings)
    for override in config.overrides:
        if _matches(identifier, (override.pattern,)):
            selection.update(override.selection)
            settings.update(override.settings)
    if config.model_override is not None:
        settings["matany_model"] = config.model_override
    return selection, settings


def _matches(identifier: str, patterns: tuple[str, ...]) -> bool:
    # The name itself also counts, because brackets have a meaning in a pattern
    return any(identifier == pattern or fnmatch.fnmatchcase(identifier, pattern) for pattern in patterns)


def selection_path(config: QueueConfig, identifier: str) -> Path:
    return config.output_base / SELECTIONS_DIR_NAME / f"{identifier}.json"


def load_selection(path: Path) -> tuple[tuple[dict[str, object], ...] | None, str | None]:
    """Points selected by hand for a clip, and the hash of the input they were made for."""
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        points, input_hash = data["points"], data["input_sha256"]
        if not isinstance(points, list) or not points or not isinstance(input_hash, str):
            raise ValueError("points")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise QueueError(tr("The saved selection {path} cannot be read: {error}", path=path, error=exc)) from exc
    return tuple(points), input_hash


def _printable(text: object) -> str:
    """The text without the bytes of a name that are not UTF-8, which cannot be written anywhere."""
    return str(text).encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _is_system_file(path: Path) -> bool:
    """Files that the system leaves in a folder when somebody looks at it."""
    name = path.name.lower()
    return name in SYSTEM_FILES or name.startswith(("._", ".nfs", ".fuse_hidden"))


def _input_files(config: QueueConfig, warn: Callable[[str], None]) -> list[Path]:
    """Every file of the input folder, without hidden folders or recycle bins."""
    def on_error(exc: OSError) -> None:
        if Path(exc.filename) == config.base_dir:
            raise exc
        warn(tr("This folder cannot be read, so its clips are left out: {error}", error=_printable(exc)))

    files = []
    for folder, folders, names in os.walk(config.base_dir, onerror=on_error):
        folders[:] = [name for name in folders if not name.startswith(".") and name.lower() not in RECYCLE_BINS]
        for name in folders:
            path = Path(folder, name)
            if path.is_symlink() and not _matches(path.relative_to(config.base_dir).as_posix(), config.exclude):
                warn(tr("Linked folders are not followed, so its clips are left out: {path}", path=_printable(path)))
        files += [Path(folder, name) for name in names if not name.startswith(".")]
    return files


def _input_problem(path: Path) -> str | None:
    """Why a file cannot be used, or None if it can."""
    if _printable(path) != str(path):
        return tr("The name has characters that are not UTF-8. Rename it: {path}", path=_printable(path))
    if path.is_symlink():
        return tr("Symlink inputs are not allowed: {path}", path=path)
    try:
        path.stat()
    except OSError as exc:
        return tr("The input cannot be read: {error}", error=exc)
    return None


def discover_projects(config: QueueConfig, warn: Callable[[str], None] = lambda text: None) -> list[Project]:
    """The clips of the input folder. warn gets what is left out."""
    candidates: dict[str, Path] = {}
    problems: dict[str, tuple[Path, str]] = {}
    for candidate in _input_files(config, warn):
        if candidate.suffix.lower() not in MODES[config.mode]:
            continue
        identifier = candidate.relative_to(config.base_dir).as_posix()
        if _matches(identifier, config.exclude):
            continue
        problem = _input_problem(candidate)
        if problem is not None:
            problems[_printable(identifier)] = candidate, problem
        elif candidate.is_file():
            candidates[identifier] = candidate

    # The saved project of a video is its selection made by hand, so it replaces the video
    saved = {Path(name).with_suffix("") for name, path in candidates.items()
             if path.suffix.lower() == PROJECT_EXTENSION}
    projects = []
    outputs: dict[Path, str] = {}
    for identifier, candidate in sorted(candidates.items()):
        relative_output = Path(identifier).with_suffix("")
        is_project = candidate.suffix.lower() == PROJECT_EXTENSION
        if not is_project and relative_output in saved:
            continue
        if relative_output.parts[0] in {
            PREVIEW_DIR_NAME, STAGING_DIR_NAME, SELECTIONS_DIR_NAME, REPLACED_DIR_NAME
        }:
            raise QueueError(tr("Name reserved for the queue, rename the input: {clip}", clip=identifier))
        if relative_output in outputs:
            raise QueueError(
                tr(
                    "Two inputs would produce the same output {path}: {first}, {second}",
                    path=config.output_base / relative_output, first=outputs[relative_output], second=identifier,
                )
            )
        outputs[relative_output] = identifier
        selection, settings = _clip_options(config, identifier, is_project)
        projects.append(Project(
            identifier, candidate.resolve(strict=True), config.output_base / relative_output,
            selection, settings, config.outputs, config.mode != "projects",
            *load_selection(selection_path(config, identifier)),
        ))
    for relative_output, identifier in outputs.items():
        for parent in relative_output.parents:
            if parent in outputs:
                raise QueueError(
                    tr(
                        "The output of {clip} would be inside the output of {parent}; rename the folder or the"
                        " video",
                        clip=identifier, parent=outputs[parent],
                    )
                )
    for identifier, (path, problem) in problems.items():
        relative_output = Path(identifier).with_suffix("")
        if path.suffix.lower() == PROJECT_EXTENSION or relative_output not in saved:
            projects.append(Project(identifier, path, config.output_base / relative_output, problem=problem))
    return sorted(projects, key=lambda project: project.identifier)


def hash_file(path: Path, stop_event: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedRun(tr("Interrupted while calculating the SHA-256 of {path}", path=path))
            digest.update(block)
    return digest.hexdigest()


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


class StateStore:
    def __init__(self, path: Path, output_base: Path | None = None):
        self.path = path
        self.data: dict[str, object] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "updated_at": _now(),
            "queue": {
                "run_id": 0,
                "started_at": None,
                "last_started_at": None,
                "finished_at": None,
                "terminal_state": "pending",
                "terminal_message": None,
            },
            "projects": {},
        }
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise QueueError(tr("The state {path} cannot be read: {error}", path=path, error=exc)) from exc
            loaded_map = _mapping(loaded, "state_file")
            loaded_version = loaded_map.get("schema_version")
            if loaded_version != STATE_SCHEMA_VERSION:
                if loaded_version in (1, 2):
                    raise QueueError(
                        tr(
                            "The v{version} state {path} is from the Samosa version; move that file somewhere else"
                            " and run again",
                            version=loaded_version, path=path,
                        )
                    )
                raise QueueError(
                    tr(
                        "State version {version!r} is not supported in {path}; {required} is required",
                        version=loaded_version, path=path, required=STATE_SCHEMA_VERSION,
                    )
                )
            if not isinstance(loaded_map.get("projects"), dict):
                raise QueueError(tr("Invalid projects in {path}", path=path))
            self.data = loaded_map
        last_alive = self.data.get("updated_at")  # It is saved all the time while it renders
        if output_base is not None:
            self._use_output(str(output_base))
        queue = self.data.get("queue")
        if not isinstance(queue, dict):
            queue = {
                "run_id": 0,
                "started_at": None,
                "last_started_at": None,
                "finished_at": None,
                "terminal_state": "pending",
                "terminal_message": None,
            }
            self.data["queue"] = queue
        changed = False
        recovery_time = _now()
        for record in self.projects.values():
            if isinstance(record, dict) and record.get("status") == "running":
                elapsed = _elapsed_seconds(record.get("started_at"), last_alive)
                record["processing_seconds"] = self._processing_total(record, last_alive)
                if record.get("last_run_id") == queue.get("run_id"):
                    previous = record.get("processing_seconds_this_run", 0.0)
                    record["processing_seconds_this_run"] = round(
                        (previous if isinstance(previous, (int, float)) else 0.0) + elapsed,
                        6,
                    )
                record["status"] = "interrupted"
                record["error"] = tr("The previous run was interrupted before it finished")
                record["finished_at"] = recovery_time
                changed = True
        if queue.get("terminal_state") == "running":
            queue["terminal_state"] = "interrupted"
            queue["terminal_message"] = tr("The previous run was interrupted before it finished")
            queue["finished_at"] = recovery_time
            queue["wall_clock_seconds"] = self._wall_clock(queue, last_alive)
            changed = True
        if changed:
            self.save()

    def _use_output(self, output: str) -> None:
        """
        Two configurations can share this file, and their clips can have the same names, so the clips
        of the other output folders are kept apart.
        """
        known = self.data.get("output_dir")
        if isinstance(known, str) and known != output:
            others = self.data.setdefault("other_outputs", {})
            if not isinstance(others, dict):
                raise QueueError(tr("Invalid projects in {path}", path=self.path))
            others[known] = self.projects
            # For a new one start from the same clips, because the folder may only have been moved
            self.data["projects"] = others.pop(output, None) or copy.deepcopy(self.projects)
        self.data["output_dir"] = output

    @staticmethod
    def _wall_clock(queue: dict[str, object], finished_at: object) -> float:
        """Seconds of the run, without the time between an interruption and the next start."""
        before = queue.get("wall_clock_before", 0.0)
        before = before if isinstance(before, (int, float)) else 0.0
        return round(before + _elapsed_seconds(queue.get("last_started_at"), finished_at), 6)

    @property
    def projects(self) -> dict[str, object]:
        projects = self.data["projects"]
        if not isinstance(projects, dict):
            raise QueueError(tr("Invalid internal projects state"))
        return projects

    def save(self) -> None:
        self.data["updated_at"] = _now()
        encoded = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        _atomic_write(self.path, encoded + b"\n")

    @staticmethod
    def _processing_total(record: dict[str, object], finished_at: object) -> float:
        previous = record.get("processing_seconds", 0.0)
        total = previous if isinstance(previous, (int, float)) and not isinstance(previous, bool) else 0.0
        if record.get("status") == "running":
            total += _elapsed_seconds(record.get("started_at"), finished_at)
        return round(max(0.0, total), 6)

    def begin_queue(self) -> None:
        queue = self.data["queue"]
        if not isinstance(queue, dict):
            raise QueueError(tr("Invalid internal queue state"))
        now = _now()
        if queue.get("terminal_state") == "complete" or not isinstance(queue.get("started_at"), str):
            queue["started_at"] = now
            previous_run_id = queue.get("run_id", 0)
            queue["run_id"] = previous_run_id + 1 if isinstance(previous_run_id, int) else 1
            queue["wall_clock_before"] = 0.0
        else:
            queue["wall_clock_before"] = queue.get("wall_clock_seconds", 0.0)
        queue["last_started_at"] = now
        queue["finished_at"] = None
        queue["terminal_state"] = "running"
        queue["terminal_message"] = None
        queue["waiting"] = None
        queue.setdefault("historical_frames_processed", 0)
        self.save()

    def set_waiting(self, waiting: dict[str, object] | None) -> None:
        """Why no clip is being rendered, for --status."""
        self.data["queue"]["waiting"] = waiting
        self.save()

    def finish_queue(self, terminal_state: str, message: str | None) -> dict[str, object]:
        queue = self.data["queue"]
        if not isinstance(queue, dict):
            raise QueueError(tr("Invalid internal queue state"))
        finished_at = _now()
        queue["finished_at"] = finished_at
        queue["terminal_state"] = terminal_state
        queue["waiting"] = None
        queue["terminal_message"] = message
        queue["wall_clock_seconds"] = self._wall_clock(queue, finished_at)
        queue["accumulated_processing_seconds"] = round(
            sum(
                record.get("processing_seconds", 0.0)
                for record in self.projects.values()
                if isinstance(record, dict)
                and isinstance(record.get("processing_seconds", 0.0), (int, float))
                and not isinstance(record.get("processing_seconds"), bool)
            ),
            6,
        )
        self.save()
        return queue

    def prepare(self, project: Project, project_hash: str) -> dict[str, object]:
        existing = self.projects.get(project.identifier)
        if not isinstance(existing, dict):
            existing = {}
        if (
            existing.get("project_hash") != project_hash
            or existing.get("config_hash") != project.fingerprint()
        ):
            # A finished output is still there while nothing else is rendered, so remember its record
            finished = existing if existing.get("status") == "completed" else existing.get("previous")
            if (
                isinstance(finished, dict)
                and finished.get("project_hash") == project_hash
                and finished.get("config_hash") == project.fingerprint()
            ):
                self.projects[project.identifier] = finished
                self.save()
                return finished
            existing = {
                "previous": finished,
                "status": "pending",
                "attempts": 0,
                "project_path": _printable(project.path),
                "project_hash": project_hash,
                "config_hash": project.fingerprint(),
                "output_dir": str(project.output_dir),
                "expected_frames": None,
                "expected_width": None,
                "expected_height": None,
                "expected_outputs": None,
                "error": None,
                "warnings": [],
                "objects": None,
                "processing_seconds": 0.0,
                "frame_count": 0,
                "total_bytes": 0,
                "frames_processed_this_run": 0,
                "frames_reused_this_run": 0,
                "processing_seconds_this_run": 0.0,
            }
        self.projects[project.identifier] = existing
        self.save()
        return existing

    def update(self, project: Project, **values: object) -> dict[str, object]:
        record = self.projects.get(project.identifier)
        if not isinstance(record, dict):
            raise QueueError(tr("Project missing from the state: {clip}", clip=project.identifier))
        if values.get("finished_at") is not None and record.get("status") == "running":
            finished_at = values["finished_at"]
            queue = self.data["queue"]
            if not isinstance(queue, dict):
                raise QueueError(tr("Invalid internal queue state"))
            previous = record.get("processing_seconds_this_run", 0.0)
            previous = previous if record.get("last_run_id") == queue.get("run_id") else 0.0
            record["processing_seconds_this_run"] = round(
                previous + _elapsed_seconds(record.get("started_at"), finished_at), 6
            )
            record["processing_seconds"] = self._processing_total(record, finished_at)
        if values.get("status") == "completed" and isinstance(values.get("frame_count"), int):
            queue = self.data["queue"]
            if not isinstance(queue, dict):
                raise QueueError(tr("Invalid internal queue state"))
            run_id = queue.get("run_id")
            if record.get("historical_counted_run_id") != run_id:
                historical = queue.get("historical_frames_processed", 0)
                queue["historical_frames_processed"] = (
                    historical + values["frame_count"]
                    if isinstance(historical, int) and not isinstance(historical, bool)
                    else values["frame_count"]
                )
                record["historical_counted_run_id"] = run_id
        record.update(values)
        self.save()
        return record

    def mark_running(self, project: Project) -> int:
        record = self.projects[project.identifier]
        if not isinstance(record, dict):
            raise QueueError(tr("Invalid record: {clip}", clip=project.identifier))
        attempts_value = record.get("attempts", 0)
        if isinstance(attempts_value, bool) or not isinstance(attempts_value, int) or attempts_value < 0:
            raise QueueError(tr("Invalid number of attempts: {clip}", clip=project.identifier))
        attempts = attempts_value + 1
        run_id = self.data["queue"].get("run_id")
        run_values = {
            "frames_processed_this_run": 0,
            "frames_reused_this_run": 0,
            "processing_seconds_this_run": 0.0,
        }
        if record.get("last_run_id") == run_id:
            run_values = {}
        self.update(
            project,
            status="running",
            attempts=attempts,
            started_at=_now(),
            finished_at=None,
            error=None,
            last_run_id=run_id,
            previous=None,
            stage=None,
            percent=None,
            search=project.search,
            **run_values,
        )
        return attempts


class ProcessLock:
    def __init__(self, state_file: Path, private: bool = True):
        self.path = state_file.with_name(state_file.name + ".lock")
        self.private = private  # Only this user can open it
        self.fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = (
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            fd = os.open(self.path, flags, 0o600 if self.private else 0o666)
        except OSError as exc:
            raise QueueError(tr("The queue lock {path} cannot be opened: {error}", path=self.path, error=exc)) from exc
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise QueueError(tr("The lock must be a regular file without hardlinks: {path}", path=self.path))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            try:
                holder = os.pread(fd, 512, 0).decode("utf-8", errors="replace").strip()
            except OSError:  # Some network folders do not let read what is locked
                holder = ""
            os.close(fd)
            raise LockHeld(
                tr("Another instance holds the lock {path}", path=self.path)
                + (f" ({holder})" if holder else "")
            ) from exc
        except Exception:
            os.close(fd)
            raise
        try:
            lock_owner = json.dumps({"pid": os.getpid(), "started_at": _now()}).encode("utf-8")
            if self.private:
                os.fchmod(fd, 0o600)
            os.ftruncate(fd, 0)
            os.pwrite(fd, lock_owner + b"\n", 0)
            os.fsync(fd)
        except OSError as exc:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise QueueError(tr("The queue lock {path} cannot be written: {error}", path=self.path, error=exc)) from exc
        self.fd = fd

    def release(self) -> None:
        if self.fd is None:
            return
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        self.fd = None


class QueueLock:
    """Protects the state file, and also the output folder, which other configurations can use."""

    def __init__(self, config: QueueConfig, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.state = ProcessLock(config.state_file)
        self.output = ProcessLock(config.output_base / ".queue", private=False)

    def acquire(self) -> None:
        self.state.acquire()
        try:
            self.output.acquire()
        except LockHeld as exc:
            self.state.release()
            raise LockHeld(tr(
                "Another queue is using the output folder {path}: {error}",
                path=self.config.output_base, error=exc,
            )) from exc
        except (OSError, QueueError) as exc:  # Some network folders do not have locks
            self.logger.warning(
                tr("The output folder cannot be locked, so do not use it with two queues at once: %s"), exc
            )

    def release(self) -> None:
        self.output.release()
        self.state.release()


def _rotate_log(path: Path) -> None:
    """Start another log if it is too big, and keep the last ones."""
    if not path.exists() or path.stat().st_size < LOG_BYTES:
        return
    for number in range(OLD_LOGS, 0, -1):
        older = path if number == 1 else path.with_name(f"{path.name}.{number - 1}")
        if older.exists():
            os.replace(older, path.with_name(f"{path.name}.{number}"))


def _uses_nvidia() -> bool:
    """True if this computer has an NVIDIA card with its driver installed, so it is meant to be used."""
    if os.environ.get("CUDA_VISIBLE_DEVICES", "0").strip() in ("", "-1"):
        return False
    if shutil.which("nvidia-smi") is None and not Path("/proc/driver/nvidia").exists():
        return False
    for device in Path("/sys/bus/pci/devices").glob("*"):
        try:
            if (device / "vendor").read_text().strip() == "0x10de" and (device / "class").read_text()[:4] == "0x03":
                return True
        except OSError:
            continue
    return False


class SammieRunner:
    """Runs a sammie/headless.py job in its own process."""

    def __init__(self, config: QueueConfig, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.log_path = config.log_file.with_name(
            f"{config.log_file.stem}.sammie{config.log_file.suffix or '.log'}"
        )

    def _command(self, *options: str, module: str = SAMMIE_MODULE) -> list[str]:
        return [str(self.config.python), "-m", module, "-", *options]

    def check(self, job: dict[str, object]) -> str | None:
        """Check a job without running it. Returns the reason if it is not valid."""
        try:
            done = subprocess.run(
                self._command("--check"), cwd=self.config.sammie_root, text=True,
                input=json.dumps(job) + "\n", capture_output=True, timeout=CHECK_TIMEOUT,
                start_new_session=True,
            )
            result = json.loads(done.stdout.splitlines()[-1])
            if not isinstance(result, dict):
                raise ValueError(result)
        except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
            raise QueueError(tr(
                "Sammie cannot be run in {path}: {error}",
                path=self.config.sammie_root, error=exc,
            )) from exc
        return None if result.get("status") == "complete" else str(result.get("reason"))

    def run(
        self,
        job: dict[str, object],
        stop_event: threading.Event,
        on_step: Callable[[object, object], None] | None = None,
    ) -> dict[str, object]:
        """
        Run the job and return its result, whatever its status. on_step gets the stage and percent.
        If other programs have the memory of the GPU, wait for it and run the job again.
        """
        deadline = None
        _rotate_log(self.log_path)
        while True:
            log_start = self.log_path.stat().st_size if self.log_path.exists() else 0
            result = self._run(
                self._command("--cancel-on-eof"), job, stop_event, str(job["input"]),
                self.config.stall_timeout, self._log_progress(on_step),
            )
            if result.get("status") != "error" or not self.config.gpu_wait:
                return result
            needed = self._missing_memory(str(result.get("reason")), log_start)
            if needed is None:
                return result
            if deadline is None:
                deadline = time.monotonic() + self.config.gpu_wait
            self.logger.warning(
                tr("The GPU is in use by other programs. Waiting for %.1f GiB of free memory for %s"),
                needed / 2**30, job["input"],
            )
            if on_step is not None:
                on_step("waiting_for_gpu", None)
            self._wait_for_memory(needed, deadline, stop_event, str(job["input"]))
            # What the failed run could have left
            shutil.rmtree(str(job["session_dir"]), ignore_errors=True)
            if "output_dir" in job:
                shutil.rmtree(str(job["output_dir"]))
                Path(str(job["output_dir"])).mkdir()

    def _missing_memory(self, reason: str, log_start: int) -> int | None:
        """
        Free bytes to wait for, if the job failed because other programs were using the GPU.
        None if it failed for another reason, or if it does not fit in the GPU by itself.
        """
        with self.log_path.open("rb") as log:  # Some errors of Sammie are only there
            log.seek(log_start)
            text = log.read().decode("utf-8", "replace") + "\n" + reason
        errors = [line for line in text.splitlines() if "out of memory" in line.lower()]
        if not errors:
            return None

        def size(pattern: str) -> int | None:
            found = re.search(pattern.replace("SIZE", r"([\d.]+) (bytes|[KMGT]iB)"), errors[-1])
            if found is None:
                return None
            return int(float(found[1]) * 1024 ** ("bytes", "KiB", "MiB", "GiB", "TiB").index(found[2]))

        wanted = size("Tried to allocate SIZE")
        total = size("total capacity of SIZE")
        free = size("of which SIZE is free")
        used = size("this process has SIZE memory in use")
        if None in (wanted, total, free, used):
            return 0  # Not even the first step was possible, so it is not known
        if total - free - used < OTHER_PROGRAMS_BYTES:
            return None
        return used + free + max(wanted, MEMORY_MARGIN_BYTES)

    def _free_memory(self) -> int | None:
        """Free bytes in the GPU that Sammie uses, or None if it is not known."""
        try:
            done = subprocess.run(
                [str(self.config.python), "-c", "import torch; print(torch.cuda.mem_get_info()[0])"],
                cwd=self.config.sammie_root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=CHECK_TIMEOUT, start_new_session=True,
            )
            return int(done.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None  # Also when there is no memory to look

    def gpu_problem(self) -> str | None:
        """Why the GPU does not work, or None. Without it, Sammie would go on with the processor for hours."""
        if not _uses_nvidia():
            return None
        try:
            done = subprocess.run(
                [str(self.config.python), "-c", GPU_SCRIPT], cwd=self.config.sammie_root, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=CHECK_TIMEOUT, start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            return tr("The GPU does not answer")
        except OSError as exc:
            return tr("Sammie could not be started: {error}", error=exc)
        if done.returncode != 0:
            return None  # It is not about the GPU. If Sammie does not run, it is known when a clip fails
        problem = done.stdout.rstrip("\n").rsplit("\n", 1)[-1] if done.stdout.strip() else ""
        return tr("The GPU does not work: {error}", error=problem) if problem else None

    def sammie_problem(self, job: dict[str, object]) -> str | None:
        """Why Sammie cannot be run at all, or None. That the job is not valid is not a problem of the computer."""
        try:
            self.check({**job, "detect_only": True})
        except QueueError as exc:
            return str(exc)
        return None

    def _wait_for_memory(self, needed: int, deadline: float, stop_event: threading.Event, name: str) -> None:
        """Wait until the memory is free, and stays free: some programs only release it for a moment."""
        in_a_row = 0
        while in_a_row < GPU_CHECKS:
            pause = time.monotonic() + GPU_CHECK_SECONDS
            while time.monotonic() < pause:
                if stop_event.is_set():
                    raise InterruptedRun(tr("Interrupted while processing {path}", path=name))
                time.sleep(min(0.2, GPU_CHECK_SECONDS))
            if time.monotonic() > deadline:
                raise GpuBusy(tr(
                    "The GPU did not have enough free memory in {seconds:g}s, because of other programs",
                    seconds=self.config.gpu_wait,
                ))
            free = self._free_memory()
            in_a_row = in_a_row + 1 if free is not None and free >= needed else 0

    def select(
        self,
        job: dict[str, object],
        stop_event: threading.Event,
        on_message: Callable[[dict[str, object]], None],
    ) -> dict[str, object]:
        """Open the window to select clips by hand, for as long as the person needs."""
        _rotate_log(self.log_path)
        return self._run(
            self._command(module=SELECT_MODULE), job, stop_event, tr("the manual selection"),
            math.inf, on_message,
        )

    def _log_progress(
        self, on_step: Callable[[object, object], None] | None = None
    ) -> Callable[[dict[str, object]], None]:
        last_logged: tuple[object, int] | None = None

        def log(message: dict[str, object]) -> None:
            nonlocal last_logged
            stage, percent = message.get("stage"), message.get("percent")
            step = (stage, percent // 10 if isinstance(percent, int) else 0)
            if step != last_logged:
                last_logged = step
                self.logger.info("%s %s%%", stage, percent)
                if on_step is not None:
                    on_step(stage, percent)

        return log

    def _run(
        self,
        command: list[str],
        job: dict[str, object],
        stop_event: threading.Event,
        name: str,
        stall_timeout: float,
        on_message: Callable[[dict[str, object]], None],
    ) -> dict[str, object]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("ab", buffering=0) as log:
            log.write(f"\n===== {_now()} {name}\n".encode("utf-8"))
            try:
                process = subprocess.Popen(
                    command, cwd=self.config.sammie_root,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                    start_new_session=True,
                )
            except OSError as exc:
                raise QueueError(tr("Sammie could not be started: {error}", error=exc)) from exc
            try:
                return self._follow(process, job, stop_event, name, stall_timeout, on_message)
            finally:
                self._stop(process)
                for stream in (process.stdin, process.stdout):
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _follow(
        self,
        process: subprocess.Popen[bytes],
        job: dict[str, object],
        stop_event: threading.Event,
        name: str,
        stall_timeout: float,
        on_message: Callable[[dict[str, object]], None],
    ) -> dict[str, object]:
        lines: queues.Queue[bytes | None] = queues.Queue()

        def read() -> None:
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read, name="sammie-output", daemon=True).start()
        try:
            # The input stays open: if the queue dies, it closes and Sammie cancels the job
            process.stdin.write((json.dumps(job) + "\n").encode("utf-8"))
            process.stdin.flush()
        except OSError as exc:
            raise QueueError(tr("Sammie ended before receiving the job: {error}", error=exc)) from exc

        last_message = time.monotonic()
        while True:
            if stop_event.is_set():
                raise InterruptedRun(tr("Interrupted while processing {path}", path=name))
            try:
                line = lines.get(timeout=0.2)
            except queues.Empty:
                if time.monotonic() - last_message > stall_timeout:
                    raise QueueError(
                        tr(
                            "Sammie has made no progress for {seconds:g}s; stopping it",
                            seconds=stall_timeout,
                        )
                    )
                continue
            if line is None:
                raise QueueError(
                    tr(
                        "Sammie ended without a result, with code {code}; see {path}",
                        code=process.wait(), path=self.log_path,
                    )
                )
            last_message = time.monotonic()
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError(message)
            except ValueError as exc:
                raise QueueError(tr("Invalid message from Sammie: {line!r}", line=line[:200])) from exc
            if message.get("event") == "result":
                return message
            on_message(message)

    def _stop(self, process: subprocess.Popen[bytes]) -> None:
        """Wait for it to end; if it does not, cancel it and finally kill the group."""
        for wait, name in ((0.5, signal.SIGTERM), (CANCEL_TIMEOUT, signal.SIGKILL)):
            try:
                process.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                self.logger.info(tr("Stopping Sammie pid=%s with %s"), process.pid, name.name)
                try:
                    os.killpg(process.pid, name)
                except ProcessLookupError:
                    break
        try:
            process.wait(timeout=KILL_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.critical(tr("Sammie is still alive after SIGKILL pid=%s"), process.pid)


def validate_sequence(
    folder: Path,
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
    extension: str = "png",
) -> SequenceReport:
    """Read every frame of a sequence and check that it is complete and a matte."""
    kind = extension.upper()
    dtype = {"png": np.uint8, "exr": np.float32}[extension]
    if expected_frames < 1:
        raise QueueError(tr("expected_frames must be more than zero"))
    if expected_width < 1 or expected_height < 1:
        raise QueueError(tr("The expected dimensions must be more than zero"))
    if folder.is_symlink() or not folder.is_dir():
        raise QueueError(tr("The {kind} output is not a regular folder: {path}", kind=kind, path=folder))
    pattern = re.compile(rf"^.+\.(\d{{4,}})\.{extension}$", re.IGNORECASE)
    numbered: dict[int, Path] = {}
    total_bytes = 0
    dimensions: tuple[int, int] | None = None
    files = []
    for path in sorted(folder.iterdir()):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(tr("Interrupted while validating {path}", path=folder))
        if path.is_symlink() or not path.is_file():
            raise QueueError(tr("Irregular item in the output: {path}", path=path))
        if _is_system_file(path):
            continue
        if path.suffix.lower() != f".{extension}":
            raise QueueError(tr("Unexpected file in the {kind} output: {path}", kind=kind, path=path))
        files.append(path)
    for path in files:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(tr("Interrupted while validating {path}", path=folder))
        match = pattern.match(path.name)
        if match is None:
            raise QueueError(tr("{kind} name without a frame number: {name}", kind=kind, name=path.name))
        frame = int(match.group(1))
        if frame in numbered:
            raise QueueError(tr("Duplicate {kind} frame: {frame}", kind=kind, frame=frame))
        size = path.stat().st_size
        if size <= 0:
            raise QueueError(tr("Empty {kind}: {path}", kind=kind, path=path))
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None:
            raise QueueError(tr("Unreadable {kind}: {path}", kind=kind, path=path))
        if image.dtype != dtype:
            raise QueueError(tr("{kind} must be {dtype}: {path}", kind=kind, dtype=np.dtype(dtype), path=path))
        if image.ndim != 3 or image.shape[2] != 3:
            raise QueueError(tr(
                "{kind} must have exactly three RGB channels and no alpha: {path}",
                kind=kind, path=path,
            ))
        height, width = image.shape[:2]
        if width <= 0 or height <= 0:
            raise QueueError(tr("{kind} without a usable image: {path}", kind=kind, path=path))
        if not (
            np.array_equal(image[:, :, 0], image[:, :, 1])
            and np.array_equal(image[:, :, 1], image[:, :, 2])
        ):
            raise QueueError(tr("{kind} is not a grayscale RGB matte: {path}", kind=kind, path=path))
        if extension == "exr" and not (image.min() >= 0 and image.max() <= 1):
            raise QueueError(tr("EXR with values outside 0 to 1: {path}", path=path))
        if dimensions is None:
            dimensions = (width, height)
        elif dimensions != (width, height):
            raise QueueError(tr("Inconsistent {kind} dimensions: {path}", kind=kind, path=path))
        numbered[frame] = path
        total_bytes += size
    if not numbered or dimensions is None or total_bytes <= 0:
        raise QueueError(tr("The {kind} sequence has no data", kind=kind))
    expected_numbers = list(range(expected_frames))
    actual_numbers = sorted(numbered)
    if actual_numbers != expected_numbers:
        raise QueueError(
            tr(
                "Incomplete {kind} sequence: expected 0..{last}, found {found}",
                kind=kind, last=expected_frames - 1, found=actual_numbers,
            )
        )
    if dimensions != (expected_width, expected_height):
        raise QueueError(
            tr(
                "{kind} dimensions {width}x{height} are not the expected "
                "{expected_width}x{expected_height}",
                kind=kind, width=dimensions[0], height=dimensions[1], expected_width=expected_width, expected_height=expected_height,
            )
        )
    return SequenceReport(expected_frames, total_bytes, dimensions[0], dimensions[1])


def validate_outputs(
    folder: Path,
    outputs: list[str],
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
) -> SequenceReport:
    """Validate a clip's folders, one per output, and that there is nothing else."""
    if folder.is_symlink() or not folder.is_dir():
        raise QueueError(tr("The output is not a regular folder: {path}", path=folder))
    found = {
        path.name for path in folder.iterdir() if not (_is_system_file(path) and path.is_file())
    } - {REPORT_NAME, OLD_REPORT_NAME}
    if not outputs or found != set(outputs):
        raise QueueError(
            tr(
                "Unexpected output folders in {path}: expected {expected}, found {found}",
                path=folder, expected=sorted(outputs), found=sorted(found),
            )
        )
    total_bytes = sum(
        validate_sequence(
            folder / name, expected_frames, expected_width, expected_height, stop_event,
            "exr" if name == "exr" else "png",
        ).total_bytes
        for name in outputs
    )
    return SequenceReport(expected_frames, total_bytes, expected_width, expected_height)


def output_signature(folder: Path) -> str:
    """Changes if any file of an output is added, deleted or written, without reading them."""
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if _is_system_file(path):
            continue
        metadata = path.lstat()
        regular = stat.S_ISREG(metadata.st_mode)
        digest.update(repr((
            str(path.relative_to(folder)), stat.S_IFMT(metadata.st_mode),
            (metadata.st_size, metadata.st_mtime_ns) if regular else None,
        )).encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def validate_completed_output(
    folder: Path,
    outputs: list[str],
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
) -> SequenceReport:
    report = validate_outputs(
        folder, outputs, expected_frames, expected_width, expected_height, stop_event
    )
    report_path = folder / REPORT_NAME
    if not report_path.exists():
        report_path = folder / OLD_REPORT_NAME
    if report_path.is_symlink() or not report_path.is_file() or report_path.stat().st_size <= 0:
        raise QueueError(tr("A regular, non-empty report.txt is missing in {path}", path=folder))
    return report


def expected_output_folders(project: Project, objects: object) -> list[str]:
    """Folders that Sammie must create for the objects of a clip."""
    ids = [item["id"] for item in objects] if isinstance(objects, list) else []
    folders = []
    for output in project.outputs:
        folders += [f"object_{i}" for i in ids] if output == "separate" else [output]
    return folders


def check_result(
    project: Project, result: dict[str, object], folder: Path, stop_event: threading.Event
) -> tuple[list[str], SequenceReport]:
    """Check what Sammie says that it rendered against the files. Returns the output folders."""
    if result.get("status") != "complete":
        raise QueueError(f"Sammie: {result.get('reason') or result.get('status')}")
    total_frames, width, height = (result.get(key) for key in ("total_frames", "width", "height"))
    if not all(
        isinstance(value, int) and not isinstance(value, bool) and value > 0
        for value in (total_frames, width, height)
    ):
        raise QueueError(tr("Sammie did not return positive total_frames, width and height"))
    if result.get("frames_written") != total_frames:
        raise QueueError(
            tr(
                "Sammie reported {written} frames, {expected} were expected",
                written=result.get("frames_written"), expected=total_frames,
            )
        )
    outputs = expected_output_folders(project, result.get("objects"))
    if stop_event.is_set():
        raise InterruptedRun(tr("Interrupted during {activity}", activity=tr("the export")))
    return outputs, validate_outputs(folder, outputs, total_frames, width, height, stop_event)


def _fsync_tree(root: Path, stop_event: threading.Event | None = None) -> None:
    for path in root.rglob("*"):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(tr("Interrupted while syncing {path}", path=root))
        if path.is_symlink():
            continue
        if path.is_dir():
            _fsync_directory(path)
        elif path.is_file():
            with path.open("rb") as handle:
                os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    directory_fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):  # Some network folders do not have it
            raise
    finally:
        os.close(directory_fd)


def promote_output(
    source: Path,
    destination: Path,
    outputs: list[str],
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
) -> None:
    if destination.exists():
        raise QueueError(tr(
            "The final output already exists and will not be overwritten: {path}",
            path=destination,
        ))
    destination.parent.mkdir(parents=True, exist_ok=True)
    _fsync_tree(source, stop_event)
    _fsync_directory(source)
    if stop_event is not None and stop_event.is_set():
        raise InterruptedRun(tr("Interrupted before promoting {path}", path=source))
    try:
        os.replace(source, destination)
        _fsync_directory(destination.parent)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise QueueError(tr(
                "{source} could not be promoted to {destination}: {error}",
                source=source, destination=destination, error=exc,
            )) from exc
    partial = destination.parent / f".{destination.name}.partial-{uuid.uuid4().hex}"
    try:
        partial.mkdir()
        for source_file in sorted(source.rglob("*")):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedRun(tr("Interrupted while copying {path}", path=source))
            destination_file = partial / source_file.relative_to(source)
            if source_file.is_dir() and not source_file.is_symlink():
                destination_file.mkdir()
                continue
            if source_file.is_symlink() or not source_file.is_file():
                raise QueueError(tr("Irregular item during promotion: {path}", path=source_file))
            with source_file.open("rb") as input_handle, destination_file.open("xb") as output_handle:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedRun(tr("Interrupted while copying {path}", path=source_file))
                    block = input_handle.read(1024 * 1024)
                    if not block:
                        break
                    output_handle.write(block)
                output_handle.flush()
                os.fsync(output_handle.fileno())
            shutil.copystat(source_file, destination_file, follow_symlinks=False)
        _fsync_tree(partial, stop_event)
        validate_outputs(
            partial, outputs, expected_frames, expected_width, expected_height, stop_event
        )
        _fsync_directory(partial)
        os.replace(partial, destination)
        _fsync_directory(destination.parent)
        shutil.rmtree(source)
        _fsync_directory(source.parent)
    except (OSError, QueueError, InterruptedRun) as exc:
        if partial.exists():
            shutil.rmtree(partial)
        if isinstance(exc, InterruptedRun):
            raise
        raise QueueError(tr(
            "Promotion to another filesystem failed, {destination}: {error}",
            destination=destination, error=exc,
        )) from exc


def _objects_text(objects: object) -> str:
    if not isinstance(objects, list):
        return "n/a"
    names = []
    for item in objects:
        if "label" in item:
            names.append(f"{item['label']} ({item['score']:.0%})")
        else:
            names.append(tr("object {id}", id=item["id"]))
    return ", ".join(names) or tr("none")


def _text_searched(project: Project, result: dict[str, object]) -> str:
    text = result.get("text") or project.selection.get("text")
    return " / ".join(text) if isinstance(text, list) else str(text)


def write_report(
    folder: Path,
    project: Project,
    project_hash: str,
    result: dict[str, object],
    report: SequenceReport,
) -> None:
    settings = result.get("settings")
    settings_text = ", ".join(f"{key}={value}" for key, value in sorted(settings.items())) if isinstance(settings, dict) else "n/a"
    lines = [
        tr("Sammie queue report"),
        tr("Input: {path}", path=project.path),
        tr("Input SHA-256: {hash}", hash=project_hash),
        tr("Selected by hand") if project.points is not None
        else tr("Selected by saved points") if result.get("source") == "points"
        else tr("Selected by text: {text}", text=_text_searched(project, result)),
        tr("Objects in frame {frame}: {objects}",
           frame=result.get("selected_frame", "n/a"), objects=_objects_text(result.get("objects"))),
        tr("Settings: {settings}", settings=settings_text),
        tr("Warnings: {warnings}", warnings="; ".join(result.get("warnings") or []) or tr("none")),
        tr("Output type: {type}", type=OUTPUT_TYPE),
        tr("Outputs: {outputs}", outputs=", ".join(result.get("outputs") or [])),
        tr("Frames: {count}", count=report.frame_count),
        tr("Dimensions: {width}x{height}", width=report.width, height=report.height),
        tr("Total size in bytes: {bytes}", bytes=report.total_bytes),
        tr("Finished UTC: {time}", time=_now()),
    ]
    _atomic_write(folder / REPORT_NAME, ("\n".join(lines) + "\n").encode("utf-8"))


def write_preview_page(folder: Path, entries: list[dict[str, object]]) -> Path:
    """Page with the selection of every clip; first the ones to look at."""
    order = {"error": 0, "review": 1, "complete": 2}
    labels = {"error": tr("Error"), "review": tr("Review"), "complete": tr("OK")}
    cards = []
    for entry in sorted(entries, key=lambda e: (order[str(e["status"])], not e.get("warnings"), str(e["identifier"]))):
        status = str(entry["status"])
        notes = [str(text) for text in [entry.get("reason"), *(entry.get("warnings") or [])] if text]
        image = entry.get("image")
        label = tr("With warnings") if status == "complete" and entry.get("warnings") else labels[status]
        source = (
            tr("Selected by hand") if entry.get("by_hand")
            else tr("Saved points") if entry.get("source") == "points"
            else tr("Text: {text}", text=entry["text"]) if entry.get("text") else tr("No points")
        )
        cards.append(
            f'<article class="{status}">'
            + (f'<img src="{quote(str(image))}" alt="" loading="lazy">' if image
               else f'<div class="empty">{tr("No image")}</div>')
            + f'<h2>{html.escape(str(entry["identifier"]))}</h2>'
            f'<p><b>{label}</b> · frame {html.escape(str(entry.get("selected_frame", "n/a")))} · '
            f'{html.escape(source)}</p><p>{html.escape(_objects_text(entry.get("objects")))}</p>'
            + "".join(f'<p class="note">{html.escape(note)}</p>' for note in notes)
            + "</article>"
        )
    pending = sum(entry["status"] != "complete" for entry in entries)
    warned = sum(entry["status"] == "complete" and bool(entry.get("warnings")) for entry in entries)
    title = tr("Queue preview")
    totals = tr(
        "{clips} clips, {pending} to review or with errors, {warned} with warnings. Created {time}.",
        clips=len(entries), pending=pending, warned=warned, time=_now(),
    )
    page = f"""<!DOCTYPE html>
<html lang="{tr("en")}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title><style>
body{{margin:0;padding:24px;background:#16181c;color:#e8e8e8;font:15px/1.45 system-ui,sans-serif}}
main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:18px}}
article{{background:#22252b;border-radius:8px;overflow:hidden;border-top:4px solid #3fa66b}}
article.review{{border-color:#e0a030}}article.error{{border-color:#d9534f}}
img,.empty{{width:100%;aspect-ratio:16/9;object-fit:contain;background:#000;display:block}}
.empty{{display:grid;place-items:center;color:#999}}
h1{{font-size:22px;margin:0 0 4px}}h2{{font-size:15px;margin:12px 14px 4px;overflow-wrap:anywhere}}
article p{{margin:4px 14px}}article p:last-child{{margin-bottom:14px}}.note{{color:#f0c060}}
</style></head><body><h1>{title}</h1>
<p>{html.escape(totals)}</p>
<main>{"".join(cards)}</main></body></html>
"""
    path = folder / "index.html"
    _atomic_write(path, page.encode("utf-8"))
    return path


def write_queue_reports(
    config: QueueConfig,
    state: StateStore,
    discovered_ids: set[str],
    terminal_state: str,
    terminal_message: str | None,
) -> dict[str, object]:
    queue = state.finish_queue(terminal_state, terminal_message)
    records = [
        (identifier, record)
        for identifier, record in state.projects.items()
        if identifier in discovered_ids and isinstance(record, dict)
    ]
    completed = sum(record.get("status") == "completed" for _, record in records)
    failed = sum(record.get("status") == "failed" for _, record in records)
    interrupted = sum(record.get("status") == "interrupted" for _, record in records)
    review = sum(record.get("status") == "review" for _, record in records)
    recovered = sum(record.get("recovered") is True for _, record in records)
    frames_expected = sum(
        record.get("expected_frames", 0)
        for _, record in records
        if isinstance(record.get("expected_frames", 0), int)
        and not isinstance(record.get("expected_frames"), bool)
    )
    run_id = state.data["queue"].get("run_id")
    skipped = sum(
        record.get("status") == "completed" and record.get("last_run_id") == run_id
        and bool(record.get("frames_reused_this_run"))
        for _, record in records
    )
    frames_processed_this_run = sum(
        record.get("frames_processed_this_run", 0)
        for _, record in records
        if record.get("last_run_id") == run_id
        and isinstance(record.get("frames_processed_this_run", 0), int)
        and not isinstance(record.get("frames_processed_this_run"), bool)
    )
    frames_reused_this_run = sum(
        record.get("frames_reused_this_run", 0)
        for _, record in records
        if record.get("last_run_id") == run_id
        and isinstance(record.get("frames_reused_this_run", 0), int)
        and not isinstance(record.get("frames_reused_this_run"), bool)
    )
    frames_available_current = sum(
        record.get("frame_count", 0)
        for _, record in records
        if isinstance(record.get("frame_count", 0), int)
        and not isinstance(record.get("frame_count"), bool)
    )
    total_bytes = sum(
        record.get("total_bytes", 0)
        for _, record in records
        if isinstance(record.get("total_bytes", 0), int)
        and not isinstance(record.get("total_bytes"), bool)
    )
    processing_seconds = queue["accumulated_processing_seconds"]
    processing_seconds_this_run = sum(
        record.get("processing_seconds_this_run", 0.0)
        for _, record in records
        if record.get("last_run_id") == run_id
        and isinstance(record.get("processing_seconds_this_run", 0.0), (int, float))
        and not isinstance(record.get("processing_seconds_this_run"), bool)
    )
    fps = (
        round(frames_processed_this_run / processing_seconds_this_run, 6)
        if processing_seconds_this_run else None
    )
    projects = [
        {
            "identifier": identifier,
            "status": record.get("status"),
            "frames_expected": record.get("expected_frames"),
            "frames_available_current": record.get("frame_count", 0),
            "frames_processed_this_run": record.get("frames_processed_this_run", 0)
            if record.get("last_run_id") == run_id else 0,
            "frames_reused_this_run": record.get("frames_reused_this_run", 0)
            if record.get("last_run_id") == run_id else 0,
            "bytes": record.get("total_bytes", 0),
            "processing_seconds": record.get("processing_seconds", 0.0),
            "error": record.get("error"),
            "warnings": record.get("warnings") or [],
            "objects": record.get("objects"),
        }
        for identifier, record in sorted(records)
    ]
    report: dict[str, object] = {
        "schema_version": 2,
        "generated_at": _now(),
        "terminal_state": terminal_state,
        "terminal_message": terminal_message,
        "started_at": queue.get("started_at"),
        "finished_at": queue.get("finished_at"),
        "wall_clock_seconds": queue.get("wall_clock_seconds", 0.0),
        "accumulated_processing_seconds": processing_seconds,
        "processing_seconds_this_run": round(processing_seconds_this_run, 6),
        "projects_discovered": len(records),
        "projects_completed": completed,
        "projects_skipped": skipped,
        "projects_recovered": recovered,
        "projects_failed": failed,
        "projects_interrupted": interrupted,
        "projects_review": review,
        "frames_expected": frames_expected,
        "frames_processed_this_run": frames_processed_this_run,
        "frames_reused_this_run": frames_reused_this_run,
        "frames_available_current": frames_available_current,
        "frames_processed_historical_total": queue.get("historical_frames_processed", 0),
        "total_bytes": total_bytes,
        "average_fps": fps,
        "output_type": OUTPUT_TYPE,
        "outputs": config.outputs,
        "projects": projects,
    }
    _atomic_write(
        config.output_base / REPORT_JSON_NAME,
        (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    lines = [
        "# " + tr("Render queue summary"),
        "",
        "- " + tr("Final state: `{state}`", state=terminal_state),
        "- " + tr("Start UTC: `{time}`", time=report["started_at"]),
        "- " + tr("End UTC: `{time}`", time=report["finished_at"]),
        "- " + tr("Total wall time: `{time}`", time=_duration_text(report["wall_clock_seconds"])),
        "- " + tr("Accumulated processing time: `{time}`", time=_duration_text(processing_seconds)),
        "- " + tr(
            "Projects: {found} discovered, {completed} completed, {skipped} skipped, {recovered} recovered, "
            "{review} to review, {failed} failed, {interrupted} interrupted",
            found=len(records), completed=completed, skipped=skipped, recovered=recovered,
            review=review, failed=failed, interrupted=interrupted,
        ),
        "- " + tr("Frames in this run: {processed} processed, {reused} reused",
                  processed=frames_processed_this_run, reused=frames_reused_this_run),
        "- " + tr("Validated frames now available: {available} of {expected} expected",
                  available=frames_available_current, expected=frames_expected),
        "- " + tr("Frames processed in all runs: {count}", count=report["frames_processed_historical_total"]),
        "- " + tr("Bytes produced: {count}", count=total_bytes),
        "- " + (tr("Average FPS: {fps:.6f}", fps=fps) if fps is not None
                else tr("Average FPS: n/a (no frames processed)")),
        "",
        "## " + tr("Projects"),
        "",
        tr("| Project | State | Processed | Reused | Available | Bytes | Processing | Warnings |"),
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for project in projects:
        notes = [text for text in [project["error"], *project["warnings"]] if text]
        error = "; ".join(str(text) for text in notes).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{project['identifier']}` | `{project['status']}` | {project['frames_processed_this_run']} | {project['frames_reused_this_run']} | {project['frames_available_current']} | {project['bytes']} | {_duration_text(project['processing_seconds'])} | {error} |"
        )
    if terminal_message:
        lines.extend(["", "**" + tr("Final message:") + f"** {terminal_message}"])
    _atomic_write(
        config.output_base / REPORT_MARKDOWN_NAME,
        ("\n".join(lines) + "\n").encode("utf-8"),
    )
    return report


class BatchQueue:
    def __init__(
        self,
        config: QueueConfig,
        logger: logging.Logger,
        stop_event: threading.Event,
        only: tuple[str, ...] = (),
        redo: tuple[str, ...] = (),
        redo_changed: bool = False,
        watch: bool = False,
    ):
        self.only = only
        self.watch = watch
        self.seen: dict[str, tuple[int, int] | None] = {}
        self.redo = redo
        self.redo_changed = redo_changed
        self.config = config
        self.logger = logger
        self.stop_event = stop_event
        self.warned: set[str] = set()
        self.unreadable: set[str] = set()  # Clips without permission, that somebody can give later
        self.process_lock = QueueLock(config, logger)
        self.process_lock.acquire()
        try:
            self.state = StateStore(config.state_file, config.output_base)
        except Exception:
            self.process_lock.release()
            raise
        self.runner = SammieRunner(config, logger)
        self.staging_base = config.output_base / STAGING_DIR_NAME
        self.preview_base = config.output_base / PREVIEW_DIR_NAME
        self.discovered_ids: set[str] = set()
        self.availability = Availability(
            config.only_when_idle, config.render_hours, config.min_free_gb,
            (config.output_base,), self.runner.gpu_problem, self.runner.sammie_problem, logger,
        )

    def _wait_until_available(self) -> None:
        """Wait for the hours, for nobody to use the computer and, with watch, for it to be repaired."""
        problem = self.availability.wait(self.stop_event, self.state.set_waiting, self.watch)
        self._check_interrupted(tr("the queue"))
        if problem is not None:
            raise MachineProblem(problem)

    def _check_interrupted(self, activity: str) -> None:
        if self.stop_event.is_set():
            raise InterruptedRun(tr("Interrupted during {activity}", activity=activity))

    def _write_reports_safely(self, terminal_state: str, message: str | None) -> None:
        try:
            write_queue_reports(
                self.config,
                self.state,
                self.discovered_ids,
                terminal_state,
                message,
            )
        except Exception:
            self.logger.exception(
                tr("The queue summary could not be written state=%s; the original exception is kept"),
                terminal_state,
            )

    def _preview_path(self, project: Project) -> Path:
        return self.preview_base / f"{project.identifier}.jpg"

    def _job(self, project: Project, session_dir: Path) -> dict[str, object]:
        return {
            "input": str(project.path),
            "session_dir": str(session_dir),
            "selection": project.selection if project.search and project.points is None else None,
            "settings": project.settings,
            **({"points": list(project.points)} if project.points is not None else {}),
        }

    def _warn_once(self, text: str) -> None:
        if text not in self.warned:
            self.warned.add(text)
            self.logger.warning("%s", text)

    def _discover(self) -> list[Project]:
        projects = discover_projects(self.config, self._warn_once)
        return self._matching(projects, self.only) if self.only else projects

    @staticmethod
    def _matching(projects: list[Project], patterns: tuple[str, ...]) -> list[Project]:
        for pattern in patterns:
            if not any(_matches(project.identifier, (pattern,)) for project in projects):
                raise ConfigError(tr("No clip matches {pattern}", pattern=pattern))
        return [project for project in projects if _matches(project.identifier, patterns)]

    def _check_jobs(self, projects: list[Project]) -> None:
        """Find at the start the configuration errors that would make clips fail."""
        checked = set()
        for project in projects:
            if project.problem is not None:
                continue
            key = json.dumps(
                [project.is_project, project.points is None, project.selection, project.settings], sort_keys=True
            )
            if key in checked:
                continue
            checked.add(key)
            self._check_interrupted(tr("the configuration check"))
            job = self._job(project, self.staging_base / f"check-{uuid.uuid4().hex}")
            reason = self.runner.check({**job, "detect_only": True})
            if reason is not None:
                raise ConfigError(tr(
                    "Invalid configuration for {clip}: {reason}",
                    clip=project.identifier, reason=reason,
                ))

    def _clean_staging(self) -> None:
        """The lock of the output folder guarantees that nobody else uses this one."""
        self.staging_base.mkdir(parents=True, exist_ok=True)
        for path in self.staging_base.iterdir():
            self.logger.warning(tr("Cleaning interrupted staging: %s"), path)
            self._safe_cleanup(path)

    def _safe_cleanup(self, path: Path) -> None:
        resolved = path.resolve(strict=False)
        if resolved == self.staging_base or self.staging_base not in resolved.parents:
            raise QueueError(tr("Attempt to clean outside staging: {path}", path=path))
        if path.exists():
            shutil.rmtree(path)

    def _cleanup_attempt(self, path: Path) -> None:
        try:
            self._safe_cleanup(path)
        except (OSError, QueueError) as exc:
            self.logger.warning(tr("The staging of attempt %s could not be cleaned: %s"), path, exc)

    def _recover_or_skip(
        self,
        project: Project,
        record: dict[str, object],
        project_hash: str,
    ) -> str:
        expected = record.get("expected_frames")
        expected_frames = expected if isinstance(expected, int) and not isinstance(expected, bool) else 0
        expected_width_value = record.get("expected_width")
        expected_width = (
            expected_width_value
            if isinstance(expected_width_value, int) and not isinstance(expected_width_value, bool)
            else 0
        )
        expected_height_value = record.get("expected_height")
        expected_height = (
            expected_height_value
            if isinstance(expected_height_value, int) and not isinstance(expected_height_value, bool)
            else 0
        )
        current = (
            record.get("project_hash") == project_hash
            and record.get("config_hash") == project.fingerprint()
        )
        if not project.output_dir.exists():
            # Without a search, a project without points is left for review whatever the text is
            same_search = record.get("search", True) == project.search
            return "review" if current and same_search and record.get("status") == "review" else "process"
        if not current or expected_frames < 1 or expected_width < 1 or expected_height < 1:
            self.state.update(
                project,
                status="failed",
                error=(
                    tr(
                        "There is already an output from another version or with other settings in {path}; "
                        "use --redo to render it again",
                        path=project.output_dir,
                    )
                ),
                finished_at=_now(),
            )
            return "failed"
        try:
            signature = output_signature(project.output_dir)
            # Reading every frame again takes minutes, so it is only done if some file is not the same
            if record.get("status") != "completed" or record.get("output_signature") != signature:
                report = validate_completed_output(
                    project.output_dir,
                    record.get("expected_outputs") or [],
                    expected_frames,
                    expected_width,
                    expected_height,
                    self.stop_event,
                )
                self.state.update(
                    project, output_signature=signature,
                    frame_count=report.frame_count, total_bytes=report.total_bytes,
                )
        except InterruptedRun:
            raise
        except (OSError, QueueError) as exc:
            self.state.update(
                project,
                status="failed",
                error=tr("Invalid final output, it will not be overwritten: {error}", error=exc),
                finished_at=_now(),
            )
            return "failed"
        if record.get("status") == "completed":
            self.state.update(
                project,
                frames_processed_this_run=0,
                frames_reused_this_run=record.get("frame_count", 0),
                processing_seconds_this_run=0.0,
                last_run_id=self.state.data["queue"].get("run_id"),
            )
            return "skipped"
        self.state.update(
            project,
            status="completed",
            error=None,
            finished_at=_now(),
            recovered=True,
            frames_processed_this_run=0,
            frames_reused_this_run=record.get("frame_count", 0),
            processing_seconds_this_run=0.0,
            last_run_id=self.state.data["queue"].get("run_id"),
        )
        return "skipped"

    def _process_once(self, project: Project, project_hash: str) -> None:
        attempt = self.state.mark_running(project)
        attempt_root = self.staging_base / hashlib.sha256(
            f"{project.identifier}:{attempt}:{uuid.uuid4().hex}".encode("utf-8")
        ).hexdigest()
        attempt_root.mkdir(parents=True, exist_ok=False)
        self.state.update(project, staging_dir=str(attempt_root))
        self.logger.info(tr("Project=%s attempt=%d"), project.identifier, attempt)
        try:
            self._check_interrupted(tr("the project start"))
            export_folder = attempt_root / "output"
            export_folder.mkdir()
            preview = self._preview_path(project)
            preview.parent.mkdir(parents=True, exist_ok=True)
            result = self.runner.run({
                **self._job(project, attempt_root / "session"),
                "output_dir": str(export_folder),
                "output_name": project.output_dir.name,
                "outputs": list(project.outputs),
                "preview_path": str(preview),
            }, self.stop_event, lambda stage, percent: self.state.update(project, stage=stage, percent=percent))
            status = result.get("status")
            self.state.update(
                project, warnings=result.get("warnings") or [], objects=result.get("objects")
            )
            if status == "review":
                raise ReviewNeeded(tr("{reason}. Image: {path}", reason=result.get("reason"), path=preview))
            outputs, report = check_result(project, result, export_folder, self.stop_event)
            total_frames, width, height = report.frame_count, report.width, report.height
            self.state.update(
                project,
                expected_outputs=outputs,
                expected_frames=total_frames,
                expected_width=width,
                expected_height=height,
            )
            current_hash = hash_file(project.path, self.stop_event)
            if current_hash != project_hash:
                raise InputChanged(tr("The input changed during processing: {path}", path=project.path))
            write_report(export_folder, project, project_hash, result, report)
            self._check_interrupted(tr("the report"))
            promote_output(
                export_folder,
                project.output_dir,
                outputs,
                total_frames,
                width,
                height,
                self.stop_event,
            )
            validate_completed_output(
                project.output_dir, outputs, total_frames, width, height, self.stop_event
            )
            signature = output_signature(project.output_dir)
            self._cleanup_attempt(attempt_root)
            self._check_interrupted(tr("the final confirmation"))
            self.state.update(
                project,
                status="completed",
                error=None,
                finished_at=_now(),
                output_dir=str(project.output_dir),
                frame_count=report.frame_count,
                total_bytes=report.total_bytes,
                recovered=False,
                output_signature=signature,
                staging_dir=None,
                frames_processed_this_run=report.frame_count,
                frames_reused_this_run=0,
                last_run_id=self.state.data["queue"].get("run_id"),
            )
            self.logger.info(
                tr("Completed project=%s frames=%d bytes=%d output=%s"),
                project.identifier,
                report.frame_count,
                report.total_bytes,
                project.output_dir,
            )
        except InterruptedRun:
            self.state.update(
                project,
                status="interrupted",
                error=tr("Interrupted by a signal"),
                finished_at=_now(),
            )
            self._cleanup_attempt(attempt_root)
            self.state.update(project, staging_dir=None)
            raise
        except (OSError, QueueError) as exc:
            review = isinstance(exc, ReviewNeeded)
            self.state.update(
                project,
                status="review" if review else "failed",
                error=str(exc),
                finished_at=_now(),
            )
            self._cleanup_attempt(attempt_root)
            self.state.update(project, staging_dir=None)
            if review or isinstance(exc, (InputChanged, GpuBusy)):
                raise
            raise QueueError(str(exc)) from exc
        finally:
            if attempt_root.exists():
                self._cleanup_attempt(attempt_root)

    def run(self) -> RunSummary:
        """Render every clip. With watch, go on waiting for new ones until it is stopped."""
        try:
            if not self.watch:
                return self._run_once()
            first, last_error = True, None
            while True:
                seen = dict(self.seen)
                try:
                    projects = None if first else self._new_inputs(set())
                    if first or projects:
                        self._run_once(projects)
                        self.logger.info(tr("Waiting for new clips"))
                    first, last_error = False, None
                    self.stop_event.wait(WATCH_SECONDS)
                except InterruptedRun:
                    raise
                except (OSError, QueueError) as exc:
                    # A bad file or a network folder that is not there: it can be solved while this waits
                    self.seen = seen
                    if str(exc) != last_error:
                        last_error = str(exc)
                        self.logger.error(tr("The queue will try again: %s"), exc)
                    self.stop_event.wait(WATCH_RETRY_SECONDS)
                self._check_interrupted(tr("the wait for new clips"))
        finally:
            self.process_lock.release()

    def _run_once(self, projects: list[Project] | None = None) -> RunSummary:
        self.state.begin_queue()
        try:
            summary = self._run_locked(projects)
            terminal_state = "failed" if summary.failed else "review" if summary.review else "complete"
            messages = {"failed": tr("One or more clips failed"), "review": tr("There are clips to review")}
            report = write_queue_reports(
                self.config,
                self.state,
                self.discovered_ids,
                terminal_state,
                messages.get(terminal_state),
            )
            self.logger.info(
                tr("Queue summary state=%s frames=%d bytes=%d fps=%s wall_time=%.3fs file=%s"),
                terminal_state,
                report["frames_processed_this_run"],
                report["total_bytes"],
                report["average_fps"],
                report["wall_clock_seconds"],
                self.config.output_base / REPORT_MARKDOWN_NAME,
            )
            return summary
        except InterruptedRun as exc:
            self._write_reports_safely("interrupted", str(exc))
            raise
        except (OSError, QueueError) as exc:
            self._write_reports_safely("failed", str(exc))
            raise

    def preview(self) -> tuple[Path, int]:
        """Only select, without rendering or touching the state. Returns the page and the clips to look at."""
        try:
            self._clean_staging()
            projects = self._discover()
            self._check_jobs(projects)
            entries = self._preview_projects(projects)
            return self.preview_base / "index.html", sum(entry["status"] != "complete" for entry in entries)
        finally:
            self.process_lock.release()

    def _preview_projects(self, projects: list[Project]) -> list[dict[str, object]]:
        """Make the selection of the clips, and the page that shows it."""
        entries: list[dict[str, object]] = []
        write_preview_page(self.preview_base, entries)
        for index, project in enumerate(projects, start=1):
            self._check_interrupted(tr("the preview"))
            self.logger.info(tr("Preview %d/%d: %s"), index, len(projects), project.identifier)
            image = self._preview_path(project)
            image.parent.mkdir(parents=True, exist_ok=True)
            image.unlink(missing_ok=True)
            session = self.staging_base / uuid.uuid4().hex
            try:
                if project.problem is not None:
                    raise QueueError(project.problem)
                if self._outdated_points(project):
                    raise ReviewNeeded(tr("The input changed after selecting it by hand. Select it again"))
                result = self.runner.run({
                    **self._job(project, session), "detect_only": True, "preview_path": str(image),
                }, self.stop_event)
            except InterruptedRun:
                raise
            except (OSError, QueueError) as exc:
                result = {"status": "review" if isinstance(exc, ReviewNeeded) else "error", "reason": str(exc)}
            finally:
                self._cleanup_attempt(session)
            if result.get("status") not in ("complete", "review"):
                result["status"] = "error"
            self.logger.info(
                "%s: %s %s", project.identifier, result["status"],
                "; ".join([
                    str(result.get("reason") or _objects_text(result.get("objects"))),
                    *(result.get("warnings") or []),
                ]),
            )
            entries.append({
                **result,
                "identifier": project.identifier,
                "text": _text_searched(project, result) if project.search else None,
                "by_hand": project.points is not None,
                "image": image.relative_to(self.preview_base) if image.exists() else None,
            })
            # After each clip, so it can be looked at while it advances
            write_preview_page(self.preview_base, entries)
        return entries

    def _outdated_points(self, project: Project, input_hash: str | None = None) -> bool:
        """Whether the input is not the one that the points were selected on."""
        if project.points is None:
            return False
        return (input_hash or hash_file(project.path, self.stop_event)) != project.points_input_hash

    def select(self, patterns: tuple[str, ...]) -> int:
        """
        Open Sammie to select by hand the clips that match the patterns or, without patterns, the
        ones that need a review and are not rendered yet. Returns how many still need a look.
        """
        try:
            if not (self.config.sammie_root / "sammie" / "select_points.py").is_file():
                raise ConfigError(tr("This Sammie cannot select clips by hand: sammie/select_points.py is missing"))
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                raise QueueError(tr("Selecting by hand needs a desktop, and there is no display here"))
            self._clean_staging()
            projects = self._discover()
            if patterns:
                projects = self._matching(projects, patterns)
            else:
                projects = [project for project in projects if not project.output_dir.exists()]
            self._check_jobs(projects)
            entries = self._preview_projects(projects)
            chosen = [
                (project, entry) for project, entry in zip(projects, entries)
                if entry["status"] == "review" or (patterns and entry["status"] == "complete")
            ]
            if chosen:
                self._select_by_hand(chosen)
                write_preview_page(self.preview_base, entries)
            else:
                self.logger.info(tr("There are no clips to select by hand"))
            return sum(entry["status"] != "complete" for entry in entries)
        finally:
            self.process_lock.release()

    def _select_by_hand(self, chosen: list[tuple[Project, dict[str, object]]]) -> None:
        # Before the window opens, so an input that changes meanwhile is noticed
        hashes = [hash_file(project.path, self.stop_event) for project, _ in chosen]

        def on_message(message: dict[str, object]) -> None:
            event, index = message.get("event"), message.get("index")
            if not isinstance(index, int) or not 0 <= index < len(chosen):
                raise QueueError(tr("Invalid message from Sammie: {line!r}", line=str(message)[:200]))
            project, entry = chosen[index]
            if event == "saved":
                path = selection_path(self.config, project.identifier)
                content = {"input_sha256": hashes[index], "saved_at": _now(), "points": message.get("points")}
                _atomic_write(path, (json.dumps(content, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
                # The image is from before
                entry.update(status="complete", reason=None, warnings=[], by_hand=True, image=None,
                             objects=[{"id": i} for i in sorted({p["object_id"] for p in message["points"]})],
                             selected_frame=min(p["frame"] for p in message["points"]))
                self.logger.info(tr("Selection saved=%s: %s"), project.identifier, path)
            elif event == "failed":
                entry.update(status="error", reason=message.get("reason"))
                self.logger.error(tr("Sammie could not open=%s: %s"), project.identifier, message.get("reason"))
            else:
                self.logger.info(tr("Not selected=%s"), project.identifier)

        self.logger.info(tr("Opening Sammie. Clips to select by hand: %d"), len(chosen))
        session = self.staging_base / uuid.uuid4().hex
        try:
            result = self.runner.select({
                "session_dir": str(session),
                "language": self.config.language,
                "clips": [
                    {
                        "input": str(project.path),
                        "name": project.identifier,
                        "reason": entry.get("reason"),
                        "points": list(project.points or entry.get("points") or []),
                        "settings": project.settings,
                    }
                    for project, entry in chosen
                ],
            }, self.stop_event, on_message)
        finally:
            self._cleanup_attempt(session)
        if result.get("status") != "complete":
            raise QueueError(f"Sammie: {result.get('reason') or result.get('status')}")

    def _set_aside(self, project: Project, folder: Path) -> None:
        """Move an output that will be rendered again, without deleting it."""
        if not project.output_dir.exists():
            return
        target = folder / project.output_dir.relative_to(self.config.output_base)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(project.output_dir, target)
        except OSError as exc:
            raise QueueError(tr("{path} could not be set aside: {error}", path=project.output_dir, error=exc)) from exc
        self.logger.info(tr("Previous output set aside=%s: %s"), project.identifier, target)

    def _run_locked(self, projects: list[Project] | None) -> RunSummary:
        self._clean_staging()
        outcomes: dict[str, str] = {}  # The last one of each clip
        if projects is None:
            projects = self._discover()
        self.logger.info(tr("Scan complete: %d clips"), len(projects))
        if not projects:
            self.logger.warning(tr("No videos or .sammie projects were found"))
        looks: dict[str, int] = {}
        while projects:
            self.discovered_ids |= {project.identifier for project in projects}
            for project in projects:
                self.seen[project.identifier] = _file_signature(project.path)
                self.unreadable.discard(project.identifier)
                looks[project.identifier] = looks.get(project.identifier, 0) + 1
            self._check_jobs(projects)
            redo = self._matching(projects, self.redo) if self.redo else []
            self.redo = ()
            self._run_projects(projects, redo, outcomes)
            ignored = {name for name, count in looks.items() if count >= MAX_LOOKS}
            projects = self._new_inputs(ignored)
            if projects:
                self.logger.info(tr("Clips added while rendering: %d"), len(projects))
            else:
                for project in discover_projects(self.config) if ignored else []:
                    if project.identifier in ignored:  # Only another change makes it be looked at again
                        self.seen[project.identifier] = _file_signature(project.path)
        self._check_interrupted(tr("closing the queue"))
        results = list(outcomes.values())
        return RunSummary(
            len(results), *(results.count(name) for name in ("completed", "skipped", "failed", "review"))
        )

    def _new_inputs(self, ignored: set[str]) -> list[Project]:
        """Clips added or replaced since they were looked at, once nobody is writing them."""
        while True:
            self._check_interrupted(tr("the queue"))
            projects = [
                project for project in discover_projects(self.config, self._warn_once)
                if (not self.only or _matches(project.identifier, self.only))
                and project.identifier not in ignored
                and (
                    project.identifier not in self.seen
                    or self.seen[project.identifier] != _file_signature(project.path)
                    or (project.identifier in self.unreadable and os.access(project.path, os.R_OK))
                )
            ]
            now = time.time()
            if not any(0 <= now - _modified(project.path) < SETTLE_SECONDS for project in projects):
                return projects
            self.stop_event.wait(min(1, SETTLE_SECONDS))

    def _run_projects(self, projects: list[Project], redo: list[Project], outcomes: dict[str, str]) -> None:
        replaced = self.config.output_base / REPLACED_DIR_NAME / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        pending: list[tuple[Project, str, tuple[int, int] | None]] = []
        for project in projects:
            try:
                if project.problem is not None:
                    raise QueueError(project.problem)
                signature = _file_signature(project.path)
                project_hash = self._known_hash(project, signature) or hash_file(project.path, self.stop_event)
            except InterruptedRun:
                raise
            except (OSError, QueueError) as exc:
                if isinstance(exc, PermissionError):
                    self.unreadable.add(project.identifier)
                error = tr("The input cannot be read: {error}", error=exc) if isinstance(exc, OSError) else str(exc)
                self.state.prepare(project, "")
                self.state.update(project, status="failed", error=error, finished_at=_now())
                self.logger.error(tr("This clip is left out=%s: %s"), project.identifier, error)
                outcomes[project.identifier] = "failed"
                continue
            record = self.state.prepare(project, project_hash)
            settled = signature is not None and time.time() - signature[0] / 1e9 > TRUSTED_AGE_SECONDS
            self.state.update(
                project, project_path=str(project.path), input_signature=list(signature) if settled else None,
            )
            render_again = project in redo or (self.redo_changed and self._input_changed(record, project_hash))
            if self._outdated_points(project, project_hash) and (render_again or not project.output_dir.exists()):
                self.state.update(
                    project, status="review", finished_at=_now(),
                    error=tr("The input changed after selecting it by hand. Select it again"),
                )
                outcome = "review"
            elif render_again:
                self._set_aside(project, replaced)
                outcome = "process"
            else:
                outcome = self._recover_or_skip(project, record, project_hash)
            if outcome == "process":
                pending.append((project, project_hash, signature))
                continue
            outcomes[project.identifier] = outcome
            if outcome == "skipped":
                self.logger.info(tr("Skipped, already validated project=%s"), project.identifier)
            elif outcome == "review":
                self.logger.warning(tr("Still to review=%s: %s"), project.identifier, record.get("error"))
            else:
                self.logger.error(tr("An existing output prevents processing=%s"), project.identifier)

        for project, project_hash, signature in pending:
            total_attempts = self.config.job_retries + 1
            outcome = "failed"
            attempt_index = machine_failures = 0
            while attempt_index < total_attempts:
                self._check_interrupted(tr("the queue"))
                self._wait_until_available()
                try:
                    if _file_signature(project.path) != signature:
                        error = tr("The input changed during processing: {path}", path=project.path)
                        self.state.update(project, status="failed", error=error, finished_at=_now())
                        raise InputChanged(error)
                    self._process_once(project, project_hash)
                    outcome = "completed"
                    break
                except InterruptedRun:
                    raise
                except ReviewNeeded as exc:
                    self.logger.warning(tr("To review=%s: %s"), project.identifier, exc)
                    outcome = "review"
                    break
                except QueueError as exc:
                    self.logger.error(
                        tr("Failed project=%s attempt=%d/%d: %s"),
                        project.identifier,
                        attempt_index + 1,
                        total_attempts,
                        exc,
                    )
                    if isinstance(exc, (InputChanged, GpuBusy)):
                        break
                    if self.availability.look(self._job(project, self.staging_base / f"check-{uuid.uuid4().hex}")):
                        machine_failures += 1
                        if machine_failures < MAX_MACHINE_FAILURES:
                            # The clip is not to blame, so it is still to render and this attempt does not count
                            self.state.update(project, status="pending", error=None)
                            continue
                    attempt_index += 1
                    if attempt_index < total_attempts:
                        self.stop_event.wait(min(2 ** (attempt_index - 1), 30))
            outcomes[project.identifier] = outcome

    def _known_hash(self, project: Project, signature: tuple[int, int] | None) -> str | None:
        """Hash of an input that was already read and has not been written since."""
        record = self.state.projects.get(project.identifier)
        for known in (record, record.get("previous") if isinstance(record, dict) else None):
            if (
                signature is not None and isinstance(known, dict)
                and known.get("input_signature") == list(signature)
                and known.get("project_path") == str(project.path)
                and isinstance(known.get("project_hash"), str)
            ):
                return known["project_hash"] or None
        return None

    @staticmethod
    def _input_changed(record: dict[str, object], project_hash: str) -> bool:
        """True if the finished output was rendered from another version of the input."""
        finished = record.get("previous")
        return (
            record.get("status") != "completed"
            and isinstance(finished, dict)
            and finished.get("project_hash") != project_hash
        )


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        metadata = path.stat()
    except OSError:
        return None
    return metadata.st_mtime_ns, metadata.st_size


def _lock_holder(path: Path) -> int | None:
    """PID that holds the lock. It is only looked up: taking it could stop a queue that is starting."""
    try:
        inode = path.stat().st_ino
        pid = json.loads(path.read_text(encoding="utf-8"))["pid"]
        locks = Path("/proc/locks").read_text(encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for line in locks.splitlines():
        fields = line.split()  # 1: FLOCK ADVISORY WRITE pid major:minor:inode 0 EOF
        if len(fields) >= 6 and fields[1] == "FLOCK" and fields[4] == str(pid) and (
            fields[5].rsplit(":", 1)[-1] == str(inode)
        ):
            return pid
    return None


def queue_status(config: QueueConfig) -> dict[str, object]:
    """What another program needs to show the queue. It changes nothing and needs no lock."""
    pid = _lock_holder(config.state_file.with_name(config.state_file.name + ".lock"))
    data: dict[str, object] = {}
    if config.state_file.exists():
        try:
            data = _mapping(json.loads(config.state_file.read_text(encoding="utf-8")), "state_file")
        except (OSError, ValueError, ConfigError) as exc:
            raise QueueError(
                tr("The state {path} cannot be read: {error}", path=config.state_file, error=exc)
            ) from exc
    records = data.get("projects")
    if data.get("output_dir") not in (None, str(config.output_base)):  # The last run was for another folder
        others = data.get("other_outputs")
        records = others.get(str(config.output_base)) if isinstance(others, dict) else None
    records = records if isinstance(records, dict) else {}
    queue = data.get("queue")
    queue = queue if isinstance(queue, dict) else {}

    clips = []
    for project in discover_projects(config):
        record = records.get(project.identifier)
        record = record if isinstance(record, dict) else {}
        status = record.get("status", "pending")
        started = record.get("started_at")
        if status == "running" and pid is None:
            status = "interrupted"
        elif status in ("completed", "failed", "review") and isinstance(started, str) and (
            _modified(project.path) > datetime.fromisoformat(started).timestamp()
        ):
            status = "changed"  # The input is newer, so what is known is about another version
        if project.problem is not None:
            status = "failed"
        clips.append({
            "name": project.identifier,
            "status": status,
            "stage": record.get("stage") if status == "running" else None,
            "percent": record.get("percent") if status == "running" else None,
            "error": project.problem or (record.get("error") if status in ("failed", "review") else None),
            "warnings": record.get("warnings") or [] if status == "completed" else [],
            "output_dir": str(project.output_dir),
        })
    state = queue.get("terminal_state") or "pending"
    return {
        "input_dir": str(config.base_dir),
        "output_dir": str(config.output_base),
        "log_file": str(config.log_file),
        "mode": config.mode,
        "running": pid is not None,
        "pid": pid,
        "state": "interrupted" if state == "running" and pid is None else state,
        "message": queue.get("terminal_message"),
        "waiting": queue.get("waiting") if pid is not None else None,
        "clips": clips,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("config.yaml"),
        help="Path of the YAML configuration",
    )
    parser.add_argument(
        "--model", "--modelo", choices=sorted(MATTING_MODELS),
        help="Use this matting model on every clip, .sammie projects included",
    )
    parser.add_argument(
        "--preview", action="store_true",
        help="Only select the objects of each clip and create a page to check them, without rendering",
    )
    parser.add_argument(
        "--select", nargs="*", metavar="PATTERN",
        help="Open Sammie to select by hand the clips that need a review, or the ones that match, "
             "such as \"scene_03/*\"",
    )
    parser.add_argument("--render", action="store_true", help="Render after --select")
    parser.add_argument(
        "--only", nargs="+", default=[], metavar="PATTERN", help="Use only the clips that match",
    )
    parser.add_argument(
        "--redo", nargs="+", default=[], metavar="PATTERN",
        help="Render again the clips that match. The previous output is moved to replaced/",
    )
    parser.add_argument(
        "--redo-changed", action="store_true",
        help="Like --redo, for the finished clips whose input file changed",
    )
    parser.add_argument(
        "--watch", action="store_true",
        help="Do not end: wait for new clips and render them, until it is stopped",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="Only print the state of the queue and its clips, as JSON. It can be used while it runs",
    )
    args = parser.parse_args(argv)
    if args.status and (args.preview or args.select is not None or args.redo or args.redo_changed or args.only or args.watch):
        parser.error("--status can only be used with --config and --model")
    if args.preview and args.select is not None:
        parser.error("--preview and --select cannot be used together")
    if args.render and args.select is None:
        parser.error("--render is only for --select")
    if (args.redo or args.redo_changed) and (args.preview or (args.select is not None and not args.render)):
        parser.error("--redo and --redo-changed are only for rendering")
    if args.watch and (args.preview or (args.select is not None and not args.render)):
        parser.error("--watch is only for rendering")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config, args.model)
        if args.status:
            print(json.dumps(queue_status(config), ensure_ascii=False))
            return 0
        logger = configure_logging(config.log_file)
    except (ConfigError, QueueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    stop_event = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        del frame
        logger.warning(tr("Received signal %s; requesting a clean stop"), signum)
        stop_event.set()

    previous_sigint = signal.signal(signal.SIGINT, request_stop)
    previous_sigterm = signal.signal(signal.SIGTERM, request_stop)
    try:
        batch = BatchQueue(config, logger, stop_event, tuple(args.only), tuple(args.redo), args.redo_changed, args.watch)
        if args.select is not None:
            pending = batch.select(tuple(args.select))
            logger.info(tr("Manual selection finished. Clips still to look at: %d"), pending)
            if not args.render:
                return 3 if pending else 0
            batch = BatchQueue(config, logger, stop_event, tuple(args.only), tuple(args.redo), args.redo_changed, args.watch)
        if args.preview:
            page, pending = batch.preview()
            logger.info(tr("Preview ready, %d clips to look at: %s"), pending, page)
            return 3 if pending else 0
        summary = batch.run()
        logger.info(
            tr("Summary discovered=%d completed=%d skipped=%d to_review=%d failed=%d"),
            summary.discovered,
            summary.completed,
            summary.skipped,
            summary.review,
            summary.failed,
        )
        return 1 if summary.failed else 3 if summary.review else 0
    except InterruptedRun as exc:
        logger.warning(tr("Queue interrupted: %s"), exc)
        return 130
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2
    except (OSError, QueueError) as exc:
        logger.error(tr("Queue aborted: %s"), _printable(exc))
        return 1
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    raise SystemExit(main())
