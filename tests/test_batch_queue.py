import errno
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
import yaml

from roto_render_queue import main as queue


ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVICE = ROOT / "tests" / "fixtures" / "fake_samosa_service.py"


def free_port():
    with socket.socket() as handle:
        handle.bind(("127.0.0.1", 0))
        return handle.getsockname()[1]


def write_png(
    path: Path,
    width: int = 64,
    height: int = 48,
    channels: int = 3,
    dtype: type[np.uint8] | type[np.uint16] = np.uint8,
    unequal_rgb: bool = False,
) -> None:
    gray = np.zeros((height, width), dtype=dtype)
    gray[:, : max(1, width // 2)] = 128 if dtype == np.uint8 else 32768
    if channels == 1:
        image = gray
    else:
        image = np.repeat(gray[:, :, np.newaxis], channels, axis=2)
        if channels == 4:
            image[:, :, 3] = np.iinfo(dtype).max
        if unequal_rgb:
            image[:, :, 2] = np.iinfo(dtype).max
    if not cv2.imwrite(str(path), image, [cv2.IMWRITE_PNG_COMPRESSION, 4]):
        raise RuntimeError(f"No se pudo crear PNG de prueba: {path}")


class QueueFixture:
    def __init__(self, root: Path, project_names=("b/proyecto.sammie", "a/proyecto.sammie")):
        self.root = root
        self.projects = root / "projects"
        self.outputs = root / "outputs"
        self.sammie = root / "stable-sammie"
        self.config_path = root / "configuration" / "config.yaml"
        self.projects.mkdir(parents=True)
        (self.sammie / "venv" / "bin").mkdir(parents=True)
        os.symlink(sys.executable, self.sammie / "venv" / "bin" / "python")
        for name in project_names:
            project = self.projects / name
            project.parent.mkdir(parents=True, exist_ok=True)
            project.write_bytes(("project:" + name).encode("utf-8"))
        self.config_path.parent.mkdir(parents=True)
        self.data = {
            "directorio_base": str(self.projects),
            "directorio_salida_base": str(self.outputs),
            "modelo_matting": "VideoMaMa",
            "tipo_salida": "matting-matte",
            "formato_salida": "png",
            "servidor_samosa": {
                "host": "127.0.0.1",
                "puerto": free_port(),
                "ruta_ejecutable": str(FAKE_SERVICE),
                "ruta_sammie_instalacion": str(self.sammie),
            },
            "tiempo_espera_servidor": 5,
            "reintentos_trabajo": 1,
            "tiempo_espera_progreso": 0.05,
            "archivo_estado": "estado.json",
            "archivo_log": "cola.log",
        }
        self.write_config()

    def write_config(self):
        self.config_path.write_text(yaml.safe_dump(self.data, sort_keys=False), encoding="utf-8")


class ConfigAndDiscoveryTests(unittest.TestCase):
    def test_config_is_strict_resolves_relative_operational_files_and_cli_model(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-config-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot/project.sammie",))
            config = queue.load_config(fixture.config_path, "MatAnyone")
            self.assertEqual(config.matting_model, "MatAnyone")
            self.assertEqual(config.state_file, fixture.config_path.parent / "estado.json")
            self.assertEqual(config.log_file, fixture.config_path.parent / "cola.log")
            self.assertEqual(config.server.python, fixture.sammie / "venv" / "bin" / "python")

            fixture.data["formato_salida"] = "exr"
            fixture.write_config()
            with self.assertRaisesRegex(queue.ConfigError, "formato_salida debe ser png"):
                queue.load_config(fixture.config_path)

            fixture.data["formato_salida"] = "png"
            fixture.data["clave_desconocida"] = True
            fixture.write_config()
            with self.assertRaisesRegex(queue.ConfigError, "no admitidas"):
                queue.load_config(fixture.config_path)

    def test_scan_has_positive_control_is_sorted_and_preserves_relative_hierarchy(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-scan-") as folder:
            fixture = QueueFixture(Path(folder))
            config = queue.load_config(fixture.config_path)
            projects = queue.discover_projects(config)
            self.assertGreaterEqual(len(projects), 2)
            self.assertEqual([project.identifier for project in projects], [
                "a/proyecto.sammie", "b/proyecto.sammie"
            ])
            self.assertEqual(projects[0].output_dir, fixture.outputs / "a")
            self.assertEqual(projects[1].output_dir, fixture.outputs / "b")

    def test_scan_rejects_symlink_project_instead_of_leaving_the_census_vacuous(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-link-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("real/project.sammie",))
            os.symlink(
                fixture.projects / "real" / "project.sammie",
                fixture.projects / "linked.sammie",
            )
            with self.assertRaisesRegex(queue.QueueError, "symlink"):
                queue.discover_projects(queue.load_config(fixture.config_path))

    def test_http_ignores_proxy_environment_and_ipv6_is_rejected_before_bind(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-host-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot/project.sammie",))
            client = queue.SamosaClient(queue.load_config(fixture.config_path))
            try:
                self.assertFalse(client.session.trust_env)
            finally:
                client.session.close()
            fixture.data["servidor_samosa"]["host"] = "::1"
            fixture.write_config()
            with self.assertRaisesRegex(queue.ConfigError, "exactamente 127.0.0.1"):
                queue.load_config(fixture.config_path)


class StateAndOutputTests(unittest.TestCase):
    def test_state_replace_failure_preserves_previous_json(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-state-") as folder:
            root = Path(folder)
            state = queue.StateStore(root / "state.json", "config-a")
            project_path = root / "project.sammie"
            project_path.write_bytes(b"project")
            project = queue.Project("project.sammie", project_path, root / "output")
            state.prepare(project, queue.hash_file(project_path))
            before = state.path.read_bytes()
            with mock.patch.object(queue.os, "replace", side_effect=OSError("mutation failure")):
                with self.assertRaises(OSError):
                    state.update(project, status="running")
            self.assertEqual(state.path.read_bytes(), before)
            self.assertEqual(json.loads(before)["projects"]["project.sammie"]["status"], "pending")

    def test_state_v1_is_rejected_with_png_migration_guidance(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-state-v1-") as folder:
            root = Path(folder)
            path = root / "estado.json"
            path.write_text(
                json.dumps({"schema_version": 1, "projects": {}}), encoding="utf-8"
            )
            with self.assertRaisesRegex(queue.QueueError, "estado EXR v1.*archive"):
                queue.StateStore(path, "config-png")

    def test_png_validation_has_positive_floor_and_detects_a_missing_middle_frame(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-") as folder:
            root = Path(folder)
            for frame in range(3):
                write_png(root / f"matte.{frame:04d}.png")
            report = queue.validate_png_sequence(root, 3, 64, 48)
            self.assertEqual(report.frame_count, 3)
            self.assertGreater(report.total_bytes, 0)
            self.assertEqual((report.width, report.height), (64, 48))
            (root / "matte.0001.png").unlink()
            with self.assertRaisesRegex(queue.QueueError, "incompleta"):
                queue.validate_png_sequence(root, 3, 64, 48)

    def test_png_validation_rejects_duplicate_bad_name_and_unexpected_exr(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-names-") as folder:
            root = Path(folder)
            for case, files, error in (
                ("duplicate", ("a.0000.png", "b.0000.png"), "duplicado"),
                ("bad-name", ("matte.png",), "no secuencial"),
                ("unexpected-exr", ("matte.0000.exr",), "inesperado"),
            ):
                with self.subTest(case=case):
                    case_root = root / case
                    case_root.mkdir()
                    for name in files:
                        if name.endswith(".png"):
                            write_png(case_root / name)
                        else:
                            (case_root / name).write_bytes(b"not-used")
                    with self.assertRaisesRegex(queue.QueueError, error):
                        queue.validate_png_sequence(case_root, 1, 64, 48)

    def test_png_validation_rejects_empty_and_corrupt_files(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-invalid-") as folder:
            root = Path(folder)
            empty_sequence = root / "empty-sequence"
            empty_sequence.mkdir()
            with self.assertRaisesRegex(queue.QueueError, "no contiene datos"):
                queue.validate_png_sequence(empty_sequence, 1, 64, 48)
            for case, payload, error in (
                ("empty", b"", "vacio"),
                ("corrupt", b"not-a-png", "ilegible"),
            ):
                with self.subTest(case=case):
                    case_root = root / case
                    case_root.mkdir()
                    (case_root / "matte.0000.png").write_bytes(payload)
                    with self.assertRaisesRegex(queue.QueueError, error):
                        queue.validate_png_sequence(case_root, 1, 64, 48)

    def test_png_validation_rejects_wrong_channel_contract_and_bit_depth(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-channels-") as folder:
            root = Path(folder)
            for case, channels, dtype, unequal, error in (
                ("grayscale", 1, np.uint8, False, "tres canales"),
                ("rgba", 4, np.uint8, False, "tres canales"),
                ("colored-rgb", 3, np.uint8, True, "escala de grises"),
                ("uint16", 3, np.uint16, False, "uint8"),
            ):
                with self.subTest(case=case):
                    case_root = root / case
                    case_root.mkdir()
                    write_png(
                        case_root / "matte.0000.png",
                        channels=channels,
                        dtype=dtype,
                        unequal_rgb=unequal,
                    )
                    with self.assertRaisesRegex(queue.QueueError, error):
                        queue.validate_png_sequence(case_root, 1, 64, 48)

    def test_png_validation_rejects_inconsistent_and_unexpected_dimensions(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-dimensions-") as folder:
            root = Path(folder)
            inconsistent = root / "inconsistent"
            inconsistent.mkdir()
            write_png(inconsistent / "matte.0000.png")
            write_png(inconsistent / "matte.0001.png", width=32)
            with self.assertRaisesRegex(queue.QueueError, "inconsistentes"):
                queue.validate_png_sequence(inconsistent, 2, 64, 48)

            wrong = root / "wrong"
            wrong.mkdir()
            write_png(wrong / "matte.0000.png", width=32)
            with self.assertRaisesRegex(queue.QueueError, "distintas de las esperadas"):
                queue.validate_png_sequence(wrong, 1, 64, 48)

    def test_png_validation_observes_an_already_requested_interruption(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-stop-") as folder:
            root = Path(folder)
            write_png(root / "matte.0000.png")
            stop_event = threading.Event()
            stop_event.set()
            with self.assertRaisesRegex(queue.InterruptedRun, "validando"):
                queue.validate_png_sequence(root, 1, 64, 48, stop_event)

    def test_cross_filesystem_promotion_validates_copy_before_atomic_rename(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-promote-") as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            for frame in range(2):
                write_png(source / f"matte.{frame:04d}.png")
            destination = root / "final"
            real_replace = os.replace
            calls = 0

            def cross_device_once(src, dst):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError(errno.EXDEV, "cross-device")
                return real_replace(src, dst)

            synced_directories = []

            def record_fsync(path):
                synced_directories.append(Path(path))

            with (
                mock.patch.object(queue.os, "replace", side_effect=cross_device_once),
                mock.patch.object(queue, "_fsync_directory", side_effect=record_fsync),
            ):
                queue.promote_output(source, destination, 2, 64, 48)
            self.assertFalse(source.exists())
            self.assertEqual(queue.validate_png_sequence(destination, 2, 64, 48).frame_count, 2)
            self.assertGreaterEqual(calls, 2)
            self.assertIn(source, synced_directories)
            self.assertGreaterEqual(synced_directories.count(root), 2)
            self.assertTrue(any(path.name.startswith(".final.partial-") for path in synced_directories))

    def test_cross_filesystem_validation_failure_removes_partial_and_keeps_source(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-promote-invalid-") as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            write_png(source / "matte.0000.png")
            destination = root / "final"

            with (
                mock.patch.object(queue.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")),
                mock.patch.object(
                    queue,
                    "validate_png_sequence",
                    side_effect=queue.QueueError("copia deliberadamente invalida"),
                ),
            ):
                with self.assertRaisesRegex(queue.QueueError, "deliberadamente invalida"):
                    queue.promote_output(source, destination, 1, 64, 48)

            self.assertTrue(source.is_dir())
            self.assertFalse(destination.exists())
            self.assertEqual(list(root.glob(".final.partial-*")), [])


class ProcessLifecycleTests(unittest.TestCase):
    def logger(self):
        logger = logging.getLogger("sammie_batch_queue.lifecycle_tests")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        return logger

    def test_second_instance_cannot_rewrite_running_state(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-lock-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.sammie",))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event())
            try:
                project = queue.discover_projects(config)[0]
                project_hash = queue.hash_file(project.path)
                first.state.prepare(project, project_hash)
                first.state.mark_running(project)
                state_before = config.state_file.read_bytes()

                with self.assertRaisesRegex(queue.QueueError, "Otra instancia"):
                    queue.BatchQueue(config, self.logger(), threading.Event())

                self.assertEqual(config.state_file.read_bytes(), state_before)
                state = json.loads(state_before)
                self.assertEqual(state["projects"]["shot.sammie"]["status"], "running")
            finally:
                first.process_lock.release()

    def test_stop_does_not_mask_a_child_that_survives_sigkill(self):
        class HungProcess:
            pid = 43210

            def poll(self):
                return None

            def wait(self, timeout):
                raise subprocess.TimeoutExpired("fake-samosa", timeout)

        with tempfile.TemporaryDirectory(prefix="sammie-queue-kill-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.sammie",))
            config = queue.load_config(fixture.config_path)
            process = queue.SamosaProcess(config, self.logger())
            process.process = HungProcess()
            process.session_root = Path(folder) / "live-session"
            process.session_root.mkdir()
            with (
                mock.patch.object(
                    process.client,
                    "request",
                    side_effect=queue.QueueError("shutdown unavailable"),
                ),
                mock.patch.object(queue.os, "killpg") as killpg,
            ):
                process.stop()

            self.assertIsNotNone(process.process)
            self.assertTrue(process.session_root.is_dir())
            self.assertEqual(
                killpg.call_args_list,
                [mock.call(43210, queue.signal.SIGTERM), mock.call(43210, queue.signal.SIGKILL)],
            )


class FakeProcessIntegrationTests(unittest.TestCase):
    def logger(self):
        logger = logging.getLogger("sammie_batch_queue.tests")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.setLevel(logging.INFO)
        return logger

    def test_full_serial_queue_and_resume_without_starting_an_empty_server(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-full-") as folder:
            fixture = QueueFixture(Path(folder))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(first.discovered, 2)
            self.assertEqual(first.completed, 2)
            self.assertEqual(first.failed, 0)
            for output in (fixture.outputs / "a", fixture.outputs / "b"):
                self.assertTrue((output / "reporte.txt").is_file())
                report_text = (output / "reporte.txt").read_text(encoding="utf-8")
                self.assertIn("Tipo de salida: Matting-Matte", report_text)
                self.assertIn("Formato: png", report_text)
                self.assertIn("Frames PNG: 3", report_text)
                self.assertIn("Dimensiones: 64x48", report_text)
                report = queue.validate_png_sequence(output, 3, 64, 48)
                self.assertEqual(report.frame_count, 3)
                self.assertGreater(report.total_bytes, 0)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state["schema_version"], 2)
            self.assertEqual(state["queue"]["terminal_state"], "complete")
            self.assertGreater(state["queue"]["wall_clock_seconds"], 0)
            self.assertGreater(state["queue"]["accumulated_processing_seconds"], 0)
            self.assertEqual(set(state["projects"]), {"a/proyecto.sammie", "b/proyecto.sammie"})
            self.assertTrue(all(
                record["status"] == "completed" for record in state["projects"].values()
            ))
            self.assertTrue(all(
                (record["expected_width"], record["expected_height"]) == (64, 48)
                for record in state["projects"].values()
            ))
            aggregate_json = json.loads(
                (fixture.outputs / "resumen_cola.json").read_text(encoding="utf-8")
            )
            self.assertEqual(aggregate_json["terminal_state"], "complete")
            self.assertEqual(aggregate_json["projects_discovered"], 2)
            self.assertEqual(aggregate_json["frames_expected"], 6)
            self.assertEqual(aggregate_json["frames_processed_this_run"], 6)
            self.assertEqual(aggregate_json["frames_reused_this_run"], 0)
            self.assertEqual(aggregate_json["frames_available_current"], 6)
            self.assertEqual(aggregate_json["frames_processed_historical_total"], 6)
            self.assertGreater(aggregate_json["total_bytes"], 0)
            self.assertGreater(aggregate_json["average_fps"], 0)
            aggregate_markdown = (fixture.outputs / "resumen_cola.md").read_text(encoding="utf-8")
            self.assertIn("# Resumen de cola de render", aggregate_markdown)
            self.assertIn("Frames en esta ejecucion: 6 procesados, 0 reutilizados", aggregate_markdown)
            with socket.socket() as probe:
                self.assertNotEqual(probe.connect_ex((config.server.host, config.server.port)), 0)

            mtimes = {path: path.stat().st_mtime_ns for path in fixture.outputs.rglob("*.png")}
            second = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(second.discovered, 2)
            self.assertEqual(second.completed, 0)
            self.assertEqual(second.skipped, 2)
            self.assertEqual(mtimes, {path: path.stat().st_mtime_ns for path in mtimes})
            second_report = json.loads(
                (fixture.outputs / "resumen_cola.json").read_text(encoding="utf-8")
            )
            self.assertEqual(second_report["frames_processed_this_run"], 0)
            self.assertEqual(second_report["frames_reused_this_run"], 6)
            self.assertEqual(second_report["frames_available_current"], 6)
            self.assertEqual(second_report["frames_processed_historical_total"], 6)
            self.assertIsNone(second_report["average_fps"])
            self.assertEqual(second_report["processing_seconds_this_run"], 0)

    def test_interruption_cancels_active_job_persists_state_and_stops_child(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-signal-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("slow.sammie",))
            config = queue.load_config(fixture.config_path)
            stop_event = threading.Event()
            timer = threading.Timer(0.8, stop_event.set)
            timer.start()
            try:
                with self.assertRaises(queue.InterruptedRun):
                    queue.BatchQueue(config, self.logger(), stop_event).run()
            finally:
                timer.cancel()
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state["projects"]["slow.sammie"]["status"], "interrupted")
            self.assertGreaterEqual(state["projects"]["slow.sammie"]["attempts"], 1)
            self.assertEqual(state["queue"]["terminal_state"], "interrupted")
            aggregate_json = json.loads(
                (fixture.outputs / "resumen_cola.json").read_text(encoding="utf-8")
            )
            self.assertEqual(aggregate_json["terminal_state"], "interrupted")
            self.assertTrue(aggregate_json["terminal_message"])
            self.assertIn("interrump", (fixture.outputs / "resumen_cola.md").read_text(encoding="utf-8"))
            with socket.socket() as probe:
                self.assertNotEqual(probe.connect_ex((config.server.host, config.server.port)), 0)

    def test_interruption_during_project_load_is_prompt_and_stops_child(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-load-signal-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("slow-load.sammie",))
            config = queue.load_config(fixture.config_path)
            stop_event = threading.Event()
            timer = threading.Timer(0.8, stop_event.set)
            started = time.monotonic()
            timer.start()
            try:
                with self.assertRaises(queue.InterruptedRun):
                    queue.BatchQueue(config, self.logger(), stop_event).run()
            finally:
                timer.cancel()
            self.assertLess(time.monotonic() - started, 8)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state["projects"]["slow-load.sammie"]["status"], "interrupted")
            with socket.socket() as probe:
                self.assertNotEqual(probe.connect_ex((config.server.host, config.server.port)), 0)

    def test_retry_restarts_dirty_server_and_second_attempt_completes(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-retry-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("retry.sammie",))
            config = queue.load_config(fixture.config_path)
            summary = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(summary.discovered, 1)
            self.assertEqual(summary.completed, 1)
            self.assertEqual(summary.failed, 0)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            record = state["projects"]["retry.sammie"]
            self.assertEqual(record["attempts"], 2)
            self.assertEqual(record["status"], "completed")
            self.assertGreater(record["processing_seconds_this_run"], 0)
            aggregate = json.loads(
                (fixture.outputs / "resumen_cola.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                aggregate["processing_seconds_this_run"],
                record["processing_seconds_this_run"],
            )
            self.assertTrue((fixture.outputs / "retry" / "reporte.txt").is_file())

    def test_settings_write_has_a_negative_readback_control(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-readback-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("ignore-settings.sammie",))
            fixture.data["reintentos_trabajo"] = 0
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            summary = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(summary.discovered, 1)
            self.assertEqual(summary.completed, 0)
            self.assertEqual(summary.failed, 1)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertIn("no confirmo", state["projects"]["ignore-settings.sammie"]["error"])
            self.assertFalse((fixture.outputs / "ignore-settings").exists())

    def test_export_metadata_has_negative_controls(self):
        for project_name, error in (
            ("invalid-sequence-metadata.sammie", "no confirmo una secuencia"),
            ("invalid-path-metadata.sammie", "primer frame PNG"),
            ("invalid-folder-metadata.sammie", "folder invalido"),
            ("invalid-count-metadata.sammie", "reporto 2 frames"),
        ):
            with self.subTest(project=project_name):
                with tempfile.TemporaryDirectory(prefix="sammie-queue-metadata-") as folder:
                    fixture = QueueFixture(Path(folder), project_names=(project_name,))
                    fixture.data["reintentos_trabajo"] = 0
                    fixture.write_config()
                    config = queue.load_config(fixture.config_path)

                    summary = queue.BatchQueue(
                        config, self.logger(), threading.Event()
                    ).run()

                    self.assertEqual(summary.completed, 0)
                    self.assertEqual(summary.failed, 1)
                    state = json.loads(config.state_file.read_text(encoding="utf-8"))
                    self.assertIn(error, state["projects"][project_name]["error"])
                    self.assertFalse((fixture.outputs / Path(project_name).stem).exists())

    def test_project_load_rejects_an_unrecognized_saved_sam_model(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-invalid-sam-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("invalid-sam-model.sammie",))
            fixture.data["reintentos_trabajo"] = 0
            fixture.write_config()
            config = queue.load_config(fixture.config_path)

            summary = queue.BatchQueue(config, self.logger(), threading.Event()).run()

            self.assertEqual(summary.completed, 0)
            self.assertEqual(summary.failed, 1)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertIn(
                "sam_model admitido",
                state["projects"]["invalid-sam-model.sammie"]["error"],
            )
            self.assertFalse((fixture.outputs / "invalid-sam-model").exists())

    def test_project_changed_during_render_is_not_promoted_or_marked_complete(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-project-change-") as folder:
            fixture = QueueFixture(
                Path(folder), project_names=("changes-during-render.sammie",)
            )
            fixture.data["reintentos_trabajo"] = 0
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            original_hash = queue.hash_file(fixture.projects / "changes-during-render.sammie")

            summary = queue.BatchQueue(config, self.logger(), threading.Event()).run()

            self.assertEqual(summary.completed, 0)
            self.assertEqual(summary.failed, 1)
            self.assertNotEqual(
                queue.hash_file(fixture.projects / "changes-during-render.sammie"),
                original_hash,
            )
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertIn("cambio durante", state["projects"]["changes-during-render.sammie"]["error"])
            self.assertFalse((fixture.outputs / "changes-during-render").exists())

    def test_resume_rejects_completed_output_when_report_is_missing(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-report-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.sammie",))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(first.completed, 1)
            (fixture.outputs / "shot" / "reporte.txt").unlink()
            second = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(second.completed, 0)
            self.assertEqual(second.failed, 1)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertIn("reporte.txt", state["projects"]["shot.sammie"]["error"])

    def test_real_sigint_returns_130_persists_interruption_and_reaps_server(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-real-sigint-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("slow.sammie",))
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "roto_render_queue" / "main.py"),
                    "--config",
                    str(fixture.config_path),
                ],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            state_path = fixture.config_path.parent / "estado.json"
            output = ""
            try:
                deadline = time.monotonic() + 10
                running_seen = False
                while time.monotonic() < deadline and process.poll() is None:
                    if state_path.exists():
                        try:
                            state = json.loads(state_path.read_text(encoding="utf-8"))
                        except json.JSONDecodeError:
                            time.sleep(0.02)
                            continue
                        record = state.get("projects", {}).get("slow.sammie", {})
                        if record.get("status") == "running":
                            running_seen = True
                            break
                    time.sleep(0.02)
                self.assertTrue(running_seen, "La prueba no alcanzo un trabajo activo")
                process.send_signal(queue.signal.SIGINT)
                output, _ = process.communicate(timeout=20)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)
            self.assertEqual(process.returncode, 130, output)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["projects"]["slow.sammie"]["status"], "interrupted")
            with socket.socket() as probe:
                self.assertNotEqual(
                    probe.connect_ex(("127.0.0.1", fixture.data["servidor_samosa"]["puerto"])),
                    0,
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
