#!/usr/bin/env python3
"""Render machine: takes the jobs that the stations send to a shared folder, one after another."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import platform
import shutil
import signal
import sys
import threading
import time
import uuid
from pathlib import Path

import yaml

if __package__:
    from . import job_folder
    from . import main as queue
    from .availability import MAX_MACHINE_FAILURES, Availability
    from .messages import set_language, tr
else:
    import job_folder
    import main as queue
    from availability import MAX_MACHINE_FAILURES, Availability
    from messages import set_language, tr

ConfigError, InterruptedRun, QueueError = queue.ConfigError, queue.InterruptedRun, queue.QueueError

POLL_SECONDS = 5  # Between two looks for jobs
REQUEST_SECONDS = 3  # Between two looks for a cancellation, and between two updates of the progress
RETRY_SECONDS = 10  # When the shared folder does not answer
DELIVERY_ATTEMPTS = 3


class LostClaim(QueueError):
    """Another machine took the job because this one was silent for too long."""


@dataclasses.dataclass(frozen=True)
class WorkerConfig:
    language: str
    name: str
    jobs_dir: Path
    work_dir: Path
    output_dir: Path | None
    sammie_root: Path
    python: Path
    models: tuple[str, ...]
    max_resolution: int
    outputs: tuple[str, ...]
    job_retries: int
    stall_timeout: float
    gpu_wait: float
    only_when_idle: float
    render_hours: str | None
    min_free_gb: float
    log_file: Path


def load_worker_config(config_path: Path) -> WorkerConfig:
    set_language("en")
    try:
        path = config_path.expanduser().resolve(strict=True)
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise ConfigError(tr("The configuration {path} cannot be read: {error}", path=config_path, error=exc)) from exc
    except yaml.YAMLError as exc:
        raise ConfigError(tr("Invalid YAML in {path}: {error}", path=config_path, error=exc)) from exc
    data = queue._mapping(loaded, "configuration")
    language = data.get("language", "en")
    if language not in queue.LANGUAGES:
        raise ConfigError(tr("language must be one of: {names}", names=", ".join(queue.LANGUAGES)))
    set_language(str(language))
    queue._check_keys(
        data, {"jobs_dir", "work_dir", "sammie_path"},
        {"language", "name", "output_dir", "models", "max_resolution", "outputs", "job_retries",
         "stall_timeout", "gpu_wait", "log_file"} | set(queue.AVAILABILITY),
        "configuration",
    )
    data = {
        "name": platform.node() or "render", "output_dir": None, "models": [], "max_resolution": 0,
        "outputs": ["combined"], "job_retries": 1, "stall_timeout": 1800, "gpu_wait": 1800, **queue.AVAILABILITY,
        "log_file": "render_worker.log",
        **data,
    }
    jobs_dir = queue._absolute_path(data, "jobs_dir")
    work_dir = queue._absolute_path(data, "work_dir")
    output_dir = None if data["output_dir"] is None else queue._absolute_path(data, "output_dir")
    for name, other in (("work_dir", work_dir), ("output_dir", output_dir)):
        if other is not None and queue._paths_overlap(jobs_dir, other):
            raise ConfigError(tr("jobs_dir and {name} cannot overlap", name=name))
    if output_dir is not None and queue._paths_overlap(work_dir, output_dir):
        raise ConfigError(tr("work_dir and output_dir cannot overlap"))
    sammie_root = queue._absolute_path(data, "sammie_path")
    if not (sammie_root / "sammie" / "headless.py").is_file():
        raise ConfigError(tr(
            "sammie_path does not contain a Sammie-Roto-2 with sammie/headless.py: {path}", path=sammie_root,
        ))
    models = queue._text_list(data["models"], "models")
    if set(models) - queue.MATTING_MODELS:
        raise ConfigError(tr("models can only have: {names}", names=", ".join(sorted(queue.MATTING_MODELS))))
    outputs = queue._text_list(data["outputs"], "outputs")
    if not outputs or set(outputs) - set(queue.OUTPUTS):
        raise ConfigError(tr("outputs must have one or more of: {names}", names=", ".join(queue.OUTPUTS)))
    return WorkerConfig(
        language=str(language),
        name=queue._string(data, "name"),
        jobs_dir=jobs_dir,
        work_dir=work_dir,
        output_dir=output_dir,
        sammie_root=sammie_root,
        python=queue._find_python(sammie_root),
        models=models,
        max_resolution=queue._integer(data, "max_resolution", allow_zero=True),
        outputs=tuple(name for name in queue.OUTPUTS if name in outputs),
        job_retries=queue._integer(data, "job_retries", allow_zero=True),
        stall_timeout=queue._number(data, "stall_timeout", allow_zero=False),
        gpu_wait=queue._number(data, "gpu_wait", allow_zero=True),
        only_when_idle=queue._number(data, "only_when_idle", allow_zero=True),
        render_hours=queue._hours(data, "render_hours"),
        min_free_gb=queue._number(data, "min_free_gb", allow_zero=True),
        log_file=queue._config_relative_path(data, "log_file", path.parent),
    )


class JobStop(threading.Event):
    """Set when this job has to stop, or when the whole program does."""

    def __init__(self, program_stop: threading.Event):
        super().__init__()
        self.program_stop = program_stop

    def is_set(self) -> bool:
        return super().is_set() or self.program_stop.is_set()


class Claim:
    """A job that this machine took: its status, and the thread that shows that it goes on."""

    def __init__(self, folder: job_folder.JobFolder, job: job_folder.Job, path: Path,
                 status: dict[str, object], program_stop: threading.Event):
        self.folder = folder
        self.job = job
        self.path = path
        self.stop = JobStop(program_stop)
        self.cancelled = False
        self.lost = False
        self.status = status
        self._written = dict(status)
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._show_life, name="claim", daemon=True)
        self._thread.start()

    def progress(self, stage: object, percent: object) -> None:
        self.status = {**self.status, "stage": stage, "percent": percent}

    def look(self) -> None:
        """Notice that the job was cancelled, or given to another machine."""
        if not self.folder.is_last_claim(self.path):
            self.lost = True
        elif (self.job.path / f"cancel-{self.path.name[6:]}").exists():
            self.cancelled = True
        if self.lost or self.cancelled:
            self.stop.set()

    def _show_life(self) -> None:
        last_beat = time.monotonic()
        while not self._closed.wait(REQUEST_SECONDS):
            try:
                self.look()
                if self.lost:
                    return
                with self._lock:
                    if self._closed.is_set():
                        return
                    if self.status != self._written or time.monotonic() - last_beat >= job_folder.BEAT_SECONDS:
                        status = self.status
                        job_folder.write_json(self.path / "status.json", {**status, "beat": uuid.uuid4().hex})
                        self._written, last_beat = status, time.monotonic()
            except OSError:
                pass  # The network folder is not there now. This goes on trying

    def close(self) -> None:
        self._closed.set()
        with self._lock:  # Nothing is written after this
            pass


class Worker:
    def __init__(self, config: WorkerConfig, logger: logging.Logger, stop_event: threading.Event):
        self.config = config
        self.logger = logger
        self.stop_event = stop_event
        config.work_dir.mkdir(parents=True, exist_ok=True)
        self.lock = queue.ProcessLock(config.work_dir / "worker")
        self.lock.acquire()
        try:
            self.id = self._load_id()
        except Exception:
            self.lock.release()
            raise
        self.runner = queue.SammieRunner(config, logger)
        self.staging = config.work_dir / "staging"
        self.availability = Availability(
            config.only_when_idle, config.render_hours, config.min_free_gb,
            (config.work_dir, config.output_dir or config.jobs_dir),
            self.runner.gpu_problem, self.runner.sammie_problem, logger,
        )
        self.waiting: dict[str, object] | None = None  # Why no job is taken now
        self.beats = job_folder.Beats()
        self.folder: job_folder.JobFolder | None = None
        self.current: str | None = None
        self.results: list[str] = []
        self.left_out: dict[str, str] = {}  # Jobs that this machine cannot use, with the reason
        self._ended = threading.Event()

    def _load_id(self) -> str:
        """The same one after a restart, so that this machine recognizes the jobs that it left."""
        path = self.config.work_dir / "worker_id"
        if not path.exists():
            path.write_text(uuid.uuid4().hex, encoding="utf-8")
        node = "".join(char if char.isalnum() else "-" for char in platform.node())[:40]
        return f"{node}-{path.read_text(encoding='utf-8').strip()[:12]}"

    # ---- Loop ----

    def run(self, once: bool = False) -> list[str]:
        """Render jobs until it is stopped, or with once until there are none. Returns the results."""
        life = threading.Thread(target=self._show_life, name="worker", daemon=True)
        try:
            shutil.rmtree(self.staging, ignore_errors=True)
            self.staging.mkdir(exist_ok=True)
            last_error = None
            while not self.stop_event.is_set():
                try:
                    if self.folder is None:
                        self.folder = job_folder.JobFolder(self.config.jobs_dir)
                        self.logger.info(tr("Render machine %s ready: %s"), self.config.name, self.folder.root)
                        life.start()
                    claim = self._take()
                    if last_error is not None:
                        self.logger.info(tr("The shared folder is available again"))
                        last_error = None
                except (OSError, job_folder.JobFolderError) as exc:
                    error = tr(exc.text, **exc.values) if isinstance(exc, job_folder.JobFolderError) else str(exc)
                    if once:
                        raise QueueError(error) from exc
                    if error != last_error:
                        last_error = error
                        self.logger.error(tr("Waiting for the shared folder: %s"), error)
                    self.stop_event.wait(RETRY_SECONDS)
                    continue
                if claim is not None:
                    self._render(claim)
                elif once and self.waiting is None:
                    break
                elif once and self.waiting["reason"] == "machine":
                    raise QueueError(str(self.waiting["message"]))
                else:
                    self.stop_event.wait(POLL_SECONDS)
            if self.stop_event.is_set():
                raise InterruptedRun(tr("The render machine was stopped"))
            return self.results
        finally:
            self._ended.set()
            if life.is_alive():
                life.join(timeout=RETRY_SECONDS)
            shutil.rmtree(self.staging, ignore_errors=True)
            self.lock.release()

    def _information(self) -> dict[str, object]:
        return {
            "id": self.id, "name": self.config.name, "models": list(self.config.models),
            "max_resolution": self.config.max_resolution,
        }

    def _show_life(self) -> None:
        path = self.folder.workers_dir / f"{self.id}.json"
        while True:
            ended = self._ended.is_set()
            state = "stopped" if ended else "rendering" if self.current else "idle"
            try:
                job_folder.write_json(path, {
                    **self._information(), "state": state, "job": self.current, "beat": uuid.uuid4().hex,
                    "waiting": None if self.current or ended else self.waiting,
                })
            except OSError:
                pass  # The network folder is not there now
            if ended:
                return
            self._ended.wait(job_folder.BEAT_SECONDS)

    # ---- Choosing ----

    def _is_available(self, about_to_render: bool) -> bool:
        waiting = self.availability.waiting(about_to_render)
        if waiting != self.waiting:
            self.waiting = waiting
            if waiting is not None:
                self.logger.warning(tr("Waiting: %s"), waiting["message"])
        return waiting is None

    def _take(self) -> Claim | None:
        """Take the first job that this machine can render, if it can render now."""
        if not self._is_available(about_to_render=False):
            return None
        jobs = self.folder.jobs()
        for job_id, reason in self.folder.unreadable.items():
            self._leave_out(job_id, reason)
        for job in jobs:
            if self.stop_event.is_set():
                return None
            abandoned = job.state == "running" and self._is_abandoned(job)
            if not abandoned and job.state != "waiting":
                continue
            if self.folder.paused or not job_folder.accepts(self._information(), job.needs):
                continue
            if not self._is_available(about_to_render=True):
                return None
            status = {
                "state": "running", "worker": self.id, "worker_name": self.config.name,
                "beat": uuid.uuid4().hex, "started_at": queue._now(),
            }
            try:
                path = self.folder.claim(job, status)
            except OSError as exc:
                if not self.folder.reachable:
                    raise
                self._leave_out(job.id, str(exc))
                continue
            if path is None:
                continue  # Another machine was faster
            claim = Claim(self.folder, job, path, status, self.stop_event)
            if abandoned:
                self.logger.warning(tr("Taking a job that was left halfway=%s"), job.id)
                if (job.path / f"cancel-{job.claim}").exists():
                    claim.cancelled = True
                elif job.abandoned + 1 >= job_folder.MAX_ABANDONED:
                    self._finish(claim, state="failed", error=tr(
                        "It was left halfway {count} times. It may be what stops the render machines",
                        count=job.abandoned + 1,
                    ))
                    continue
            elif (job.path / f"cancel-{job.claim}").exists():
                claim.cancelled = True  # At the same time that it was taken
            if claim.cancelled:
                self._finish(claim, state="cancelled")
                continue
            return claim
        return None

    def _leave_out(self, job_id: str, reason: str) -> None:
        """Go on with the other jobs. This one is tried again each time, but only told once."""
        if self.left_out.get(job_id) != reason:
            if job_id not in self.left_out:
                self.results.append("failed")
            self.left_out[job_id] = reason
            self.logger.error(tr("This job cannot be used, look at the permissions of its folder=%s: %s"), job_id, reason)

    def _is_abandoned(self, job: job_folder.Job) -> bool:
        if job.status.get("worker") == self.id:
            return True  # This program holds the lock, so it was a previous run
        beat = job.status.get("beat")
        return self.beats.silence(f"{job.id}/{job.claim}", beat) > job_folder.SILENCE_SECONDS

    # ---- Rendering ----

    def _render(self, claim: Claim) -> None:
        job = claim.job
        self.current = job.id
        attempt = self.staging / uuid.uuid4().hex
        self.logger.info(tr("Job=%s sent by %s from %s"), job.id, job.info.get("user"), job.info.get("station"))
        try:
            attempt.mkdir()
            project = self._copy_input(claim, attempt)
            result, outputs, report = self._try_render(claim, project, attempt)
            claim.progress("delivering", None)
            destination = self._deliver(claim, attempt / "output", outputs, report)
            self._finish(
                claim, state="completed", warnings=result.get("warnings") or [], objects=result.get("objects"),
                frames=report.frame_count,
                output_dir=None if self.config.output_dir is None else str(destination),
            )
        except LostClaim:
            self._lost(claim)
        except InterruptedRun:
            if claim.lost:
                self._lost(claim)
            elif claim.cancelled:
                self._finish(claim, state="cancelled")
            else:
                self._finish(claim, state="interrupted", patient=False)
        except queue.ReviewNeeded as exc:
            self._finish(claim, state="review", error=str(exc))
        except (OSError, QueueError) as exc:
            # The space that it took does not count
            shutil.rmtree(attempt, ignore_errors=True)
            failures = job.status.get("machine_failures", 0) + 1
            problem = str(exc) if isinstance(exc, queue.MachineProblem) else self.availability.look()
            if problem is None or failures >= MAX_MACHINE_FAILURES:
                self._finish(claim, state="failed", error=str(exc))
            else:
                # The job is not to blame, so it goes back to the queue for any machine that works
                self._finish(claim, state="interrupted", error=problem, machine_failures=failures)
        finally:
            claim.close()
            self.current = None
            shutil.rmtree(attempt, ignore_errors=True)

    def _lost(self, claim: Claim) -> None:
        claim.close()
        self.logger.warning(tr("The job was deleted or taken by another machine, so this result is discarded=%s"), claim.job.id)

    def _missing_folder(self) -> Path | None:
        if not self.folder.reachable:
            return self.folder.root
        output = self.config.output_dir
        return output if output is not None and not output.is_dir() else None

    def _wait_for_folder(self, claim: Claim) -> None:
        """Wait until the shared folder answers, however long it takes."""
        warned = False
        while missing := self._missing_folder():
            if not warned:
                self.logger.error(tr("Waiting for the shared folder: %s"), missing)
                warned = True
            claim.stop.program_stop.wait(RETRY_SECONDS)
            if claim.stop.is_set():
                raise InterruptedRun(tr("The render machine was stopped"))

    def _copy_input(self, claim: Claim, attempt: Path) -> queue.Project:
        job = claim.job
        # Its name is only the name of the mattes from here on
        target = attempt / job.input.name
        needed, free = job.info.get("size"), shutil.disk_usage(attempt).free
        if isinstance(needed, int) and needed > free:
            raise QueueError(tr(
                "There is not enough space in {path}: {needed:.1f} GB are needed and there are {free:.1f} GB",
                path=self.config.work_dir, needed=needed / 1e9, free=free / 1e9,
            ))
        while True:
            try:
                with job.input.open("rb") as source, target.open("wb") as copy:
                    while block := source.read(4 * 1024 * 1024):
                        if claim.stop.is_set():
                            raise InterruptedRun(tr("The render machine was stopped"))
                        copy.write(block)
                break
            except OSError:
                if self.folder.reachable:
                    raise
                self._wait_for_folder(claim)
        if needed != target.stat().st_size:
            raise QueueError(tr("The project is not complete: {path}", path=job.input))
        return queue.Project(job.name, target, attempt / "output", {}, {}, self.config.outputs, search=False)

    def _try_render(
        self, claim: Claim, project: queue.Project, attempt: Path
    ) -> tuple[dict[str, object], list[str], queue.SequenceReport]:
        total = self.config.job_retries + 1
        for number in range(1, total + 1):
            output, session = attempt / "output", attempt / "session"
            for folder in (output, session):
                shutil.rmtree(folder, ignore_errors=True)
            output.mkdir()
            try:
                result = self.runner.run({
                    "input": str(project.path), "session_dir": str(session), "selection": None, "settings": {},
                    "output_dir": str(output), "output_name": project.path.stem, "outputs": list(project.outputs),
                }, claim.stop, claim.progress)
                if result.get("status") == "review":
                    raise queue.ReviewNeeded(str(result.get("reason")))
                outputs, report = queue.check_result(project, result, output, claim.stop)
                shutil.rmtree(session, ignore_errors=True)
                queue.write_report(
                    output, dataclasses.replace(project, path=claim.job.input),
                    queue.hash_file(project.path, claim.stop), result, report,
                )
                return result, outputs, report
            except (InterruptedRun, queue.ReviewNeeded):
                raise
            except (OSError, QueueError) as exc:
                self.logger.error(tr("Failed project=%s attempt=%d/%d: %s"), claim.job.id, number, total, exc)
                for folder in (output, session):
                    shutil.rmtree(folder, ignore_errors=True)
                if not isinstance(exc, queue.GpuBusy) and (problem := self.availability.look({
                    "input": str(project.path), "session_dir": str(session), "selection": None, "settings": {},
                })):
                    raise queue.MachineProblem(problem) from exc
                if number == total or isinstance(exc, queue.GpuBusy):
                    raise
        raise AssertionError("unreachable")

    def _deliver(self, claim: Claim, source: Path, outputs: list[str], report: queue.SequenceReport) -> Path:
        """Move the result to its place. If the network fails, wait instead of losing the render."""
        job, number = claim.job, claim.path.name[6:]
        if self.config.output_dir is None:
            destination, replaced = job.path / "output", job.path / f"replaced-{number}"
        else:
            destination = self.config.output_dir / job.id
            replaced = self.config.output_dir / queue.REPLACED_DIR_NAME / f"{job.id}-{number}"
        shape = (report.frame_count, report.width, report.height)
        failures = 0
        started = False
        while True:
            self._wait_for_folder(claim)
            try:
                claim.look()
                if claim.lost:
                    raise LostClaim(job.id)
                if claim.stop.is_set():
                    raise InterruptedRun(tr("The render machine was stopped"))
                if not job.path.is_dir():
                    raise LostClaim(job.id)  # It was deleted
                if started and destination.exists():  # It failed after moving it
                    queue.validate_completed_output(destination, outputs, *shape, claim.stop)
                    return destination
                if destination.exists():
                    replaced.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(destination, replaced)
                started = True
                queue.promote_output(source, destination, outputs, *shape, claim.stop)
                return destination
            except (LostClaim, InterruptedRun):
                raise
            except (OSError, QueueError) as exc:
                if self._missing_folder():
                    continue
                failures += 1
                self.logger.error(tr("The result could not be delivered=%s: %s"), job.id, exc)
                if failures == DELIVERY_ATTEMPTS:
                    raise
                claim.stop.program_stop.wait(RETRY_SECONDS)

    def _finish(self, claim: Claim, patient: bool = True, **values: object) -> None:
        """Write the last status of a claim, waiting for the network if needed."""
        claim.close()
        status = {**claim.status, "stage": None, "percent": None, "finished_at": queue._now(), **values}
        warned = False
        while True:
            try:
                if not self.folder.is_last_claim(claim.path):
                    self._lost(claim)
                    return
                job_folder.write_json(claim.path / "status.json", status)
                break
            except OSError as exc:
                if not claim.job.path.exists() and self.folder.reachable:
                    self._lost(claim)
                    return
                if not warned:
                    warned = True
                    self.logger.error(tr("Waiting for the shared folder: %s"), exc)
                if not patient or self.stop_event.is_set():
                    return  # The next run of this machine recognizes the job
                self.stop_event.wait(RETRY_SECONDS)
        state = str(values["state"])
        self.results.append(state)
        level = logging.INFO if state == "completed" else logging.WARNING
        self.logger.log(level, tr("Finished job=%s state=%s %s"), claim.job.id, state, values.get("error") or "")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=Path(__file__).with_name("worker.yaml"),
        help="Path of the YAML configuration of this machine",
    )
    parser.add_argument("--once", action="store_true", help="End when there are no jobs, instead of waiting")
    parser.add_argument(
        "--create", action="store_true",
        help="Only prepare jobs_dir, which has to be an empty folder, to receive jobs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_worker_config(args.config)
        if args.create:
            job_folder.JobFolder(config.jobs_dir, create=True)
            print(tr("Ready to receive jobs: {path}", path=config.jobs_dir))
            return 0
        logger = queue.configure_logging(config.log_file)
    except job_folder.JobFolderError as exc:
        print(f"ERROR: {tr(exc.text, **exc.values)}", file=sys.stderr)
        return 2
    except (QueueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    stop_event = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        del frame
        logger.warning(tr("Received signal %s; requesting a clean stop"), signum)
        stop_event.set()

    previous = {number: signal.signal(number, request_stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        results = Worker(config, logger, stop_event).run(args.once)
        return 1 if "failed" in results else 3 if "review" in results else 0
    except InterruptedRun as exc:
        logger.warning("%s", exc)
        return 130
    except (OSError, QueueError) as exc:
        logger.error("%s", exc)
        return 1
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
