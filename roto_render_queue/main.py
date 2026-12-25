#!/usr/bin/env python3
"""Cola serial reanudable que recorta videos y proyectos con Sammie-Roto-2, sin interfaz."""

from __future__ import annotations

import argparse
import errno
import fcntl
import fnmatch
import hashlib
import html
import json
import logging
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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")  # OpenCV lo lee al importarse

import cv2
import numpy as np
import yaml


MODELOS_MATTING = {"VideoMaMa", "MatAnyone", "MatAnyone2", "MatAnyone-E"}
EXTENSIONES_VIDEO = {".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm"}
EXTENSION_PROYECTO = ".sammie"
TIPO_SALIDA = "Matting-Matte"
SALIDAS = {"juntos": "combined", "separados": "separate", "exr": "exr"}
MODULO_SAMMIE = "sammie.headless"
CHECK_TIMEOUT = 60.0
CANCEL_TIMEOUT = 20.0
KILL_TIMEOUT = 5.0
STATE_SCHEMA_VERSION = 3
PREVIEW_DIR_NAME = "vista_previa"
STAGING_DIR_NAME = ".staging"


class QueueError(RuntimeError):
    """Error operativo esperado de la cola."""


class ConfigError(QueueError):
    """Configuracion invalida."""


class InterruptedRun(QueueError):
    """Interrupcion solicitada por el usuario o el sistema."""


class ReviewNeeded(QueueError):
    """La seleccion automatica no esta clara y debe mirarla una persona."""


@dataclass(frozen=True)
class ClipOverride:
    pattern: str
    selection: dict[str, object]
    settings: dict[str, object]


@dataclass(frozen=True)
class QueueConfig:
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
    state_file: Path
    log_file: Path


@dataclass(frozen=True)
class Project:
    """Un plano: un video, o un proyecto .sammie."""
    identifier: str
    path: Path
    output_dir: Path
    selection: dict[str, object] = field(default_factory=dict)
    settings: dict[str, object] = field(default_factory=dict)
    outputs: tuple[str, ...] = ("combined",)

    @property
    def is_project(self) -> bool:
        return self.path.suffix.lower() == EXTENSION_PROYECTO

    def fingerprint(self) -> str:
        """Huella de todo lo que cambia el resultado, ademas del archivo de entrada."""
        payload = {
            "seleccion": self.selection,
            "ajustes": self.settings,
            "tipo_salida": TIPO_SALIDA,
            "salidas": self.outputs,
        }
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


REPORT_JSON_NAME = "resumen_cola.json"
REPORT_MARKDOWN_NAME = "resumen_cola.md"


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
        raise ConfigError(f"{name} debe ser un objeto YAML")
    return value


def _check_keys(mapping: dict[str, object], required: set[str], optional: set[str], name: str) -> None:
    missing = sorted(required - set(mapping))
    unknown = sorted(set(mapping) - required - optional)
    if missing or unknown:
        parts = []
        if missing:
            parts.append("faltan: " + ", ".join(missing))
        if unknown:
            parts.append("no admitidas: " + ", ".join(unknown))
        raise ConfigError(f"Claves invalidas en {name} ({'; '.join(parts)})")


def _string(mapping: dict[str, object], key: str) -> str:
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key} debe ser texto no vacio")
    return value.strip()


def _number(mapping: dict[str, object], key: str, *, allow_zero: bool) -> float:
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{key} debe ser numerico")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(f"{key} debe ser finito")
    if number < 0 or (not allow_zero and number == 0):
        qualifier = "no negativo" if allow_zero else "mayor que cero"
        raise ConfigError(f"{key} debe ser {qualifier}")
    return number


def _integer(mapping: dict[str, object], key: str, *, allow_zero: bool) -> int:
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key} debe ser entero")
    if value < 0 or (not allow_zero and value == 0):
        qualifier = "no negativo" if allow_zero else "mayor que cero"
        raise ConfigError(f"{key} debe ser {qualifier}")
    return value


def _absolute_path(mapping: dict[str, object], key: str) -> Path:
    path = Path(_string(mapping, key)).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{key} debe ser una ruta absoluta")
    return path.resolve(strict=False)


def _config_relative_path(mapping: dict[str, object], key: str, config_dir: Path) -> Path:
    path = Path(_string(mapping, key)).expanduser()
    if not path.is_absolute():
        path = config_dir / path
    return path.resolve(strict=False)


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _selection(value: object, name: str) -> dict[str, object]:
    """Traduce una seleccion de la configuracion a la que entiende Sammie."""
    data = _mapping(value, name)
    _check_keys(data, set(), {"texto", "objetos", "esperados", "umbral"}, name)
    result: dict[str, object] = {}
    if "texto" in data:
        result["text"] = _string(data, "texto")
    if "objetos" in data:
        objects = data["objetos"]
        if objects in ("todos", "mayor"):
            result["objects"] = {"todos": "all", "mayor": "largest"}[str(objects)]
        elif isinstance(objects, int) and not isinstance(objects, bool) and objects >= 1:
            result["objects"] = objects
        else:
            raise ConfigError(f"{name}.objetos debe ser todos, mayor o un numero desde 1")
    if "esperados" in data:
        result["expected"] = (
            None if data["esperados"] is None else _integer(data, "esperados", allow_zero=False)
        )
    if "umbral" in data:
        threshold = _number(data, "umbral", allow_zero=False)
        if threshold >= 1:
            raise ConfigError(f"{name}.umbral debe ser menor que 1")
        result["threshold"] = threshold
    return result


def _text_list(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ConfigError(f"{name} debe ser una lista de textos")
    return tuple(value)


def _find_python(sammie_root: Path) -> Path:
    for folder in (".venv", "venv"):
        python = sammie_root / folder / "bin" / "python"
        if python.is_file() and os.access(python, os.X_OK):
            return python
    raise ConfigError(f"No hay un interprete ejecutable en {sammie_root}/.venv/bin/python")


def load_config(config_path: Path, model_override: str | None = None) -> QueueConfig:
    try:
        path = config_path.expanduser().resolve(strict=True)
        config_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"No se puede leer la configuracion {config_path}: {exc}") from exc
    try:
        loaded = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML invalido en {path}: {exc}") from exc
    data = _mapping(loaded, "configuracion")
    if "servidor_samosa" in data:
        raise ConfigError(
            "La configuracion es de la version con Samosa. Ahora la cola usa Sammie directamente: "
            "parta de config.example.yaml, con ruta_sammie en lugar de servidor_samosa y "
            "ajustes.matany_model en lugar de modelo_matting"
        )
    _check_keys(
        data,
        {"directorio_base", "directorio_salida_base", "ruta_sammie", "seleccion", "ajustes"},
        {"salidas", "excepciones", "excluir", "reintentos_trabajo", "tiempo_sin_progreso",
         "archivo_estado", "archivo_log"},
        "configuracion",
    )
    data = {
        "salidas": ["juntos"], "excepciones": [], "excluir": [], "reintentos_trabajo": 1, "tiempo_sin_progreso": 1800,
        "archivo_estado": "estado_cola.json", "archivo_log": "cola_sammie.log", **data,
    }

    base_dir = _absolute_path(data, "directorio_base")
    output_base = _absolute_path(data, "directorio_salida_base")
    if not base_dir.is_dir():
        raise ConfigError(f"directorio_base no existe o no es directorio: {base_dir}")
    if _paths_overlap(base_dir, output_base):
        raise ConfigError("directorio_base y directorio_salida_base no pueden solaparse")

    sammie_root = _absolute_path(data, "ruta_sammie")
    if not (sammie_root / "sammie" / "headless.py").is_file():
        raise ConfigError(f"ruta_sammie no contiene un Sammie-Roto-2 con sammie/headless.py: {sammie_root}")

    if model_override is not None and model_override not in MODELOS_MATTING:
        raise ConfigError(f"modelo de matting no admitido: {model_override}")
    if not isinstance(data["excepciones"], list):
        raise ConfigError("excepciones debe ser una lista")
    overrides = []
    for index, value in enumerate(data["excepciones"], start=1):
        name = f"excepciones[{index}]"
        item = _mapping(value, name)
        _check_keys(item, {"patron"}, {"seleccion", "ajustes"}, name)
        overrides.append(ClipOverride(
            _string(item, "patron"),
            _selection(item.get("seleccion", {}), f"{name}.seleccion"),
            _mapping(item.get("ajustes", {}), f"{name}.ajustes"),
        ))
    selection = _selection(data["seleccion"], "seleccion")
    if "text" not in selection:
        raise ConfigError("seleccion.texto es obligatorio")

    outputs = _text_list(data["salidas"], "salidas")
    if not outputs or set(outputs) - set(SALIDAS):
        raise ConfigError(f"salidas debe tener una o mas de: {', '.join(SALIDAS)}")

    config_dir = path.parent
    state_file = _config_relative_path(data, "archivo_estado", config_dir)
    log_file = _config_relative_path(data, "archivo_log", config_dir)
    if state_file == log_file:
        raise ConfigError("archivo_estado y archivo_log deben ser distintos")
    return QueueConfig(
        base_dir=base_dir,
        output_base=output_base,
        sammie_root=sammie_root,
        python=_find_python(sammie_root),
        selection=selection,
        settings=_mapping(data["ajustes"], "ajustes"),
        overrides=tuple(overrides),
        exclude=_text_list(data["excluir"], "excluir"),
        outputs=tuple(output for name, output in SALIDAS.items() if name in outputs),
        model_override=model_override,
        job_retries=_integer(data, "reintentos_trabajo", allow_zero=True),
        stall_timeout=_number(data, "tiempo_sin_progreso", allow_zero=False),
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
    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(console)
    logger.addHandler(file_handler)
    return logger


def _clip_options(
    config: QueueConfig, identifier: str, is_project: bool
) -> tuple[dict[str, object], dict[str, object]]:
    """Seleccion y ajustes de un plano. La ultima excepcion que coincide gana."""
    selection = dict(config.selection)
    # Un proyecto ya trae los ajustes con los que se preparo
    settings = {} if is_project else dict(config.settings)
    for override in config.overrides:
        if fnmatch.fnmatchcase(identifier, override.pattern):
            selection.update(override.selection)
            settings.update(override.settings)
    if config.model_override is not None:
        settings["matany_model"] = config.model_override
    return selection, settings


def discover_projects(config: QueueConfig) -> list[Project]:
    candidates: dict[str, Path] = {}
    for candidate in config.base_dir.rglob("*"):
        if candidate.suffix.lower() not in EXTENSIONES_VIDEO | {EXTENSION_PROYECTO}:
            continue
        identifier = candidate.relative_to(config.base_dir).as_posix()
        if candidate.name.startswith(".") or any(
            fnmatch.fnmatchcase(identifier, pattern) for pattern in config.exclude
        ):
            continue
        if candidate.is_symlink():
            raise QueueError(f"No se admiten entradas symlink: {candidate}")
        if candidate.is_file():
            candidates[identifier] = candidate

    # El proyecto guardado de un video es su seleccion hecha a mano, asi que lo sustituye
    saved = {Path(name).with_suffix("") for name, path in candidates.items()
             if path.suffix.lower() == EXTENSION_PROYECTO}
    projects = []
    outputs: dict[Path, str] = {}
    for identifier, candidate in sorted(candidates.items()):
        relative_output = Path(identifier).with_suffix("")
        is_project = candidate.suffix.lower() == EXTENSION_PROYECTO
        if not is_project and relative_output in saved:
            continue
        if relative_output.parts[0] in {PREVIEW_DIR_NAME, STAGING_DIR_NAME}:
            raise QueueError(f"Nombre reservado para la cola, renombre la entrada: {identifier}")
        if relative_output in outputs:
            raise QueueError(
                f"Dos entradas producirian la misma salida {config.output_base / relative_output}: "
                f"{outputs[relative_output]}, {identifier}"
            )
        outputs[relative_output] = identifier
        selection, settings = _clip_options(config, identifier, is_project)
        projects.append(Project(
            identifier, candidate.resolve(strict=True), config.output_base / relative_output,
            selection, settings, config.outputs,
        ))
    for relative_output, identifier in outputs.items():
        for parent in relative_output.parents:
            if parent in outputs:
                raise QueueError(
                    f"La salida de {identifier} quedaria dentro de la de {outputs[parent]}; "
                    "renombre la carpeta o el video"
                )
    return projects


def hash_file(path: Path, stop_event: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedRun(f"Interrumpido calculando SHA-256 de {path}")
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
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary.exists():
            temporary.unlink()


class StateStore:
    def __init__(self, path: Path):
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
                raise QueueError(f"No se puede leer el estado {path}: {exc}") from exc
            loaded_map = _mapping(loaded, "archivo_estado")
            loaded_version = loaded_map.get("schema_version")
            if loaded_version != STATE_SCHEMA_VERSION:
                if loaded_version in (1, 2):
                    raise QueueError(
                        f"El estado v{loaded_version} {path} es de la version con Samosa; "
                        "mueva ese archivo a otro sitio y vuelva a ejecutar"
                    )
                raise QueueError(
                    f"Version de estado {loaded_version!r} no admitida en {path}; "
                    f"se requiere {STATE_SCHEMA_VERSION}"
                )
            if not isinstance(loaded_map.get("projects"), dict):
                raise QueueError(f"projects invalido en {path}")
            self.data = loaded_map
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
                elapsed = _elapsed_seconds(record.get("started_at"), recovery_time)
                record["processing_seconds"] = self._processing_total(record, recovery_time)
                if record.get("last_run_id") == queue.get("run_id"):
                    previous = record.get("processing_seconds_this_run", 0.0)
                    record["processing_seconds_this_run"] = round(
                        (previous if isinstance(previous, (int, float)) else 0.0) + elapsed,
                        6,
                    )
                record["status"] = "interrupted"
                record["error"] = "Ejecucion anterior interrumpida antes de completar"
                record["finished_at"] = recovery_time
                changed = True
        if queue.get("terminal_state") == "running":
            queue["terminal_state"] = "interrupted"
            queue["terminal_message"] = "Ejecucion anterior interrumpida antes de completar"
            queue["finished_at"] = recovery_time
            changed = True
        if changed:
            self.save()

    @property
    def projects(self) -> dict[str, object]:
        projects = self.data["projects"]
        if not isinstance(projects, dict):
            raise QueueError("Estado interno projects invalido")
        return projects

    def save(self) -> None:
        self.data["updated_at"] = _now()
        encoded = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        _atomic_write(self.path, encoded + b"\n")

    @staticmethod
    def _processing_total(record: dict[str, object], finished_at: str) -> float:
        previous = record.get("processing_seconds", 0.0)
        total = previous if isinstance(previous, (int, float)) and not isinstance(previous, bool) else 0.0
        if record.get("status") == "running":
            total += _elapsed_seconds(record.get("started_at"), finished_at)
        return round(max(0.0, total), 6)

    def begin_queue(self) -> None:
        queue = self.data["queue"]
        if not isinstance(queue, dict):
            raise QueueError("Estado interno queue invalido")
        now = _now()
        if queue.get("terminal_state") == "complete" or not isinstance(queue.get("started_at"), str):
            queue["started_at"] = now
            previous_run_id = queue.get("run_id", 0)
            queue["run_id"] = previous_run_id + 1 if isinstance(previous_run_id, int) else 1
        queue["last_started_at"] = now
        queue["finished_at"] = None
        queue["terminal_state"] = "running"
        queue["terminal_message"] = None
        queue.setdefault("historical_frames_processed", 0)
        self.save()

    def finish_queue(self, terminal_state: str, message: str | None) -> dict[str, object]:
        queue = self.data["queue"]
        if not isinstance(queue, dict):
            raise QueueError("Estado interno queue invalido")
        finished_at = _now()
        queue["finished_at"] = finished_at
        queue["terminal_state"] = terminal_state
        queue["terminal_message"] = message
        queue["wall_clock_seconds"] = round(
            _elapsed_seconds(queue.get("started_at"), finished_at), 6
        )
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
            existing = {
                "status": "pending",
                "attempts": 0,
                "project_path": str(project.path),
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
            raise QueueError(f"Proyecto ausente del estado: {project.identifier}")
        if values.get("finished_at") is not None and record.get("status") == "running":
            finished_at = values["finished_at"]
            queue = self.data["queue"]
            if not isinstance(queue, dict):
                raise QueueError("Estado interno queue invalido")
            previous = record.get("processing_seconds_this_run", 0.0)
            previous = previous if record.get("last_run_id") == queue.get("run_id") else 0.0
            record["processing_seconds_this_run"] = round(
                previous + _elapsed_seconds(record.get("started_at"), finished_at), 6
            )
            record["processing_seconds"] = self._processing_total(record, finished_at)
        if values.get("status") == "completed" and isinstance(values.get("frame_count"), int):
            queue = self.data["queue"]
            if not isinstance(queue, dict):
                raise QueueError("Estado interno queue invalido")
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
            raise QueueError(f"Registro invalido: {project.identifier}")
        attempts_value = record.get("attempts", 0)
        if isinstance(attempts_value, bool) or not isinstance(attempts_value, int) or attempts_value < 0:
            raise QueueError(f"Numero de intentos invalido: {project.identifier}")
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
            **run_values,
        )
        return attempts


class ProcessLock:
    def __init__(self, state_file: Path):
        self.path = state_file.with_name(state_file.name + ".lock")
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
            fd = os.open(self.path, flags, 0o600)
        except OSError as exc:
            raise QueueError(f"No se puede abrir el lock de cola {self.path}: {exc}") from exc
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise QueueError(f"El lock debe ser un archivo regular sin hardlinks: {self.path}")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            holder = os.pread(fd, 512, 0).decode("utf-8", errors="replace").strip()
            os.close(fd)
            raise QueueError(
                f"Otra instancia posee el lock {self.path}"
                + (f" ({holder})" if holder else "")
            ) from exc
        except Exception:
            os.close(fd)
            raise
        try:
            lock_owner = json.dumps({"pid": os.getpid(), "started_at": _now()}).encode("utf-8")
            os.fchmod(fd, 0o600)
            os.ftruncate(fd, 0)
            os.pwrite(fd, lock_owner + b"\n", 0)
            os.fsync(fd)
        except OSError as exc:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise QueueError(f"No se puede escribir el lock de cola {self.path}: {exc}") from exc
        self.fd = fd

    def release(self) -> None:
        if self.fd is None:
            return
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        self.fd = None


class SammieRunner:
    """Ejecuta un trabajo de sammie/headless.py en su propio proceso."""

    def __init__(self, config: QueueConfig, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.log_path = config.log_file.with_name(
            f"{config.log_file.stem}.sammie{config.log_file.suffix or '.log'}"
        )

    def _command(self, *options: str) -> list[str]:
        return [str(self.config.python), "-m", MODULO_SAMMIE, "-", *options]

    def check(self, job: dict[str, object]) -> str | None:
        """Comprueba un trabajo sin ejecutarlo. Devuelve el motivo si no es valido."""
        try:
            done = subprocess.run(
                self._command("--check"), cwd=self.config.sammie_root, text=True,
                input=json.dumps(job) + "\n", capture_output=True, timeout=CHECK_TIMEOUT,
                start_new_session=True,
            )
            result = json.loads(done.stdout.splitlines()[-1])
        except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
            raise QueueError(f"Sammie no se puede ejecutar en {self.config.sammie_root}: {exc}") from exc
        return None if result.get("status") == "complete" else str(result.get("reason"))

    def run(self, job: dict[str, object], stop_event: threading.Event) -> dict[str, object]:
        """Ejecuta el trabajo y devuelve su resultado, sea cual sea su status."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("ab", buffering=0) as log:
            log.write(f"\n===== {_now()} {job['input']}\n".encode("utf-8"))
            try:
                process = subprocess.Popen(
                    self._command("--cancel-on-eof"), cwd=self.config.sammie_root,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                    start_new_session=True,
                )
            except OSError as exc:
                raise QueueError(f"No se pudo iniciar Sammie: {exc}") from exc
            try:
                return self._follow(process, job, stop_event)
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
    ) -> dict[str, object]:
        lines: queues.Queue[bytes | None] = queues.Queue()

        def read() -> None:
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read, name="sammie-output", daemon=True).start()
        try:
            # La entrada queda abierta: si la cola muere, se cierra y Sammie cancela el trabajo
            process.stdin.write((json.dumps(job) + "\n").encode("utf-8"))
            process.stdin.flush()
        except OSError as exc:
            raise QueueError(f"Sammie termino antes de recibir el trabajo: {exc}") from exc

        last_message = time.monotonic()
        last_logged: tuple[object, int] | None = None
        while True:
            if stop_event.is_set():
                raise InterruptedRun(f"Interrumpido procesando {job['input']}")
            try:
                line = lines.get(timeout=0.2)
            except queues.Empty:
                if time.monotonic() - last_message > self.config.stall_timeout:
                    raise QueueError(
                        f"Sammie lleva {self.config.stall_timeout:g}s sin progreso; se detiene"
                    )
                continue
            if line is None:
                raise QueueError(
                    f"Sammie termino sin resultado con codigo {process.wait()}; consulte {self.log_path}"
                )
            last_message = time.monotonic()
            try:
                message = json.loads(line)
            except ValueError as exc:
                raise QueueError(f"Mensaje de Sammie no valido: {line[:200]!r}") from exc
            if message.get("event") == "result":
                return message
            stage, percent = message.get("stage"), message.get("percent")
            step = (stage, percent // 10 if isinstance(percent, int) else 0)
            if step != last_logged:
                last_logged = step
                self.logger.info("%s %s%%", stage, percent)

    def _stop(self, process: subprocess.Popen[bytes]) -> None:
        """Espera a que termine; si no lo hace, cancela y al final mata el grupo."""
        for wait, name in ((0.5, signal.SIGTERM), (CANCEL_TIMEOUT, signal.SIGKILL)):
            try:
                process.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                self.logger.info("Deteniendo Sammie pid=%s con %s", process.pid, name.name)
                try:
                    os.killpg(process.pid, name)
                except ProcessLookupError:
                    break
        try:
            process.wait(timeout=KILL_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.logger.critical("Sammie sigue vivo despues de SIGKILL pid=%s", process.pid)


def validate_sequence(
    folder: Path,
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
    extension: str = "png",
) -> SequenceReport:
    """Lee todos los frames de una secuencia y comprueba que este completa y sea un matte."""
    kind = extension.upper()
    dtype = {"png": np.uint8, "exr": np.float32}[extension]
    if expected_frames < 1:
        raise QueueError("expected_frames debe ser mayor que cero")
    if expected_width < 1 or expected_height < 1:
        raise QueueError("Las dimensiones esperadas deben ser mayores que cero")
    if folder.is_symlink() or not folder.is_dir():
        raise QueueError(f"La salida {kind} no es un directorio regular: {folder}")
    pattern = re.compile(rf"^.+\.(\d{{4,}})\.{extension}$", re.IGNORECASE)
    numbered: dict[int, Path] = {}
    total_bytes = 0
    dimensions: tuple[int, int] | None = None
    files = []
    for path in sorted(folder.iterdir()):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(f"Interrumpido validando {folder}")
        if path.is_symlink() or not path.is_file():
            raise QueueError(f"Elemento no regular en salida: {path}")
        if path.suffix.lower() != f".{extension}":
            raise QueueError(f"Archivo inesperado en salida {kind}: {path}")
        files.append(path)
    for path in files:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(f"Interrumpido validando {folder}")
        match = pattern.match(path.name)
        if match is None:
            raise QueueError(f"Nombre {kind} no secuencial: {path.name}")
        frame = int(match.group(1))
        if frame in numbered:
            raise QueueError(f"Frame {kind} duplicado: {frame}")
        size = path.stat().st_size
        if size <= 0:
            raise QueueError(f"{kind} vacio: {path}")
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None:
            raise QueueError(f"{kind} ilegible: {path}")
        if image.dtype != dtype:
            raise QueueError(f"{kind} debe ser {np.dtype(dtype)}: {path}")
        if image.ndim != 3 or image.shape[2] != 3:
            raise QueueError(f"{kind} debe contener exactamente tres canales RGB sin alfa: {path}")
        height, width = image.shape[:2]
        if width <= 0 or height <= 0:
            raise QueueError(f"{kind} sin imagen util: {path}")
        if not (
            np.array_equal(image[:, :, 0], image[:, :, 1])
            and np.array_equal(image[:, :, 1], image[:, :, 2])
        ):
            raise QueueError(f"{kind} no es un matte RGB en escala de grises: {path}")
        if extension == "exr" and not (image.min() >= 0 and image.max() <= 1):
            raise QueueError(f"EXR con valores fuera de 0 a 1: {path}")
        if dimensions is None:
            dimensions = (width, height)
        elif dimensions != (width, height):
            raise QueueError(f"Dimensiones {kind} inconsistentes: {path}")
        numbered[frame] = path
        total_bytes += size
    if not numbered or dimensions is None or total_bytes <= 0:
        raise QueueError(f"La secuencia {kind} no contiene datos")
    expected_numbers = list(range(expected_frames))
    actual_numbers = sorted(numbered)
    if actual_numbers != expected_numbers:
        raise QueueError(
            f"Secuencia {kind} incompleta: esperados 0..{expected_frames - 1}, encontrados {actual_numbers}"
        )
    if dimensions != (expected_width, expected_height):
        raise QueueError(
            f"Dimensiones {kind} {dimensions[0]}x{dimensions[1]} distintas de las esperadas "
            f"{expected_width}x{expected_height}"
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
    """Valida las carpetas de un plano, una por salida, y que no haya nada mas."""
    if folder.is_symlink() or not folder.is_dir():
        raise QueueError(f"La salida no es un directorio regular: {folder}")
    found = {path.name for path in folder.iterdir()} - {"reporte.txt"}
    if not outputs or found != set(outputs):
        raise QueueError(
            f"Carpetas de salida inesperadas en {folder}: esperadas {sorted(outputs)}, encontradas {sorted(found)}"
        )
    total_bytes = sum(
        validate_sequence(
            folder / name, expected_frames, expected_width, expected_height, stop_event,
            "exr" if name == "exr" else "png",
        ).total_bytes
        for name in outputs
    )
    return SequenceReport(expected_frames, total_bytes, expected_width, expected_height)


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
    report_path = folder / "reporte.txt"
    if report_path.is_symlink() or not report_path.is_file() or report_path.stat().st_size <= 0:
        raise QueueError(f"Falta un reporte.txt regular y no vacio en {folder}")
    return report


def expected_output_folders(project: Project, objects: object) -> list[str]:
    """Carpetas que Sammie debe crear para los objetos de un plano."""
    ids = [item["id"] for item in objects] if isinstance(objects, list) else []
    folders = []
    for output in project.outputs:
        folders += [f"object_{i}" for i in ids] if output == "separate" else [output]
    return folders


def _fsync_tree(root: Path, stop_event: threading.Event | None = None) -> None:
    for path in root.rglob("*"):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(f"Interrumpido sincronizando {root}")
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
        raise QueueError(f"La salida final ya existe y no se sobrescribira: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _fsync_tree(source, stop_event)
    _fsync_directory(source)
    if stop_event is not None and stop_event.is_set():
        raise InterruptedRun(f"Interrumpido antes de promover {source}")
    try:
        os.replace(source, destination)
        _fsync_directory(destination.parent)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise QueueError(f"No se pudo promover {source} a {destination}: {exc}") from exc
    partial = destination.parent / f".{destination.name}.partial-{uuid.uuid4().hex}"
    try:
        partial.mkdir()
        for source_file in sorted(source.rglob("*")):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedRun(f"Interrumpido copiando {source}")
            destination_file = partial / source_file.relative_to(source)
            if source_file.is_dir() and not source_file.is_symlink():
                destination_file.mkdir()
                continue
            if source_file.is_symlink() or not source_file.is_file():
                raise QueueError(f"Elemento no regular durante promocion: {source_file}")
            with source_file.open("rb") as input_handle, destination_file.open("xb") as output_handle:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedRun(f"Interrumpido copiando {source_file}")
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
        raise QueueError(f"Fallo la promocion cross-filesystem a {destination}: {exc}") from exc


def _objects_text(objects: object) -> str:
    if not isinstance(objects, list):
        return "n/a"
    names = []
    for item in objects:
        if "label" in item:
            names.append(f"{item['label']} ({item['score']:.0%})")
        else:
            names.append(f"objeto {item['id']}")
    return ", ".join(names) or "ninguno"


def write_report(
    folder: Path,
    project: Project,
    project_hash: str,
    result: dict[str, object],
    report: SequenceReport,
) -> None:
    source = "puntos guardados" if result.get("source") == "points" else f"texto: {project.selection.get('text')}"
    settings = result.get("settings")
    settings_text = ", ".join(f"{key}={value}" for key, value in sorted(settings.items())) if isinstance(settings, dict) else "n/a"
    text = (
        "Reporte de cola Sammie\n"
        f"Entrada: {project.path}\n"
        f"SHA-256 entrada: {project_hash}\n"
        f"Seleccion por {source}\n"
        f"Objetos en el frame {result.get('selected_frame', 'n/a')}: {_objects_text(result.get('objects'))}\n"
        f"Ajustes: {settings_text}\n"
        f"Avisos: {'; '.join(result.get('warnings') or []) or 'ninguno'}\n"
        f"Tipo de salida: {TIPO_SALIDA}\n"
        f"Salidas: {', '.join(result.get('outputs') or [])}\n"
        f"Frames: {report.frame_count}\n"
        f"Dimensiones: {report.width}x{report.height}\n"
        f"Tamano total bytes: {report.total_bytes}\n"
        f"Finalizado UTC: {_now()}\n"
    )
    _atomic_write(folder / "reporte.txt", text.encode("utf-8"))


def write_preview_page(folder: Path, entries: list[dict[str, object]]) -> Path:
    """Pagina con la seleccion de cada plano; primero los que hay que mirar."""
    order = {"error": 0, "review": 1, "complete": 2}
    labels = {"error": "Error", "review": "Revisar", "complete": "Correcto"}
    cards = []
    for entry in sorted(entries, key=lambda e: (order[str(e["status"])], not e.get("warnings"), str(e["identifier"]))):
        status = str(entry["status"])
        notes = [str(text) for text in [entry.get("reason"), *(entry.get("warnings") or [])] if text]
        image = entry.get("image")
        label = "Con avisos" if status == "complete" and entry.get("warnings") else labels[status]
        source = "Puntos guardados" if entry.get("source") == "points" else f"Texto: {entry.get('text')}"
        cards.append(
            f'<article class="{status}">'
            + (f'<img src="{quote(str(image))}" alt="" loading="lazy">' if image else '<div class="empty">Sin imagen</div>')
            + f'<h2>{html.escape(str(entry["identifier"]))}</h2>'
            f'<p><b>{label}</b> · frame {html.escape(str(entry.get("selected_frame", "n/a")))} · '
            f'{html.escape(source)}</p><p>{html.escape(_objects_text(entry.get("objects")))}</p>'
            + "".join(f'<p class="note">{html.escape(note)}</p>' for note in notes)
            + "</article>"
        )
    pending = sum(entry["status"] != "complete" for entry in entries)
    warned = sum(entry["status"] == "complete" and bool(entry.get("warnings")) for entry in entries)
    page = f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Vista previa de la cola</title><style>
body{{margin:0;padding:24px;background:#16181c;color:#e8e8e8;font:15px/1.45 system-ui,sans-serif}}
main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:18px}}
article{{background:#22252b;border-radius:8px;overflow:hidden;border-top:4px solid #3fa66b}}
article.review{{border-color:#e0a030}}article.error{{border-color:#d9534f}}
img,.empty{{width:100%;aspect-ratio:16/9;object-fit:contain;background:#000;display:block}}
.empty{{display:grid;place-items:center;color:#999}}
h1{{font-size:22px;margin:0 0 4px}}h2{{font-size:15px;margin:12px 14px 4px;overflow-wrap:anywhere}}
article p{{margin:4px 14px}}article p:last-child{{margin-bottom:14px}}.note{{color:#f0c060}}
</style></head><body><h1>Vista previa de la cola</h1>
<p>{len(entries)} planos, {pending} por revisar o con error, {warned} con avisos. Generada {html.escape(_now())}.</p>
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
    skipped = sum(record.get("recovered") is True for _, record in records)
    frames_expected = sum(
        record.get("expected_frames", 0)
        for _, record in records
        if isinstance(record.get("expected_frames", 0), int)
        and not isinstance(record.get("expected_frames"), bool)
    )
    run_id = state.data["queue"].get("run_id")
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
        "output_type": TIPO_SALIDA,
        "outputs": config.outputs,
        "projects": projects,
    }
    _atomic_write(
        config.output_base / REPORT_JSON_NAME,
        (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    lines = [
        "# Resumen de cola de render",
        "",
        f"- Estado terminal: `{terminal_state}`",
        f"- Inicio UTC: `{report['started_at']}`",
        f"- Fin UTC: `{report['finished_at']}`",
        f"- Tiempo total de pared: `{_duration_text(report['wall_clock_seconds'])}`",
        f"- Tiempo acumulado de procesamiento: `{_duration_text(processing_seconds)}`",
        f"- Proyectos: {len(records)} descubiertos, {completed} completados, {skipped} recuperados, {review} por revisar, {failed} fallidos, {interrupted} interrumpidos",
        f"- Frames en esta ejecucion: {frames_processed_this_run} procesados, {frames_reused_this_run} reutilizados",
        f"- Frames disponibles validados actualmente: {frames_available_current} de {frames_expected} esperados",
        f"- Frames procesados historicamente: {report['frames_processed_historical_total']}",
        f"- Bytes generados: {total_bytes}",
        f"- FPS promedio: {fps:.6f}" if fps is not None else "- FPS promedio: n/a (sin frames procesados)",
        "",
        "## Proyectos",
        "",
        "| Proyecto | Estado | Procesados | Reutilizados | Disponibles | Bytes | Procesamiento | Avisos |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for project in projects:
        notes = [text for text in [project["error"], *project["warnings"]] if text]
        error = "; ".join(str(text) for text in notes).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{project['identifier']}` | `{project['status']}` | {project['frames_processed_this_run']} | {project['frames_reused_this_run']} | {project['frames_available_current']} | {project['bytes']} | {_duration_text(project['processing_seconds'])} | {error} |"
        )
    if terminal_message:
        lines.extend(["", f"**Mensaje terminal:** {terminal_message}"])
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
    ):
        self.config = config
        self.logger = logger
        self.stop_event = stop_event
        self.process_lock = ProcessLock(config.state_file)
        self.process_lock.acquire()
        try:
            self.state = StateStore(config.state_file)
        except Exception:
            self.process_lock.release()
            raise
        self.runner = SammieRunner(config, logger)
        self.staging_base = config.output_base / STAGING_DIR_NAME
        self.preview_base = config.output_base / PREVIEW_DIR_NAME
        self.discovered_ids: set[str] = set()

    def _check_interrupted(self, activity: str) -> None:
        if self.stop_event.is_set():
            raise InterruptedRun(f"Interrumpido durante {activity}")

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
                "No se pudo escribir el informe agregado estado=%s; se conserva la excepcion original",
                terminal_state,
            )

    def _preview_path(self, project: Project) -> Path:
        return self.preview_base / f"{project.identifier}.jpg"

    def _job(self, project: Project, session_dir: Path) -> dict[str, object]:
        return {
            "input": str(project.path),
            "session_dir": str(session_dir),
            "selection": project.selection,
            "settings": project.settings,
        }

    def _check_jobs(self, projects: list[Project]) -> None:
        """Detecta al empezar los errores de configuracion que harian fallar los planos."""
        checked = set()
        for project in projects:
            key = (project.is_project, project.fingerprint())
            if key in checked:
                continue
            checked.add(key)
            self._check_interrupted("comprobacion de la configuracion")
            job = self._job(project, self.staging_base / f"check-{uuid.uuid4().hex}")
            reason = self.runner.check({**job, "detect_only": True})
            if reason is not None:
                raise ConfigError(f"Configuracion no valida para {project.identifier}: {reason}")

    def _clean_staging(self) -> None:
        """El lock garantiza que nadie mas usa esta carpeta."""
        self.staging_base.mkdir(parents=True, exist_ok=True)
        for path in self.staging_base.iterdir():
            self.logger.warning("Limpiando staging interrumpido: %s", path)
            self._safe_cleanup(path)

    def _safe_cleanup(self, path: Path) -> None:
        resolved = path.resolve(strict=False)
        if resolved == self.staging_base or self.staging_base not in resolved.parents:
            raise QueueError(f"Intento de limpieza fuera de staging: {path}")
        if path.exists():
            shutil.rmtree(path)

    def _cleanup_attempt(self, path: Path) -> None:
        try:
            self._safe_cleanup(path)
        except (OSError, QueueError) as exc:
            self.logger.warning("No se pudo limpiar staging de intento %s: %s", path, exc)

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
            return "review" if current and record.get("status") == "review" else "process"
        if not current or expected_frames < 1 or expected_width < 1 or expected_height < 1:
            self.state.update(
                project,
                status="failed",
                error=(
                    f"Ya hay una salida de otra version o con otros ajustes en {project.output_dir}; "
                    "muevala o borrela para volver a renderizar"
                ),
                finished_at=_now(),
            )
            return "failed"
        try:
            validate_completed_output(
                project.output_dir,
                record.get("expected_outputs") or [],
                expected_frames,
                expected_width,
                expected_height,
                self.stop_event,
            )
        except InterruptedRun:
            raise
        except QueueError as exc:
            self.state.update(
                project,
                status="failed",
                error=f"Salida final invalida y no se sobrescribira: {exc}",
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
        self.logger.info("Proyecto=%s intento=%d", project.identifier, attempt)
        try:
            self._check_interrupted("inicio de proyecto")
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
            }, self.stop_event)
            status = result.get("status")
            self.state.update(
                project, warnings=result.get("warnings") or [], objects=result.get("objects")
            )
            if status == "review":
                raise ReviewNeeded(f"{result.get('reason')}. Imagen: {preview}")
            if status != "complete":
                raise QueueError(f"Sammie: {result.get('reason') or status}")
            total_frames, width, height = (
                result.get(key) for key in ("total_frames", "width", "height")
            )
            if not all(
                isinstance(value, int) and not isinstance(value, bool) and value > 0
                for value in (total_frames, width, height)
            ):
                raise QueueError("Sammie no devolvio total_frames, width y height positivos")
            if result.get("frames_written") != total_frames:
                raise QueueError(
                    f"Sammie reporto {result.get('frames_written')} frames, se esperaban {total_frames}"
                )
            outputs = expected_output_folders(project, result.get("objects"))
            self.state.update(
                project,
                expected_outputs=outputs,
                expected_frames=total_frames,
                expected_width=width,
                expected_height=height,
            )
            self._check_interrupted("exportacion")
            report = validate_outputs(
                export_folder, outputs, total_frames, width, height, self.stop_event
            )
            current_hash = hash_file(project.path, self.stop_event)
            if current_hash != project_hash:
                raise QueueError(f"La entrada cambio durante el procesamiento: {project.path}")
            write_report(export_folder, project, project_hash, result, report)
            self._check_interrupted("reporte")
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
            self._cleanup_attempt(attempt_root)
            self._check_interrupted("confirmacion final")
            self.state.update(
                project,
                status="completed",
                error=None,
                finished_at=_now(),
                output_dir=str(project.output_dir),
                frame_count=report.frame_count,
                total_bytes=report.total_bytes,
                recovered=False,
                staging_dir=None,
                frames_processed_this_run=report.frame_count,
                frames_reused_this_run=0,
                last_run_id=self.state.data["queue"].get("run_id"),
            )
            self.logger.info(
                "Completado proyecto=%s frames=%d bytes=%d salida=%s",
                project.identifier,
                report.frame_count,
                report.total_bytes,
                project.output_dir,
            )
        except InterruptedRun:
            self.state.update(
                project,
                status="interrupted",
                error="Interrumpido por senal",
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
            if review:
                raise
            raise QueueError(str(exc)) from exc
        finally:
            if attempt_root.exists():
                self._cleanup_attempt(attempt_root)

    def run(self) -> RunSummary:
        self.state.begin_queue()
        try:
            summary = self._run_locked()
            terminal_state = "failed" if summary.failed else "review" if summary.review else "complete"
            messages = {"failed": "Uno o mas planos fallaron", "review": "Hay planos por revisar"}
            report = write_queue_reports(
                self.config,
                self.state,
                self.discovered_ids,
                terminal_state,
                messages.get(terminal_state),
            )
            self.logger.info(
                "Informe agregado estado=%s frames=%d bytes=%d fps=%s tiempo_pared=%.3fs archivo=%s",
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
        except QueueError as exc:
            self._write_reports_safely("failed", str(exc))
            raise
        finally:
            self.process_lock.release()

    def preview(self) -> tuple[Path, int]:
        """Solo selecciona, sin renderizar ni tocar el estado. Devuelve la pagina y los planos por mirar."""
        try:
            self._clean_staging()
            projects = discover_projects(self.config)
            self._check_jobs(projects)
            entries = []
            for index, project in enumerate(projects, start=1):
                self._check_interrupted("vista previa")
                self.logger.info("Vista previa %d/%d: %s", index, len(projects), project.identifier)
                image = self._preview_path(project)
                image.parent.mkdir(parents=True, exist_ok=True)
                image.unlink(missing_ok=True)
                session = self.staging_base / uuid.uuid4().hex
                try:
                    result = self.runner.run({
                        **self._job(project, session), "detect_only": True, "preview_path": str(image),
                    }, self.stop_event)
                except InterruptedRun:
                    raise
                except QueueError as exc:
                    result = {"status": "error", "reason": str(exc)}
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
                    "text": project.selection.get("text"),
                    "image": image.relative_to(self.preview_base) if image.exists() else None,
                })
                # Tras cada plano, para poder mirarla mientras avanza
                write_preview_page(self.preview_base, entries)
            page = write_preview_page(self.preview_base, entries)
            return page, sum(entry["status"] != "complete" for entry in entries)
        finally:
            self.process_lock.release()

    def _run_locked(self) -> RunSummary:
        self._clean_staging()
        projects = discover_projects(self.config)
        self.discovered_ids = {project.identifier for project in projects}
        self.logger.info("Escaneo completado: %d planos", len(projects))
        if not projects:
            self.logger.warning("No se encontraron videos ni proyectos .sammie")
            return RunSummary(0, 0, 0, 0)
        self._check_jobs(projects)

        pending: list[tuple[Project, str]] = []
        skipped = 0
        failed = 0
        review = 0
        for project in projects:
            project_hash = hash_file(project.path, self.stop_event)
            record = self.state.prepare(project, project_hash)
            outcome = self._recover_or_skip(project, record, project_hash)
            if outcome == "process":
                pending.append((project, project_hash))
            elif outcome == "skipped":
                skipped += 1
                self.logger.info("Omitido proyecto ya validado=%s", project.identifier)
            elif outcome == "review":
                review += 1
                self.logger.warning("Sigue por revisar=%s: %s", project.identifier, record.get("error"))
            else:
                failed += 1
                self.logger.error("Salida existente impide procesar=%s", project.identifier)
        if not pending:
            return RunSummary(len(projects), 0, skipped, failed, review)

        completed = 0
        for project, project_hash in pending:
            total_attempts = self.config.job_retries + 1
            for attempt_index in range(total_attempts):
                self._check_interrupted("cola")
                try:
                    self._process_once(project, project_hash)
                    completed += 1
                    break
                except InterruptedRun:
                    raise
                except ReviewNeeded as exc:
                    self.logger.warning("Por revisar=%s: %s", project.identifier, exc)
                    review += 1
                    break
                except QueueError as exc:
                    self.logger.error(
                        "Fallo proyecto=%s intento=%d/%d: %s",
                        project.identifier,
                        attempt_index + 1,
                        total_attempts,
                        exc,
                    )
                    if attempt_index + 1 < total_attempts:
                        self.stop_event.wait(min(2 ** attempt_index, 30))
            else:
                failed += 1
        self._check_interrupted("cierre de cola")
        return RunSummary(len(projects), completed, skipped, failed, review)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("config.yaml"),
        help="Ruta al YAML de configuracion",
    )
    parser.add_argument(
        "--modelo", choices=sorted(MODELOS_MATTING),
        help="Usa este modelo de matting en todos los planos, tambien en los .sammie",
    )
    parser.add_argument(
        "--preview", action="store_true",
        help="Solo hace la seleccion de cada plano y crea una pagina para revisarla, sin renderizar",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config, args.modelo)
        logger = configure_logging(config.log_file)
    except (ConfigError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    stop_event = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        del frame
        logger.warning("Recibida senal %s; solicitando parada ordenada", signum)
        stop_event.set()

    previous_sigint = signal.signal(signal.SIGINT, request_stop)
    previous_sigterm = signal.signal(signal.SIGTERM, request_stop)
    try:
        batch = BatchQueue(config, logger, stop_event)
        if args.preview:
            page, pending = batch.preview()
            logger.info("Vista previa lista, %d planos por mirar: %s", pending, page)
            return 3 if pending else 0
        summary = batch.run()
        logger.info(
            "Resumen descubiertos=%d completados=%d omitidos=%d por_revisar=%d fallidos=%d",
            summary.discovered,
            summary.completed,
            summary.skipped,
            summary.review,
            summary.failed,
        )
        return 1 if summary.failed else 3 if summary.review else 0
    except InterruptedRun as exc:
        logger.warning("Cola interrumpida: %s", exc)
        return 130
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2
    except QueueError as exc:
        logger.error("Cola abortada: %s", exc)
        return 1
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    raise SystemExit(main())
