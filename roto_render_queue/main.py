#!/usr/bin/env python3
"""Cola serial reanudable para el servidor headless de Samosa."""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
import requests
import yaml


MODELOS_MATTING = {"VideoMaMa", "MatAnyone", "MatAnyone2"}
TIPO_SALIDA_CONFIG = "matting-matte"
TIPO_SALIDA_API = "Matting-Matte"
FORMATO_SALIDA = "png"
ESTADOS_TERMINALES = {"complete", "failed", "cancelled"}
CONNECT_TIMEOUT = 3.0
REQUEST_TIMEOUT = 30.0
PROJECT_LOAD_TIMEOUT = 1800.0
CANCEL_TIMEOUT = 15.0
SHUTDOWN_TIMEOUT = 10.0
KILL_TIMEOUT = 5.0
STATE_SCHEMA_VERSION = 2


class QueueError(RuntimeError):
    """Error operativo esperado de la cola."""


class ConfigError(QueueError):
    """Configuracion invalida."""


class InterruptedRun(QueueError):
    """Interrupcion solicitada por el usuario o el sistema."""


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int
    executable: Path
    sammie_root: Path
    python: Path


@dataclass(frozen=True)
class QueueConfig:
    base_dir: Path
    output_base: Path
    matting_model: str
    output_type: str
    output_format: str
    server: ServerConfig
    server_wait: float
    job_retries: int
    progress_wait: float
    state_file: Path
    log_file: Path

    def fingerprint(self) -> str:
        payload = {
            "directorio_base": str(self.base_dir),
            "directorio_salida_base": str(self.output_base),
            "modelo_matting": self.matting_model,
            "tipo_salida": self.output_type,
            "formato_salida": self.output_format,
            "servidor_samosa": {
                "host": self.server.host,
                "puerto": self.server.port,
                "ruta_ejecutable": str(self.server.executable),
                "ruta_sammie_instalacion": str(self.server.sammie_root),
                "interprete": str(self.server.python),
                "sha256_backend": hash_file(self.server.executable),
            },
            "tiempo_espera_servidor": self.server_wait,
            "reintentos_trabajo": self.job_retries,
            "tiempo_espera_progreso": self.progress_wait,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Project:
    identifier: str
    path: Path
    output_dir: Path


@dataclass(frozen=True)
class PngReport:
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


def _require_exact_keys(mapping: dict[str, object], expected: set[str], name: str) -> None:
    missing = sorted(expected - set(mapping))
    unknown = sorted(set(mapping) - expected)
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
    expected = {
        "directorio_base", "directorio_salida_base", "modelo_matting",
        "tipo_salida", "formato_salida", "servidor_samosa",
        "tiempo_espera_servidor", "reintentos_trabajo",
        "tiempo_espera_progreso", "archivo_estado", "archivo_log",
    }
    _require_exact_keys(data, expected, "configuracion")
    server_data = _mapping(data["servidor_samosa"], "servidor_samosa")
    _require_exact_keys(
        server_data,
        {"host", "puerto", "ruta_ejecutable", "ruta_sammie_instalacion"},
        "servidor_samosa",
    )

    base_dir = _absolute_path(data, "directorio_base")
    output_base = _absolute_path(data, "directorio_salida_base")
    if not base_dir.is_dir():
        raise ConfigError(f"directorio_base no existe o no es directorio: {base_dir}")
    if _paths_overlap(base_dir, output_base):
        raise ConfigError("directorio_base y directorio_salida_base no pueden solaparse")

    model = model_override or _string(data, "modelo_matting")
    if model not in MODELOS_MATTING:
        raise ConfigError(f"modelo_matting no admitido: {model}")
    output_type = _string(data, "tipo_salida")
    output_format = _string(data, "formato_salida")
    if output_type != TIPO_SALIDA_CONFIG:
        raise ConfigError(f"tipo_salida debe ser {TIPO_SALIDA_CONFIG}")
    if output_format != FORMATO_SALIDA:
        raise ConfigError(f"formato_salida debe ser {FORMATO_SALIDA}")

    host = _string(server_data, "host")
    if host != "127.0.0.1":
        raise ConfigError("servidor_samosa.host debe ser exactamente 127.0.0.1")
    port = _integer(server_data, "puerto", allow_zero=False)
    if port > 65535:
        raise ConfigError("servidor_samosa.puerto debe estar entre 1 y 65535")
    executable = _absolute_path(server_data, "ruta_ejecutable")
    sammie_root = _absolute_path(server_data, "ruta_sammie_instalacion")
    python = sammie_root / "venv" / "bin" / "python"
    if not executable.is_file():
        raise ConfigError(f"ruta_ejecutable no existe: {executable}")
    if not sammie_root.is_dir():
        raise ConfigError(f"ruta_sammie_instalacion no existe: {sammie_root}")
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ConfigError(f"No existe un interprete ejecutable en {python}")

    config_dir = path.parent
    state_file = _config_relative_path(data, "archivo_estado", config_dir)
    log_file = _config_relative_path(data, "archivo_log", config_dir)
    if state_file == log_file:
        raise ConfigError("archivo_estado y archivo_log deben ser distintos")
    return QueueConfig(
        base_dir=base_dir,
        output_base=output_base,
        matting_model=model,
        output_type=output_type,
        output_format=output_format,
        server=ServerConfig(host, port, executable, sammie_root, python),
        server_wait=_number(data, "tiempo_espera_servidor", allow_zero=False),
        job_retries=_integer(data, "reintentos_trabajo", allow_zero=True),
        progress_wait=_number(data, "tiempo_espera_progreso", allow_zero=False),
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


def discover_projects(config: QueueConfig) -> list[Project]:
    projects = []
    outputs: dict[Path, str] = {}
    for candidate in config.base_dir.rglob("*.sammie"):
        if candidate.is_symlink():
            raise QueueError(f"No se admiten proyectos symlink: {candidate}")
        if not candidate.is_file():
            continue
        resolved = candidate.resolve(strict=True)
        try:
            relative = resolved.relative_to(config.base_dir)
        except ValueError as exc:
            raise QueueError(f"Proyecto fuera de directorio_base: {candidate}") from exc
        relative_output = Path(relative.stem) if relative.parent == Path(".") else relative.parent
        output_dir = config.output_base / relative_output
        identifier = relative.as_posix()
        collision = outputs.get(output_dir)
        if collision is not None:
            raise QueueError(
                f"Dos proyectos producirian la misma salida {output_dir}: {collision}, {identifier}"
            )
        outputs[output_dir] = identifier
        projects.append(Project(identifier, resolved, output_dir))
    return sorted(projects, key=lambda project: project.identifier)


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
    def __init__(self, path: Path, config_hash: str):
        self.path = path
        self.config_hash = config_hash
        self.data: dict[str, object] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "config_hash": config_hash,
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
                if loaded_version == 1:
                    raise QueueError(
                        f"El estado EXR v1 {path} no es compatible con la cola PNG v2; "
                        "archive el archivo de estado y vuelva a ejecutar"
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
        self.data["config_hash"] = config_hash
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
            or existing.get("config_hash") != self.config_hash
        ):
            existing = {
                "status": "pending",
                "attempts": 0,
                "project_path": str(project.path),
                "project_hash": project_hash,
                "config_hash": self.config_hash,
                "output_dir": str(project.output_dir),
                "expected_frames": None,
                "expected_width": None,
                "expected_height": None,
                "error": None,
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


class SamosaClient:
    def __init__(self, config: QueueConfig):
        self.config = config
        url_host = f"[{config.server.host}]" if ":" in config.server.host else config.server.host
        self.base_url = f"http://{url_host}:{config.server.port}"
        self.session = requests.Session()
        self.session.trust_env = False

    def request(
        self,
        method: str,
        endpoint: str,
        *,
        payload: dict[str, object] | None = None,
        params: dict[str, object] | None = None,
        timeout: float | tuple[float, float] = (CONNECT_TIMEOUT, REQUEST_TIMEOUT),
    ) -> dict[str, object]:
        try:
            response = self.session.request(
                method,
                self.base_url + endpoint,
                json=payload,
                params=params,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise QueueError(f"Fallo HTTP {method} {endpoint}: {exc}") from exc
        try:
            body = response.json()
        except requests.JSONDecodeError as exc:
            raise QueueError(
                f"Respuesta no JSON de {method} {endpoint}: HTTP {response.status_code}"
            ) from exc
        if not isinstance(body, dict):
            raise QueueError(f"Respuesta invalida de {method} {endpoint}")
        if not response.ok:
            detail = body.get("error", response.reason)
            raise QueueError(f"{method} {endpoint} devolvio HTTP {response.status_code}: {detail}")
        return body

    def start_job(self, endpoint: str, payload: dict[str, object] | None = None) -> str:
        body = self.request("POST", endpoint, payload=payload or {})
        job_id = body.get("id")
        if not isinstance(job_id, str) or not job_id:
            raise QueueError(f"{endpoint} no devolvio un job id")
        return job_id

    def wait_job(
        self,
        job_id: str,
        stop_event: threading.Event,
        logger: logging.Logger,
    ) -> dict[str, object]:
        last_progress: tuple[object, object] | None = None
        while True:
            if stop_event.is_set():
                try:
                    self.request("POST", "/api/job/cancel", payload={"id": job_id})
                except QueueError as exc:
                    logger.warning("No se pudo cancelar job=%s: %s", job_id, exc)
                deadline = time.monotonic() + CANCEL_TIMEOUT
                while time.monotonic() < deadline:
                    try:
                        body = self.request("GET", "/api/job", params={"id": job_id})
                    except QueueError:
                        break
                    if body.get("status") in ESTADOS_TERMINALES:
                        break
                    time.sleep(min(self.config.progress_wait, 0.5))
                raise InterruptedRun(f"Interrumpido durante job={job_id}")
            body = self.request("GET", "/api/job", params={"id": job_id})
            status = body.get("status")
            progress = (body.get("progress"), body.get("message"))
            if progress != last_progress:
                logger.info(
                    "job=%s estado=%s progreso=%s mensaje=%s",
                    job_id,
                    status,
                    progress[0],
                    progress[1],
                )
                last_progress = progress
            if status == "complete":
                return body
            if status in {"failed", "cancelled"}:
                raise QueueError(f"job={job_id} termino {status}: {body.get('error') or body.get('message')}")
            if status not in {"queued", "running"}:
                raise QueueError(f"job={job_id} devolvio estado desconocido: {status}")
            stop_event.wait(self.config.progress_wait)


class SamosaProcess:
    def __init__(self, config: QueueConfig, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.client = SamosaClient(config)
        self.process: subprocess.Popen[bytes] | None = None
        self.session_root: Path | None = None
        self.server_log_handle = None

    def _port_open(self) -> bool:
        try:
            with socket.create_connection(
                (self.config.server.host, self.config.server.port), timeout=CONNECT_TIMEOUT
            ):
                return True
        except OSError:
            return False

    def start(self, stop_event: threading.Event | None = None) -> None:
        if self.process is not None:
            raise QueueError("El proceso Samosa ya esta iniciado")
        if self._port_open():
            identity = "servicio desconocido"
            try:
                health = self.client.request("GET", "/health", timeout=CONNECT_TIMEOUT)
                identity = f"service={health.get('service')} repo={health.get('repo')}"
            except QueueError as exc:
                self.logger.debug("El ocupante del puerto no expone /health: %s", exc)
            raise QueueError(
                f"El puerto {self.config.server.host}:{self.config.server.port} ya esta ocupado ({identity}); no se tocara"
            )

        self.session_root = (
            self.config.state_file.parent
            / f".samosa-session-{os.getpid()}-{uuid.uuid4().hex}"
        )
        self.session_root.mkdir(parents=True, exist_ok=False)
        server_log = self.config.log_file.with_name(
            f"{self.config.log_file.stem}.samosa{self.config.log_file.suffix or '.log'}"
        )
        server_log.parent.mkdir(parents=True, exist_ok=True)
        self.server_log_handle = server_log.open("ab", buffering=0)
        token = f"batch-{os.getpid()}-{uuid.uuid4().hex}"
        environment = os.environ.copy()
        environment["SAMMIE_REPO"] = str(self.config.server.sammie_root)
        environment["SAMOSA_SESSION_ROOT"] = str(self.session_root)
        command = [
            str(self.config.server.python),
            str(self.config.server.executable),
            "--repo", str(self.config.server.sammie_root),
            "--host", self.config.server.host,
            "--port", str(self.config.server.port),
            "--parent-pid", str(os.getpid()),
            "--client-token", token,
        ]
        self.logger.info("Iniciando Samosa con repo=%s", self.config.server.sammie_root)
        try:
            self.process = subprocess.Popen(
                command,
                cwd=self.config.server.executable.parent,
                env=environment,
                stdout=self.server_log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            self.stop()
            raise QueueError(f"No se pudo iniciar Samosa: {exc}") from exc
        deadline = time.monotonic() + self.config.server_wait
        last_error = "sin respuesta"
        expected_hash = hash_file(self.config.server.executable)
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                self.stop()
                raise InterruptedRun("Interrumpido esperando el arranque de Samosa")
            return_code = self.process.poll()
            if return_code is not None:
                self.stop()
                raise QueueError(f"Samosa termino durante el arranque con codigo {return_code}")
            try:
                health = self.client.request("GET", "/health", timeout=CONNECT_TIMEOUT)
                actual_repo = health.get("repo")
                if health.get("service") != "samosa-ae":
                    raise QueueError(f"Identidad de servicio inesperada: {health.get('service')}")
                if not isinstance(actual_repo, str) or Path(actual_repo).resolve() != self.config.server.sammie_root:
                    raise QueueError(f"Samosa usa un repo inesperado: {actual_repo}")
                if health.get("backend_sha256") != expected_hash:
                    raise QueueError("El hash del backend activo no coincide con ruta_ejecutable")
                if health.get("mock") is not False:
                    raise QueueError("El servidor de produccion no puede estar en modo mock")
                if health.get("cuda") is not True:
                    raise QueueError("Samosa no detecta CUDA")
                self.logger.info(
                    "Samosa listo pid=%s device=%s backend_sha256=%s",
                    self.process.pid,
                    health.get("device"),
                    expected_hash,
                )
                return
            except QueueError as exc:
                last_error = str(exc)
                if stop_event is None:
                    time.sleep(0.2)
                elif stop_event.wait(0.2):
                    self.stop()
                    raise InterruptedRun("Interrumpido esperando el arranque de Samosa")
        self.stop()
        raise QueueError(f"Samosa no quedo listo en {self.config.server_wait}s: {last_error}")

    def stop(self) -> None:
        process = self.process
        if process is not None and process.poll() is None:
            try:
                self.client.request("POST", "/shutdown", payload={}, timeout=CONNECT_TIMEOUT)
            except QueueError as exc:
                self.logger.warning("Apagado HTTP de Samosa fallo: %s", exc)
            try:
                process.wait(timeout=SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.logger.warning("Samosa no termino; enviando SIGTERM al grupo pid=%s", process.pid)
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    self.logger.info("Samosa ya habia terminado antes de SIGTERM")
                try:
                    process.wait(timeout=KILL_TIMEOUT)
                except subprocess.TimeoutExpired:
                    self.logger.error("Samosa no termino; enviando SIGKILL al grupo pid=%s", process.pid)
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        self.logger.info("Samosa ya habia terminado antes de SIGKILL")
                    try:
                        process.wait(timeout=KILL_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        self.logger.critical(
                            "Samosa sigue vivo despues de SIGKILL pid=%s; se conserva su session root",
                            process.pid,
                        )
        process_alive = process is not None and process.poll() is None
        self.process = process if process_alive else None
        if self.server_log_handle is not None:
            self.server_log_handle.close()
            self.server_log_handle = None
        if self.session_root is not None and self.session_root.exists():
            if process_alive:
                self.logger.error(
                    "No se limpia session root mientras Samosa sigue vivo: %s", self.session_root
                )
            else:
                try:
                    shutil.rmtree(self.session_root)
                except OSError as exc:
                    self.logger.warning("No se pudo limpiar session root %s: %s", self.session_root, exc)
        if not process_alive:
            self.session_root = None

    def restart(self, stop_event: threading.Event | None = None) -> None:
        self.logger.info("Reiniciando Samosa para aislar el siguiente intento")
        self.stop()
        self.start(stop_event)


def validate_png_sequence(
    folder: Path,
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
) -> PngReport:
    if expected_frames < 1:
        raise QueueError("expected_frames debe ser mayor que cero")
    if expected_width < 1 or expected_height < 1:
        raise QueueError("Las dimensiones esperadas deben ser mayores que cero")
    if folder.is_symlink() or not folder.is_dir():
        raise QueueError(f"La salida PNG no es un directorio regular: {folder}")
    pattern = re.compile(r"^.+\.(\d{4,})\.png$", re.IGNORECASE)
    numbered: dict[int, Path] = {}
    total_bytes = 0
    dimensions: tuple[int, int] | None = None
    png_files = []
    for path in sorted(folder.iterdir()):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(f"Interrumpido validando {folder}")
        if path.is_symlink() or not path.is_file():
            raise QueueError(f"Elemento no regular en salida: {path}")
        if path.name == "reporte.txt":
            continue
        if path.suffix.lower() != ".png":
            raise QueueError(f"Archivo inesperado en salida PNG: {path}")
        png_files.append(path)
    for path in png_files:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(f"Interrumpido validando {folder}")
        match = pattern.match(path.name)
        if match is None:
            raise QueueError(f"Nombre PNG no secuencial: {path.name}")
        frame = int(match.group(1))
        if frame in numbered:
            raise QueueError(f"Frame PNG duplicado: {frame}")
        size = path.stat().st_size
        if size <= 0:
            raise QueueError(f"PNG vacio: {path}")
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None:
            raise QueueError(f"PNG ilegible: {path}")
        if image.dtype != np.uint8:
            raise QueueError(f"PNG debe ser uint8: {path}")
        if image.ndim != 3 or image.shape[2] != 3:
            raise QueueError(f"PNG debe contener exactamente tres canales RGB sin alfa: {path}")
        height, width = image.shape[:2]
        if width <= 0 or height <= 0:
            raise QueueError(f"PNG sin imagen util: {path}")
        if not (
            np.array_equal(image[:, :, 0], image[:, :, 1])
            and np.array_equal(image[:, :, 1], image[:, :, 2])
        ):
            raise QueueError(f"PNG no es un matte RGB en escala de grises: {path}")
        if dimensions is None:
            dimensions = (width, height)
        elif dimensions != (width, height):
            raise QueueError(f"Dimensiones PNG inconsistentes: {path}")
        numbered[frame] = path
        total_bytes += size
    if not numbered or dimensions is None or total_bytes <= 0:
        raise QueueError("La secuencia PNG no contiene datos")
    expected_numbers = list(range(expected_frames))
    actual_numbers = sorted(numbered)
    if actual_numbers != expected_numbers:
        raise QueueError(
            f"Secuencia PNG incompleta: esperados 0..{expected_frames - 1}, encontrados {actual_numbers}"
        )
    if dimensions != (expected_width, expected_height):
        raise QueueError(
            f"Dimensiones PNG {dimensions[0]}x{dimensions[1]} distintas de las esperadas "
            f"{expected_width}x{expected_height}"
        )
    return PngReport(expected_frames, total_bytes, dimensions[0], dimensions[1])


def validate_completed_output(
    folder: Path,
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    stop_event: threading.Event | None = None,
) -> PngReport:
    report = validate_png_sequence(
        folder, expected_frames, expected_width, expected_height, stop_event
    )
    report_path = folder / "reporte.txt"
    if report_path.is_symlink() or not report_path.is_file() or report_path.stat().st_size <= 0:
        raise QueueError(f"Falta un reporte.txt regular y no vacio en {folder}")
    return report


def _fsync_tree(root: Path, stop_event: threading.Event | None = None) -> None:
    for path in root.rglob("*"):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedRun(f"Interrumpido sincronizando {root}")
        if path.is_file() and not path.is_symlink():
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
        for source_file in sorted(source.iterdir()):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedRun(f"Interrumpido copiando {source}")
            if source_file.is_symlink() or not source_file.is_file():
                raise QueueError(f"Elemento no regular durante promocion: {source_file}")
            destination_file = partial / source_file.name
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
        validate_png_sequence(
            partial, expected_frames, expected_width, expected_height, stop_event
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


def write_report(
    folder: Path,
    project: Project,
    project_hash: str,
    config: QueueConfig,
    report: PngReport,
) -> None:
    text = (
        "Reporte de cola Sammie\n"
        f"Proyecto: {project.path}\n"
        f"SHA-256 proyecto: {project_hash}\n"
        f"Modelo matting: {config.matting_model}\n"
        f"Tipo de salida: {TIPO_SALIDA_API}\n"
        f"Formato: {config.output_format}\n"
        f"Frames PNG: {report.frame_count}\n"
        f"Dimensiones: {report.width}x{report.height}\n"
        f"Tamano total bytes: {report.total_bytes}\n"
        f"Finalizado UTC: {_now()}\n"
    )
    _atomic_write(folder / "reporte.txt", text.encode("utf-8"))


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
        }
        for identifier, record in sorted(records)
    ]
    report: dict[str, object] = {
        "schema_version": 1,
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
        "frames_expected": frames_expected,
        "frames_processed_this_run": frames_processed_this_run,
        "frames_reused_this_run": frames_reused_this_run,
        "frames_available_current": frames_available_current,
        "frames_processed_historical_total": queue.get("historical_frames_processed", 0),
        "total_bytes": total_bytes,
        "average_fps": fps,
        "model": config.matting_model,
        "output_type": TIPO_SALIDA_API,
        "output_format": config.output_format,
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
        f"- Proyectos: {len(records)} descubiertos, {completed} completados, {skipped} recuperados, {failed} fallidos, {interrupted} interrumpidos",
        f"- Frames en esta ejecucion: {frames_processed_this_run} procesados, {frames_reused_this_run} reutilizados",
        f"- Frames disponibles validados actualmente: {frames_available_current} de {frames_expected} esperados",
        f"- Frames procesados historicamente: {report['frames_processed_historical_total']}",
        f"- Bytes generados: {total_bytes}",
        f"- FPS promedio: {fps:.6f}" if fps is not None else "- FPS promedio: n/a (sin frames procesados)",
        "",
        "## Proyectos",
        "",
        "| Proyecto | Estado | Procesados | Reutilizados | Disponibles | Bytes | Procesamiento | Error |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for project in projects:
        error = str(project["error"] or "").replace("|", "\\|").replace("\n", " ")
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
        self.config_hash = config.fingerprint()
        self.process_lock = ProcessLock(config.state_file)
        self.process_lock.acquire()
        try:
            self.state = StateStore(config.state_file, self.config_hash)
        except Exception:
            self.process_lock.release()
            raise
        self.server = SamosaProcess(config, logger)
        self.staging_base = config.output_base / ".staging"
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

    def _load_project_interruptibly(self, project: Project) -> dict[str, object]:
        client = SamosaClient(self.config)
        result: list[dict[str, object]] = []
        errors: list[Exception] = []

        def load() -> None:
            try:
                result.append(client.request(
                    "POST",
                    "/api/project/load",
                    payload={"path": str(project.path)},
                    timeout=(CONNECT_TIMEOUT, PROJECT_LOAD_TIMEOUT),
                ))
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(
            target=load,
            name="sammie-project-load",
            daemon=True,
        )
        thread.start()
        while thread.is_alive():
            if self.stop_event.wait(0.1):
                client.session.close()
                raise InterruptedRun(f"Interrumpido cargando {project.identifier}")
        thread.join()
        client.session.close()
        if errors:
            error = errors[0]
            if isinstance(error, QueueError):
                raise error
            raise QueueError(f"Fallo inesperado cargando {project.identifier}: {error}") from error
        if len(result) != 1:
            raise QueueError(f"La carga no devolvio resultado para {project.identifier}")
        return result[0]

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
            and record.get("config_hash") == self.config_hash
        )
        if not project.output_dir.exists():
            return "process"
        if not current or expected_frames < 1 or expected_width < 1 or expected_height < 1:
            self.state.update(
                project,
                status="failed",
                error=f"Salida existente no reconciliable: {project.output_dir}",
                finished_at=_now(),
            )
            return "failed"
        try:
            validate_completed_output(
                project.output_dir,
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

    def _run_job(self, endpoint: str, payload: dict[str, object] | None = None) -> dict[str, object]:
        job_id = self.server.client.start_job(endpoint, payload)
        self.logger.info("Iniciado endpoint=%s job=%s", endpoint, job_id)
        return self.server.client.wait_job(job_id, self.stop_event, self.logger)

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
            loaded = self._load_project_interruptibly(project)
            self._check_interrupted("carga de proyecto")
            total_frames = loaded.get("total_frames")
            width = loaded.get("width")
            height = loaded.get("height")
            points = loaded.get("points")
            if (
                not isinstance(total_frames, int)
                or isinstance(total_frames, bool)
                or total_frames < 1
            ):
                raise QueueError("/api/project/load no devolvio total_frames positivo")
            if (
                not isinstance(width, int)
                or isinstance(width, bool)
                or width < 1
                or not isinstance(height, int)
                or isinstance(height, bool)
                or height < 1
            ):
                raise QueueError("/api/project/load no devolvio dimensiones positivas")
            if not isinstance(points, list) or not points:
                raise QueueError("El proyecto no contiene puntos de seleccion")
            project_settings = loaded.get("settings")
            if not isinstance(project_settings, dict) or project_settings.get("sam_model") not in {
                "Base", "Large", "Efficient"
            }:
                raise QueueError("El proyecto no contiene un sam_model admitido")
            self.state.update(
                project,
                expected_frames=total_frames,
                expected_width=width,
                expected_height=height,
            )
            settings_state = self.server.client.request(
                "POST", "/api/settings", payload={"matany_model": self.config.matting_model}
            )
            effective_settings = settings_state.get("settings")
            if (
                not isinstance(effective_settings, dict)
                or effective_settings.get("matany_model") != self.config.matting_model
            ):
                raise QueueError("Samosa no confirmo el modelo de matting solicitado")
            self._check_interrupted("configuracion de matting")
            self._run_job("/api/propagate")
            self._check_interrupted("tracking")
            self._run_job("/api/matting")
            self._check_interrupted("matting")
            export_job = self._run_job(
                "/api/export",
                {
                    "output_type": TIPO_SALIDA_API,
                    "format": self.config.output_format,
                    "object_id": -1,
                    "output_dir": str(attempt_root),
                    "name": project.output_dir.name,
                },
            )
            result = export_job.get("result")
            if not isinstance(result, dict):
                raise QueueError("El job de exportacion no devolvio result")
            if result.get("sequence") is not True:
                raise QueueError("El job de exportacion no confirmo una secuencia")
            folder_value = result.get("folder")
            if not isinstance(folder_value, str):
                raise QueueError("El job de exportacion no devolvio folder")
            export_folder_raw = Path(folder_value)
            if not export_folder_raw.is_absolute() or export_folder_raw.is_symlink():
                raise QueueError(f"Samosa devolvio un folder invalido: {export_folder_raw}")
            export_folder = export_folder_raw.resolve(strict=True)
            if attempt_root.resolve() not in export_folder.parents:
                raise QueueError(f"Samosa devolvio una salida fuera de staging: {export_folder}")
            path_value = result.get("path")
            if not isinstance(path_value, str):
                raise QueueError("El job de exportacion no devolvio path")
            result_path_raw = Path(path_value)
            if not result_path_raw.is_absolute() or result_path_raw.is_symlink():
                raise QueueError(f"Samosa devolvio un path invalido: {result_path_raw}")
            result_path = result_path_raw.resolve(strict=True)
            if result_path.parent != export_folder or result_path.suffix.lower() != ".png":
                raise QueueError(f"Samosa devolvio un path PNG fuera de folder: {result_path}")
            first_match = re.fullmatch(r"^.+\.(\d{4,})\.png$", result_path.name, re.IGNORECASE)
            if first_match is None or int(first_match.group(1)) != 0:
                raise QueueError(f"Samosa no devolvio el primer frame PNG en path: {result_path}")
            result_count = result.get("frame_count")
            if (
                not isinstance(result_count, int)
                or isinstance(result_count, bool)
                or result_count != total_frames
            ):
                raise QueueError(
                    f"Samosa reporto {result_count} frames, se esperaban {total_frames}"
                )
            self._check_interrupted("exportacion")
            report = validate_png_sequence(
                export_folder, total_frames, width, height, self.stop_event
            )
            current_hash = hash_file(project.path, self.stop_event)
            if current_hash != project_hash:
                raise QueueError(f"El proyecto cambio durante el procesamiento: {project.path}")
            write_report(export_folder, project, project_hash, self.config, report)
            self._check_interrupted("reporte")
            promote_output(
                export_folder,
                project.output_dir,
                total_frames,
                width,
                height,
                self.stop_event,
            )
            validate_completed_output(
                project.output_dir, total_frames, width, height, self.stop_event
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
            self.state.update(
                project,
                status="failed",
                error=str(exc),
                finished_at=_now(),
            )
            self._cleanup_attempt(attempt_root)
            self.state.update(project, staging_dir=None)
            raise QueueError(str(exc)) from exc
        finally:
            if attempt_root.exists():
                self._cleanup_attempt(attempt_root)

    def run(self) -> RunSummary:
        self.state.begin_queue()
        try:
            summary = self._run_locked()
            terminal_state = "failed" if summary.failed else "complete"
            report = write_queue_reports(
                self.config,
                self.state,
                self.discovered_ids,
                terminal_state,
                "Uno o mas proyectos fallaron" if summary.failed else None,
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

    def _run_locked(self) -> RunSummary:
        self.config.output_base.mkdir(parents=True, exist_ok=True)
        self.staging_base.mkdir(parents=True, exist_ok=True)
        projects = discover_projects(self.config)
        self.discovered_ids = {project.identifier for project in projects}
        self.logger.info("Escaneo completado: %d proyectos", len(projects))
        if not projects:
            self.logger.warning("No se encontraron proyectos .sammie")
            return RunSummary(0, 0, 0, 0)

        pending: list[tuple[Project, str]] = []
        skipped = 0
        failed = 0
        discovered_ids = {project.identifier for project in projects}
        for identifier, previous in self.state.projects.items():
            if identifier in discovered_ids or not isinstance(previous, dict):
                continue
            stale_staging = previous.get("staging_dir")
            if isinstance(stale_staging, str) and stale_staging:
                self.logger.warning(
                    "Limpiando staging de proyecto ausente=%s ruta=%s", identifier, stale_staging
                )
                self._safe_cleanup(Path(stale_staging))
                previous["staging_dir"] = None
                self.state.save()
        for project in projects:
            previous = self.state.projects.get(project.identifier)
            if isinstance(previous, dict):
                stale_staging = previous.get("staging_dir")
                if isinstance(stale_staging, str) and stale_staging:
                    self.logger.warning(
                        "Limpiando staging interrumpido proyecto=%s ruta=%s",
                        project.identifier,
                        stale_staging,
                    )
                    self._safe_cleanup(Path(stale_staging))
                    previous["staging_dir"] = None
                    self.state.save()
            project_hash = hash_file(project.path, self.stop_event)
            record = self.state.prepare(project, project_hash)
            outcome = self._recover_or_skip(project, record, project_hash)
            if outcome == "process":
                pending.append((project, project_hash))
            elif outcome == "skipped":
                skipped += 1
                self.logger.info("Omitido proyecto ya validado=%s", project.identifier)
            else:
                failed += 1
                self.logger.error("Salida existente impide procesar=%s", project.identifier)
        if not pending:
            return RunSummary(len(projects), 0, skipped, failed)

        completed = 0
        self.server.start(self.stop_event)
        try:
            for project_index, (project, project_hash) in enumerate(pending):
                if self.stop_event.is_set():
                    raise InterruptedRun("Interrupcion solicitada antes del siguiente proyecto")
                succeeded = False
                total_attempts = self.config.job_retries + 1
                for attempt_index in range(total_attempts):
                    try:
                        self._process_once(project, project_hash)
                        completed += 1
                        succeeded = True
                        break
                    except InterruptedRun:
                        raise
                    except QueueError as exc:
                        self.logger.error(
                            "Fallo proyecto=%s intento=%d/%d: %s",
                            project.identifier,
                            attempt_index + 1,
                            total_attempts,
                            exc,
                        )
                        retry_remains = attempt_index + 1 < total_attempts
                        another_project_remains = project_index + 1 < len(pending)
                        if not self.stop_event.is_set() and (retry_remains or another_project_remains):
                            self.server.restart(self.stop_event)
                        if retry_remains:
                            self.stop_event.wait(min(2 ** attempt_index, 30))
                            if self.stop_event.is_set():
                                raise InterruptedRun("Interrupcion solicitada durante espera de reintento")
                if not succeeded:
                    failed += 1
        finally:
            self.server.stop()
        self._check_interrupted("cierre de cola")
        return RunSummary(len(projects), completed, skipped, failed)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("config.yaml"),
        help="Ruta al YAML de configuracion",
    )
    parser.add_argument("--modelo", choices=sorted(MODELOS_MATTING), help="Sobrescribe modelo_matting")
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
        summary = BatchQueue(config, logger, stop_event).run()
        logger.info(
            "Resumen descubiertos=%d completados=%d omitidos=%d fallidos=%d",
            summary.discovered,
            summary.completed,
            summary.skipped,
            summary.failed,
        )
        return 1 if summary.failed else 0
    except InterruptedRun as exc:
        logger.warning("Cola interrumpida: %s", exc)
        return 130
    except QueueError as exc:
        logger.error("Cola abortada: %s", exc)
        return 1
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    raise SystemExit(main())
