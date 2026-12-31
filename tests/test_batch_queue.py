import ast
import dataclasses
import errno
import json
import logging
import os
import re
import shutil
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
from roto_render_queue import messages


ROOT = Path(__file__).resolve().parents[1]
FAKE_SAMMIE = ROOT / "tests" / "fixtures" / "fake_sammie"
queue.SETTLE_SECONDS = 0.2


def wait_until(condition, seconds=15):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("It took too long")
        time.sleep(0.02)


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
        raise RuntimeError(f"Could not create the test PNG: {path}")


class QueueFixture:
    def __init__(self, root: Path, project_names=("b/project.sammie", "a/project.sammie")):
        self.root = root
        self.projects = root / "projects"
        self.outputs = root / "outputs"
        self.sammie = root / "stable-sammie"
        self.config_path = root / "configuration" / "config.yaml"
        self.projects.mkdir(parents=True)
        shutil.copytree(FAKE_SAMMIE, self.sammie)
        (self.sammie / ".venv" / "bin").mkdir(parents=True)
        os.symlink(sys.executable, self.sammie / ".venv" / "bin" / "python")
        for name in project_names:
            project = self.projects / name
            project.parent.mkdir(parents=True, exist_ok=True)
            project.write_bytes(("project:" + name).encode("utf-8"))
        self.config_path.parent.mkdir(parents=True)
        self.data = {
            "input_dir": str(self.projects),
            "output_dir": str(self.outputs),
            "sammie_path": str(self.sammie),
            "selection": {"text": "person"},
            "settings": {"sam_model": "Large", "grow": 18, "matany_model": "VideoMaMa"},
            "job_retries": 1,
            "state_file": "state.json",
            "log_file": "queue.log",
        }
        self.write_config()

    def write_config(self):
        self.config_path.write_text(yaml.safe_dump(self.data, sort_keys=False), encoding="utf-8")


class ConfigAndDiscoveryTests(unittest.TestCase):
    def test_config_is_strict_and_translates_the_selection(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-config-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot/project.sammie",))
            fixture.data["selection"] = {"text": "person", "objects": "largest", "expected": 1, "threshold": 0.4}
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            self.assertEqual(
                config.selection, {"text": "person", "objects": "largest", "expected": 1, "threshold": 0.4}
            )
            self.assertEqual(config.state_file, fixture.config_path.parent / "state.json")
            self.assertEqual(config.log_file, fixture.config_path.parent / "queue.log")
            self.assertEqual(config.python, fixture.sammie / ".venv" / "bin" / "python")

            good = dict(fixture.data)
            for key, value, error in (
                ("unknown_key", True, "not allowed"),
                ("servidor_samosa", {}, "Samosa version"),
                ("selection", {}, "text is required"),
                ("selection", {"text": "person", "objects": "one"}, "all, largest"),
                ("selection", {"text": "person", "objects": True}, "all, largest"),
                ("selection", {"text": "person", "threshold": 1}, "less than 1"),
                ("selection", {"text": "person", "expected": 0}, "more than zero"),
                ("exceptions", [{"selection": {}}], "missing: pattern"),
                ("exclude", "*.mov", "list of texts"),
                ("outputs", ["combined", "tiff"], "one or more of"),
                ("outputs", [], "one or more of"),
                ("sammie_path", str(fixture.projects), "sammie/headless.py"),
            ):
                with self.subTest(key=key, value=value):
                    fixture.data = {**good, key: value}
                    fixture.write_config()
                    with self.assertRaisesRegex(queue.ConfigError, error):
                        queue.load_config(fixture.config_path)

    def test_last_matching_exception_wins_and_projects_keep_their_settings(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-exceptions-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("day/a.mov", "day/b.mov", "c.sammie"))
            fixture.data["exceptions"] = [
                {"pattern": "day/*", "selection": {"text": "car"}, "settings": {"grow": 0}},
                {"pattern": "day/b.mov", "selection": {"expected": 2}, "settings": {"grow": 5}},
            ]
            fixture.write_config()
            clips = {p.identifier: p for p in queue.discover_projects(queue.load_config(fixture.config_path))}
            self.assertEqual(clips["day/a.mov"].selection, {"text": "car"})
            self.assertEqual(clips["day/a.mov"].settings["grow"], 0)
            self.assertEqual(clips["day/b.mov"].selection, {"text": "car", "expected": 2})
            self.assertEqual(
                clips["day/b.mov"].settings, {"sam_model": "Large", "grow": 5, "matany_model": "VideoMaMa"}
            )
            self.assertEqual(clips["c.sammie"].settings, {})
            self.assertEqual(len({clip.fingerprint() for clip in clips.values()}), 3)

            config = queue.load_config(fixture.config_path, "MatAnyone2")
            for clip in queue.discover_projects(config):
                self.assertEqual(clip.settings["matany_model"], "MatAnyone2")

    def test_scan_finds_videos_prefers_the_saved_project_and_applies_exclusions(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-videos-") as folder:
            fixture = QueueFixture(Path(folder), project_names=(
                "one.mov", "one.sammie", "two.MP4", "two-Matting-Alpha.mov", "notes.txt", ".hidden.mov",
            ))
            fixture.data["exclude"] = ["*-Matting-*"]
            fixture.write_config()
            projects = queue.discover_projects(queue.load_config(fixture.config_path))
            self.assertEqual([p.identifier for p in projects], ["one.sammie", "two.MP4"])

    def test_scan_rejects_outputs_that_collide_or_nest(self):
        for names, error in (
            (("one.mov", "one.mp4"), "same output"),
            (("one.mov", "one/two.mov"), "would be inside"),
            (("preview/one.mov",), "reserved"),
        ):
            with self.subTest(names=names), tempfile.TemporaryDirectory(prefix="sammie-queue-nest-") as folder:
                fixture = QueueFixture(Path(folder), project_names=names)
                with self.assertRaisesRegex(queue.QueueError, error):
                    queue.discover_projects(queue.load_config(fixture.config_path))

    def test_scan_has_positive_control_is_sorted_and_preserves_relative_hierarchy(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-scan-") as folder:
            fixture = QueueFixture(Path(folder))
            config = queue.load_config(fixture.config_path)
            projects = queue.discover_projects(config)
            self.assertGreaterEqual(len(projects), 2)
            self.assertEqual([project.identifier for project in projects], [
                "a/project.sammie", "b/project.sammie"
            ])
            self.assertEqual(projects[0].output_dir, fixture.outputs / "a" / "project")
            self.assertEqual(projects[1].output_dir, fixture.outputs / "b" / "project")

    def test_scan_keeps_a_symlink_as_a_problem_instead_of_leaving_the_census_vacuous(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-symlink-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("real/project.sammie",))
            os.symlink(fixture.projects / "real" / "project.sammie", fixture.projects / "link.sammie")
            projects = queue.discover_projects(queue.load_config(fixture.config_path))
            self.assertEqual([p.identifier for p in projects], ["link.sammie", "real/project.sammie"])
            self.assertRegex(projects[0].problem, "Symlink")
            self.assertIsNone(projects[1].problem)

    def test_hidden_folders_and_recycle_bins_are_not_clips_and_linked_folders_are_told(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-hidden-") as folder:
            fixture = QueueFixture(Path(folder), project_names=(
                "a.mov", ".Trash-1000/files/deleted.mov", "$RECYCLE.BIN/old.mov", "day/.cache/b.mov", "day/c.mov"))
            other = Path(folder) / "other"
            other.mkdir()
            (other / "d.mov").write_bytes(b"d")
            os.symlink(other, fixture.projects / "linked")
            warnings = []
            projects = queue.discover_projects(queue.load_config(fixture.config_path), warnings.append)
            self.assertEqual([p.identifier for p in projects], ["a.mov", "day/c.mov"])
            self.assertEqual(len(warnings), 1)
            self.assertIn("linked", warnings[0])

    def test_a_name_with_brackets_is_also_a_pattern_of_itself(self):
        self.assertTrue(queue._matches("shot[1].mov", ("shot[1].mov",)))
        self.assertTrue(queue._matches("shot1.mov", ("shot[1].mov",)))
        self.assertFalse(queue._matches("shot2.mov", ("shot[1].mov",)))


class ModesAndManualSelectionTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("sammie_batch_queue.manual_tests")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        folder = tempfile.TemporaryDirectory(prefix="sammie-queue-manual-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        display = mock.patch.dict(os.environ, {"DISPLAY": ":99"})
        display.start()
        self.addCleanup(display.stop)

    def fixture(self, *names, **data):
        self.queue = QueueFixture(self.folder, project_names=names)
        self.queue.data.update(data)
        self.queue.write_config()
        return self.queue

    def batch(self, model=None, **options):
        config = queue.load_config(self.queue.config_path, model)
        return queue.BatchQueue(config, self.logger, threading.Event(), **options)

    def counts(self, summary):
        return summary.completed, summary.skipped, summary.failed, summary.review

    def record(self, name):
        return json.loads((self.queue.config_path.parent / "state.json").read_text())["projects"][name]

    def test_mode_chooses_the_inputs(self):
        fixture = self.fixture("both.mov", "both.sammie", "video.mov", "project.sammie")
        for mode, expected in (
            ("mixed", ["both.sammie", "project.sammie", "video.mov"]),
            ("projects", ["both.sammie", "project.sammie"]),
            ("auto", ["both.mov", "video.mov"]),
        ):
            fixture.data["mode"] = mode
            fixture.write_config()
            clips = queue.discover_projects(queue.load_config(fixture.config_path))
            self.assertEqual([clip.identifier for clip in clips], expected)
        for mode in ("other", ["auto"]):
            fixture.data["mode"] = mode
            fixture.write_config()
            with self.assertRaisesRegex(queue.ConfigError, "mode must be"):
                queue.load_config(fixture.config_path)

    def test_projects_mode_needs_no_text_and_leaves_projects_without_points(self):
        fixture = self.fixture("shot.sammie", "no-points.sammie", mode="projects")
        del fixture.data["selection"], fixture.data["settings"]
        fixture.write_config()
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 1))
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 1))

    def test_a_project_without_points_is_searched_after_going_back_to_mixed(self):
        fixture = self.fixture("shot.sammie", "no-points.sammie", mode="projects")
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 1))
        fixture.data["mode"] = "mixed"
        fixture.write_config()
        self.assertEqual(self.counts(self.batch().run()), (1, 1, 0, 0))

    def test_finished_clips_are_remembered_after_trying_other_settings(self):
        self.fixture("shot.mov")
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 0))
        for model in ("MatAnyone2", "MatAnyone"):
            self.assertEqual(self.counts(self.batch(model).run()), (0, 0, 1, 0))
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 0))

    def test_a_replaced_output_is_not_taken_for_the_previous_one(self):
        fixture = self.fixture("shot.mov")
        self.batch().run()
        shutil.rmtree(fixture.outputs / "shot")
        self.assertEqual(self.counts(self.batch("MatAnyone2").run()), (1, 0, 0, 0))
        self.assertEqual(self.counts(self.batch().run()), (0, 0, 1, 0))

    def test_only_and_redo(self):
        fixture = self.fixture("a/one.mov", "b/two.mov")
        self.assertEqual(self.counts(self.batch(only=("a/*",)).run()), (1, 0, 0, 0))
        self.assertEqual(self.counts(self.batch().run()), (1, 1, 0, 0))
        (fixture.outputs / "a" / "one" / "report.txt").write_text("the first one")
        self.assertEqual(self.counts(self.batch(redo=("a/*",)).run()), (1, 1, 0, 0))
        reports = list((fixture.outputs / "replaced").rglob("report.txt"))
        self.assertEqual([path.read_text() for path in reports], ["the first one"])
        self.assertEqual(self.counts(self.batch("MatAnyone2", redo=("b/*",)).run()), (1, 0, 1, 0))
        for options in ({"only": ("z*",)}, {"redo": ("z*",)}):
            with self.assertRaisesRegex(queue.ConfigError, "No clip matches"):
                self.batch(**options).run()

    def while_rendering(self, action):
        """Do something when the first clip starts to render."""
        real_run = queue.SammieRunner.run
        actions = [action]

        def run(*args):
            if actions:
                actions.pop()()
            return real_run(*args)

        return mock.patch.object(queue.SammieRunner, "run", run)

    def test_clips_added_or_replaced_while_rendering_are_rendered_too(self):
        fixture = self.fixture("a.sammie", "b.sammie")

        def change():
            (fixture.projects / "0-new.sammie").write_bytes(b"new")
            (fixture.projects / "b.sammie").write_bytes(b"other points")
            (fixture.projects / ".half.sammie").write_bytes(b"still being saved")

        with self.while_rendering(change):
            self.assertEqual(self.counts(self.batch().run()), (3, 0, 0, 0))
        self.assertEqual(self.record("b.sammie")["attempts"], 1)
        self.assertEqual(self.record("b.sammie")["project_hash"],
                         queue.hash_file(fixture.projects / "b.sammie"))
        self.assertEqual(self.counts(self.batch().run()), (0, 3, 0, 0))

    def test_watch_goes_on_with_new_clips_and_after_errors(self):
        self.fixture("a.sammie", mode="projects")
        done = self.queue.outputs
        batch = self.batch(watch=True)
        self.addCleanup(batch.stop_event.set)  # so that a failure here does not leave the thread for ever
        errors = []
        with mock.patch.multiple(queue, WATCH_SECONDS=0.05, WATCH_RETRY_SECONDS=0.05):
            thread = threading.Thread(target=lambda: self.assertRaises(queue.InterruptedRun, batch.run))
            thread.start()
            wait_until(lambda: (done / "queue_summary.md").exists())
            runs = batch.state.data["queue"]["run_id"]
            time.sleep(0.4)
            self.assertEqual(batch.state.data["queue"]["run_id"], runs)  # Waiting does not write anything
            link = self.queue.projects / "link.sammie"
            with mock.patch.object(batch.logger, "error", lambda *args: errors.append(args)):
                link.symlink_to("a.sammie")
                wait_until(lambda: errors)
                time.sleep(0.3)
                self.assertEqual(len(errors), 1)
                link.unlink()
            (self.queue.projects / "b.sammie").write_bytes(b"b")
            wait_until(lambda: (done / "b" / "report.txt").exists()
                       # "failed" if the link was seen just before it was deleted
                       and batch.state.data["queue"]["terminal_state"] in ("complete", "failed"))
            batch.stop_event.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.record("a.sammie")["attempts"], 1)

    def test_only_also_applies_to_the_clips_added_while_rendering(self):
        fixture = self.fixture("a.sammie")
        with self.while_rendering(lambda: (fixture.projects / "z.sammie").write_bytes(b"new")):
            self.assertEqual(self.counts(self.batch(only=("a*",)).run()), (1, 0, 0, 0))

    def test_a_file_being_copied_is_waited_for(self):
        fixture = self.fixture("a.sammie")
        path = fixture.projects / "copied.sammie"

        def copy():
            path.write_bytes(b"0")

            def grow():
                for _ in range(8):
                    time.sleep(0.1)
                    with path.open("ab") as handle:
                        handle.write(b"0")

            thread = threading.Thread(target=grow)
            thread.start()
            self.addCleanup(thread.join)

        with self.while_rendering(copy), mock.patch.object(queue, "SETTLE_SECONDS", 0.5):
            self.assertEqual(self.counts(self.batch().run()), (2, 0, 0, 0))
        self.assertEqual(self.record("copied.sammie")["attempts"], 1)
        self.assertEqual(self.record("copied.sammie")["project_hash"], queue.hash_file(path))

    def test_redo_changed_only_renders_again_what_changed(self):
        fixture = self.fixture("a.sammie", "b.sammie")
        self.batch().run()
        (fixture.outputs / "a" / "report.txt").write_text("the first one")
        (fixture.projects / "a.sammie").write_bytes(b"other points")
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 1, 0))
        self.assertEqual(self.counts(self.batch(redo_changed=True).run()), (1, 1, 0, 0))
        reports = list((fixture.outputs / "replaced").rglob("report.txt"))
        self.assertEqual([path.read_text() for path in reports], ["the first one"])
        self.assertEqual(self.counts(self.batch(redo_changed=True).run()), (0, 2, 0, 0))
        # Other settings are not another input
        self.assertEqual(self.counts(self.batch("MatAnyone2", redo_changed=True).run()), (0, 0, 2, 0))

    def test_status_of_each_clip(self):
        fixture = self.fixture("a.sammie", "no-points.sammie", mode="projects", language="es")
        self.addCleanup(messages.set_language, "en")
        config = queue.load_config(fixture.config_path)

        def clips():
            return {clip["name"]: clip["status"] for clip in queue.queue_status(config)["clips"]}

        self.assertEqual(clips(), {"a.sammie": "pending", "no-points.sammie": "pending"})
        self.assertFalse(config.state_file.exists())
        seen = []
        with self.while_rendering(lambda: seen.append(queue.queue_status(config))):
            self.batch().run()
        self.assertEqual((seen[0]["running"], seen[0]["pid"], seen[0]["state"]), (True, os.getpid(), "running"))
        self.assertEqual(seen[0]["clips"][0]["status"], "running")
        self.assertEqual(self.record("a.sammie")["stage"], "loading")

        before = config.state_file.read_bytes()
        self.assertEqual(clips(), {"a.sammie": "completed", "no-points.sammie": "review"})
        status = queue.queue_status(config)
        self.assertEqual((status["running"], status["state"]), (False, "review"))
        self.assertEqual(status["input_dir"], str(fixture.projects))
        os.utime(fixture.projects / "a.sammie", (time.time() + 5,) * 2)
        self.assertEqual(clips()["a.sammie"], "changed")
        self.assertEqual(config.state_file.read_bytes(), before)

        # A queue that was killed does not look as if it was still running
        state = json.loads(before)
        state["queue"]["terminal_state"] = state["projects"]["no-points.sammie"]["status"] = "running"
        config.state_file.write_text(json.dumps(state))
        self.assertEqual(queue.queue_status(config)["state"], "interrupted")
        self.assertEqual(clips()["no-points.sammie"], "interrupted")
        config.state_file.write_text("{")
        with self.assertRaises(queue.QueueError):
            queue.queue_status(config)

    def test_status_from_the_command_line_only_prints_json(self):
        fixture = self.fixture("a.sammie")
        command = [sys.executable, str(ROOT / "roto_render_queue" / "main.py"), "--status", "--config"]
        done = subprocess.run([*command, str(fixture.config_path)], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(json.loads(done.stdout)["clips"][0]["name"], "a.sammie")
        self.assertEqual([path.name for path in fixture.config_path.parent.iterdir()], ["config.yaml"])
        done = subprocess.run([*command, "/nowhere.yaml"], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertIn("ERROR", done.stderr)

    def test_alternative_texts(self):
        fixture = self.fixture("shot.mov", selection={"text": ["person ", "dancer"]})
        self.batch().run()
        self.assertIn("person / dancer", (fixture.outputs / "shot" / "report.txt").read_text())
        for text in ([], ["person", ""], ["person", 3]):
            fixture.data["selection"] = {"text": text}
            fixture.write_config()
            with self.assertRaises(queue.ConfigError):
                queue.load_config(fixture.config_path)

    def test_the_doubtful_clips_are_selected_by_hand_and_rendered(self):
        fixture = self.fixture("good.mov", "nobody2.mov", "skip.mov", "broken.mov", "window-closed.mov", language="es")
        self.addCleanup(messages.set_language, "en")
        before = {path: path.read_bytes() for path in fixture.projects.iterdir()}
        self.assertEqual(self.batch().select(()), 3)
        job = json.loads((fixture.sammie / "last_selection.json").read_text())
        self.assertEqual(job["language"], "es")
        self.assertEqual([clip["name"] for clip in job["clips"]],
                         ["broken.mov", "nobody2.mov", "skip.mov", "window-closed.mov"])
        self.assertEqual(job["clips"][1]["reason"], "Nothing was found")
        self.assertEqual(len(job["clips"][1]["points"]), 1)
        saved = json.loads((fixture.outputs / "selections" / "nobody2.mov.json").read_text())
        self.assertEqual(len(saved["points"]), 2)
        self.assertEqual({path: path.read_bytes() for path in fixture.projects.iterdir()}, before)
        self.assertEqual(list((fixture.outputs / ".staging").iterdir()), [])

        self.assertEqual(self.counts(self.batch().run()), (2, 0, 0, 3))
        self.assertIn("a mano", (fixture.outputs / "nobody2" / "report.txt").read_text())
        # The finished clips are not asked about again
        self.batch().select(())
        job = json.loads((fixture.sammie / "last_selection.json").read_text())
        self.assertEqual(len(job["clips"]), 3)

    def test_a_selection_is_not_used_if_the_input_changed(self):
        fixture = self.fixture("nobody2.mov")
        self.assertEqual(self.batch().select(()), 0)
        (fixture.projects / "nobody2.mov").write_bytes(b"another take")
        self.assertEqual(self.counts(self.batch().run()), (0, 0, 0, 1))
        self.assertIn("Select it again", self.record("nobody2.mov")["error"])
        self.assertEqual(self.batch().select(()), 0)
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 0))

        # The finished output stays in its place if it cannot be rendered again
        (fixture.projects / "nobody2.mov").write_bytes(b"third take")
        self.assertEqual(self.counts(self.batch(redo=("nobody2*",)).run()), (0, 0, 0, 1))
        self.assertTrue((fixture.outputs / "nobody2" / "report.txt").exists())
        self.assertFalse((fixture.outputs / "replaced").exists())

        (fixture.outputs / "selections" / "nobody2.mov.json").write_text("{}")
        with self.assertRaisesRegex(queue.QueueError, "cannot be read"):
            self.batch().run()

    def test_a_good_clip_can_be_selected_by_hand_with_a_pattern(self):
        fixture = self.fixture("good.mov", "other.mov")
        self.batch().run()
        self.assertEqual(self.batch().select(("good*",)), 0)
        self.assertTrue((fixture.outputs / "selections" / "good.mov.json").exists())
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 1, 0))
        self.assertIn("--redo", self.record("good.mov")["error"])
        self.assertEqual(self.counts(self.batch(redo=("good*",)).run()), (1, 1, 0, 0))

    def test_what_was_saved_is_kept_if_the_window_dies(self):
        fixture = self.fixture("a/nobody2.mov", "b/die.mov")
        with self.assertRaises(queue.QueueError):
            self.batch().select(())
        self.assertTrue((fixture.outputs / "selections" / "a" / "nobody2.mov.json").exists())

    def test_selecting_needs_a_display_and_a_sammie_that_can_do_it(self):
        fixture = self.fixture("nobody.mov")
        with mock.patch.dict(os.environ):
            os.environ.pop("DISPLAY", None)
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaisesRegex(queue.QueueError, "no display"):
                self.batch().select(())
        (fixture.sammie / "sammie" / "select_points.py").unlink()
        with self.assertRaisesRegex(queue.ConfigError, "select_points.py is missing"):
            self.batch().select(())

    def test_command_line(self):
        fixture = self.fixture("good.mov", "nobody2.mov")
        config = ["--config", str(fixture.config_path)]
        for options in (["--preview", "--select"], ["--render"], ["--redo", "a", "--preview"],
                        ["--redo", "a", "--select"], ["--redo-changed", "--preview"], ["--status", "--preview"]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                queue.parse_args(config + options)
        done = subprocess.run(
            [sys.executable, str(ROOT / "roto_render_queue" / "main.py"), *config, "--select", "--render"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((fixture.outputs / "nobody2" / "report.txt").exists())
        self.assertTrue((fixture.outputs / "good" / "report.txt").exists())


class RobustnessTests(unittest.TestCase):
    """One bad file, or another queue, does not stop or damage the rest."""

    setUp = ModesAndManualSelectionTests.setUp
    fixture = ModesAndManualSelectionTests.fixture
    batch = ModesAndManualSelectionTests.batch
    counts = ModesAndManualSelectionTests.counts
    record = ModesAndManualSelectionTests.record

    def age(self, path, seconds=60):
        """As if it had been written some time ago."""
        then = time.time() - seconds
        os.utime(path, (then, then))

    def summary(self):
        return json.loads((self.queue.outputs / "queue_summary.json").read_text(encoding="utf-8"))

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_a_file_without_permission_only_fails_itself_and_watch_notices_the_permission(self):
        fixture = self.fixture("a.mov", "b.mov", "c.mov")
        (fixture.projects / "b.mov").chmod(0)
        batch = self.batch()
        self.assertEqual(self.counts(batch.run()), (2, 0, 1, 0))
        self.assertIn("cannot be read", self.record("b.mov")["error"])
        self.assertEqual(batch._new_inputs(set()), [])
        (fixture.projects / "b.mov").chmod(0o644)
        self.assertEqual([p.identifier for p in batch._new_inputs(set())], ["b.mov"])
        self.assertEqual(self.counts(self.batch().run()), (1, 2, 0, 0))

    def test_links_and_names_that_are_not_utf8_only_fail_themselves(self):
        fixture = self.fixture("a.mov")
        os.symlink("/nowhere.mov", fixture.projects / "link.mov")
        with open(os.fsencode(fixture.projects) + b"/ni\xf1o.mov", "wb") as handle:
            handle.write(b"x")
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 2, 0))
        page = self.batch().preview()
        self.assertEqual(page[1], 2)
        clips = queue.queue_status(queue.load_config(fixture.config_path))["clips"]
        self.assertEqual([(c["name"], c["status"]) for c in clips],
                         [("a.mov", "completed"), ("link.mov", "failed"), ("ni\ufffdo.mov", "failed")])
        json.dumps(clips, ensure_ascii=False).encode("utf-8")

    def test_two_queues_cannot_use_the_same_output_folder(self):
        fixture = self.fixture("a.mov")
        first = self.batch()
        rendering = fixture.outputs / ".staging" / "rendering"
        rendering.mkdir(parents=True)
        fixture.data["state_file"] = "another.json"
        fixture.write_config()
        with self.assertRaisesRegex(queue.QueueError, "using the output folder"):
            self.batch()
        self.assertTrue(rendering.exists())
        first.process_lock.release()
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 0))

    def test_a_network_folder_without_locks_can_be_used(self):
        self.fixture("a.mov")
        real = queue.fcntl.flock

        def flock(fd, operation):
            if os.readlink(f"/proc/self/fd/{fd}").endswith(".queue.lock"):
                raise OSError(errno.ENOLCK, "No locks available")
            real(fd, operation)

        with mock.patch.object(queue.fcntl, "flock", flock):
            self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 0))

    def test_two_configurations_can_share_the_state_file(self):
        fixture = self.fixture("a.mov")
        first = dict(fixture.data)
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 0))
        other = fixture.root / "other"
        other.mkdir()
        (other / "a.mov").write_bytes(b"another clip with the same name")
        fixture.data = {**first, "input_dir": str(other), "output_dir": str(fixture.root / "other-outputs")}
        fixture.write_config()
        status = queue.queue_status(queue.load_config(fixture.config_path))
        self.assertEqual(status["clips"][0]["status"], "pending")
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 0, 0))
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 0))
        fixture.data = first
        fixture.write_config()
        status = queue.queue_status(queue.load_config(fixture.config_path))
        self.assertEqual(status["clips"][0]["status"], "completed")
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 0))

    def test_the_output_folder_can_be_moved(self):
        fixture = self.fixture("a.mov")
        self.batch().run()
        moved = fixture.root / "moved"
        fixture.outputs.rename(moved)
        fixture.data["output_dir"] = str(moved)
        fixture.write_config()
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 0))

    def test_files_of_the_system_do_not_spoil_a_finished_output(self):
        fixture = self.fixture("a.mov")
        self.batch().run()
        (fixture.outputs / "a" / ".DS_Store").write_bytes(b"x")
        (fixture.outputs / "a" / "combined" / "Thumbs.db").write_bytes(b"x")
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 0))
        (fixture.outputs / "a" / "combined" / "notes.txt").write_bytes(b"x")
        self.assertEqual(self.counts(self.batch().run()), (0, 0, 1, 0))

    def test_what_did_not_change_is_not_read_again(self):
        fixture = self.fixture("a.mov")
        self.age(fixture.projects / "a.mov")
        self.batch().run()
        with mock.patch.object(queue, "validate_sequence", side_effect=AssertionError), \
                mock.patch.object(queue, "hash_file", side_effect=AssertionError):
            self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 0))
        frame = next((fixture.outputs / "a" / "combined").iterdir())
        frame.write_bytes(b"damaged")
        self.assertEqual(self.counts(self.batch().run()), (0, 0, 1, 0))
        self.assertIn("Unreadable PNG", self.record("a.mov")["error"])
        # The same size and another date
        (fixture.projects / "a.mov").write_bytes((fixture.projects / "a.mov").read_bytes()[::-1])
        self.assertEqual(self.counts(self.batch(redo_changed=True).run()), (0, 0, 1, 0))

    def test_an_input_written_just_now_is_always_read(self):
        self.fixture("a.mov")
        self.batch().run()
        with mock.patch.object(queue, "hash_file", side_effect=queue.hash_file) as hashed:
            self.batch().run()
        hashed.assert_called_once()

    def test_json_that_is_not_an_object_is_an_error_of_the_clip(self):
        fixture = self.fixture("a.mov", "b.mov")
        script = fixture.sammie / "sammie" / "headless.py"
        text = script.read_text(encoding="utf-8")
        line = '    emit(event="progress", stage="loading", percent=0)\n'
        self.assertIn(line, text)
        script.write_text(text.replace(line, line + '    if name == "a":\n        print(123, flush=True)\n'))
        fixture.data["job_retries"] = 0
        fixture.write_config()
        self.assertEqual(self.counts(self.batch().run()), (1, 0, 1, 0))
        self.assertIn("Invalid message", self.record("a.mov")["error"])

    def test_the_summary_counts_skipped_and_recovered_clips_and_not_the_pauses(self):
        fixture = self.fixture("a.mov", "nobody.mov")
        self.batch().run()
        state_path = fixture.config_path.parent / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        hour = "2020-01-01T10:00:00+00:00"
        # It stopped an instant after moving the output to its place, and an hour ago
        state["projects"]["a.mov"].update(status="running", started_at=hour, frame_count=0, total_bytes=0)
        state["queue"].update(terminal_state="running", started_at=hour, last_started_at=hour, wall_clock_before=0)
        state["updated_at"] = "2020-01-01T10:00:05+00:00"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.counts(self.batch().run()), (0, 1, 0, 1))
        report = self.summary()
        self.assertEqual((report["projects_skipped"], report["projects_recovered"]), (1, 1))
        self.assertEqual(report["frames_available_current"], 3)
        self.assertGreater(report["total_bytes"], 0)
        self.assertTrue(5 <= report["wall_clock_seconds"] < 60, report["wall_clock_seconds"])
        self.assertLess(self.record("a.mov")["processing_seconds"], 60)

    def test_the_logs_are_rotated(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-logs-") as folder, \
                mock.patch.object(queue, "LOG_BYTES", 10):
            path = Path(folder) / "queue.log"
            for number in range(6):
                queue._rotate_log(path)
                path.write_text(f"{number} is a long line")
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()),
                             ["queue.log", "queue.log.1", "queue.log.2", "queue.log.3"])
            self.assertTrue((Path(folder) / "queue.log.1").read_text().startswith("4"))


class LanguageTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(messages.set_language, "en")

    def test_every_message_has_a_spanish_version_with_the_same_values(self):
        calls = [
            node for name in ("main.py", "worker.py", "job_folder.py", "availability.py")
            for node in ast.walk(ast.parse((ROOT / "roto_render_queue" / name).read_text(encoding="utf-8")))
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("tr", "JobFolderError")
            and isinstance(node.args[0], ast.Constant)  # The worker translates the errors of JobFolderError
        ]
        self.assertGreater(len(calls), 100)
        used = set()
        for call in calls:
            text = ast.literal_eval(call.args[0])
            used.add(text)
            fields = set(re.findall(r"\{(\w+)", text))
            with self.subTest(text=text):
                self.assertEqual(fields, {keyword.arg for keyword in call.keywords})
        self.assertEqual(used, set(messages.SPANISH))
        for text, spanish in messages.SPANISH.items():
            with self.subTest(text=text):
                pattern = r"\{[^}]+\}"
                self.assertEqual(sorted(re.findall(pattern, text)), sorted(re.findall(pattern, spanish)))
                # The logger fills these in order
                pattern = r"%[.\d]*[sdf]"
                self.assertEqual(re.findall(pattern, text), re.findall(pattern, spanish))

    def test_both_example_configurations_differ_only_in_language(self):
        english, spanish = (
            yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
            for name in ("config.example.yaml", "config.example.es.yaml")
        )
        self.assertEqual((english.pop("language"), spanish.pop("language")), ("en", "es"))
        for example in (english, spanish):
            for key in ("input_dir", "output_dir", "sammie_path"):
                self.assertTrue(example.pop(key).startswith("/"))
        self.assertEqual(english, spanish)
        with tempfile.TemporaryDirectory(prefix="sammie-queue-example-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.mov",))
            paths = {key: fixture.data[key] for key in ("input_dir", "output_dir", "sammie_path")}
            fixture.data = {**english, **paths}
            fixture.write_config()
            self.assertEqual(queue.load_config(fixture.config_path).selection["threshold"], 0.35)

    def test_the_language_applies_to_errors_reports_and_preview(self):
        logger = logging.getLogger("sammie_batch_queue.language_tests")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        with tempfile.TemporaryDirectory(prefix="sammie-queue-language-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.mov", "nobody.mov"))
            fixture.data["language"] = "es"
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            page, _ = queue.BatchQueue(config, logger, threading.Event()).preview()
            text = page.read_text(encoding="utf-8")
            self.assertIn('<html lang="es">', text)
            self.assertIn("Revisar", text)
            summary = queue.BatchQueue(config, logger, threading.Event()).run()
            self.assertEqual((summary.completed, summary.review), (1, 1))
            self.assertIn("Dimensiones: 64x48", (fixture.outputs / "shot" / "report.txt").read_text(encoding="utf-8"))
            text = (fixture.outputs / "queue_summary.md").read_text(encoding="utf-8")
            self.assertIn("1 completados", text)
            self.assertIn("Hay planos por revisar", text)

            # The language does not change the result, so nothing is repeated
            fixture.data["language"] = "en"
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            again = queue.BatchQueue(config, logger, threading.Event()).run()
            self.assertEqual((again.completed, again.skipped, again.review), (0, 1, 1))

            fixture.data["language"] = "fr"
            fixture.write_config()
            with self.assertRaisesRegex(queue.ConfigError, "en, es"):
                queue.load_config(fixture.config_path)

    def test_the_first_configurations_in_spanish_still_work(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-old-names-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.mov",))
            fixture.data.update(
                selection={"text": "person", "objects": "largest", "expected": 1, "threshold": 0.4},
                outputs=["combined", "separate"], exclude=["*-Matting-*"], stall_timeout=60,
                exceptions=[{"pattern": "shot*", "selection": {"objects": "all"}, "settings": {"grow": 0}}],
            )
            fixture.write_config()
            new = queue.load_config(fixture.config_path)
            fixture.data = {
                "directorio_base": str(fixture.projects),
                "directorio_salida_base": str(fixture.outputs),
                "ruta_sammie": str(fixture.sammie),
                "salidas": ["juntos", "separados"],
                "seleccion": {"texto": "person", "objetos": "mayor", "esperados": 1, "umbral": 0.4},
                "ajustes": {"sam_model": "Large", "grow": 18, "matany_model": "VideoMaMa"},
                "excepciones": [{"patron": "shot*", "seleccion": {"objetos": "todos"}, "ajustes": {"grow": 0}}],
                "excluir": ["*-Matting-*"],
                "reintentos_trabajo": 1,
                "tiempo_sin_progreso": 60,
                "archivo_estado": "state.json",
                "archivo_log": "queue.log",
            }
            fixture.write_config()
            old = queue.load_config(fixture.config_path)
            self.assertEqual(dataclasses.replace(old, language="en"), new)
            self.assertEqual(messages.tr("none"), "ninguno")

            del fixture.data["archivo_estado"]
            fixture.write_config()
            self.assertEqual(queue.load_config(fixture.config_path).state_file.name, "estado_cola.json")

            fixture.data["settings"] = {}
            fixture.write_config()
            with self.assertRaisesRegex(queue.ConfigError, "settings está repetida"):
                queue.load_config(fixture.config_path)

    def test_a_finished_output_with_the_old_report_name_is_accepted(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-old-report-") as folder:
            root = Path(folder)
            (root / "combined").mkdir()
            write_png(root / "combined" / "matte.0000.png")
            (root / "reporte.txt").write_text("Reporte de cola Sammie", encoding="utf-8")
            self.assertEqual(queue.validate_completed_output(root, ["combined"], 1, 64, 48).frame_count, 1)


class StateAndOutputTests(unittest.TestCase):
    def test_state_replace_failure_preserves_previous_json(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-state-") as folder:
            root = Path(folder)
            state = queue.StateStore(root / "state.json")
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

    def test_state_from_the_samosa_versions_is_rejected_with_guidance(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-state-old-") as folder:
            path = Path(folder) / "state.json"
            for version in (1, 2):
                path.write_text(
                    json.dumps({"schema_version": version, "projects": {}}), encoding="utf-8"
                )
                with self.assertRaisesRegex(queue.QueueError, "Samosa.*move"):
                    queue.StateStore(path)

    def test_png_validation_has_positive_floor_and_detects_a_missing_middle_frame(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-") as folder:
            root = Path(folder)
            for frame in range(3):
                write_png(root / f"matte.{frame:04d}.png")
            report = queue.validate_sequence(root, 3, 64, 48)
            self.assertEqual(report.frame_count, 3)
            self.assertGreater(report.total_bytes, 0)
            self.assertEqual((report.width, report.height), (64, 48))
            (root / "matte.0001.png").unlink()
            with self.assertRaisesRegex(queue.QueueError, "Incomplete"):
                queue.validate_sequence(root, 3, 64, 48)

    def test_png_validation_rejects_duplicate_bad_name_and_unexpected_exr(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-names-") as folder:
            root = Path(folder)
            for case, files, error in (
                ("duplicate", ("a.0000.png", "b.0000.png"), "Duplicate"),
                ("bad-name", ("matte.png",), "without a frame number"),
                ("unexpected-exr", ("matte.0000.exr",), "Unexpected"),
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
                        queue.validate_sequence(case_root, 1, 64, 48)

    def test_png_validation_rejects_empty_and_corrupt_files(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-invalid-") as folder:
            root = Path(folder)
            empty_sequence = root / "empty-sequence"
            empty_sequence.mkdir()
            with self.assertRaisesRegex(queue.QueueError, "has no data"):
                queue.validate_sequence(empty_sequence, 1, 64, 48)
            for case, payload, error in (
                ("empty", b"", "Empty"),
                ("corrupt", b"not-a-png", "Unreadable"),
            ):
                with self.subTest(case=case):
                    case_root = root / case
                    case_root.mkdir()
                    (case_root / "matte.0000.png").write_bytes(payload)
                    with self.assertRaisesRegex(queue.QueueError, error):
                        queue.validate_sequence(case_root, 1, 64, 48)

    def test_png_validation_rejects_wrong_channel_contract_and_bit_depth(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-channels-") as folder:
            root = Path(folder)
            for case, channels, dtype, unequal, error in (
                ("grayscale", 1, np.uint8, False, "three RGB channels"),
                ("rgba", 4, np.uint8, False, "three RGB channels"),
                ("colored-rgb", 3, np.uint8, True, "grayscale"),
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
                        queue.validate_sequence(case_root, 1, 64, 48)

    def test_png_validation_rejects_inconsistent_and_unexpected_dimensions(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-dimensions-") as folder:
            root = Path(folder)
            inconsistent = root / "inconsistent"
            inconsistent.mkdir()
            write_png(inconsistent / "matte.0000.png")
            write_png(inconsistent / "matte.0001.png", width=32)
            with self.assertRaisesRegex(queue.QueueError, "Inconsistent"):
                queue.validate_sequence(inconsistent, 2, 64, 48)

            wrong = root / "wrong"
            wrong.mkdir()
            write_png(wrong / "matte.0000.png", width=32)
            with self.assertRaisesRegex(queue.QueueError, "not the expected"):
                queue.validate_sequence(wrong, 1, 64, 48)

    def test_png_validation_observes_an_already_requested_interruption(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-png-stop-") as folder:
            root = Path(folder)
            write_png(root / "matte.0000.png")
            stop_event = threading.Event()
            stop_event.set()
            with self.assertRaisesRegex(queue.InterruptedRun, "validating"):
                queue.validate_sequence(root, 1, 64, 48, stop_event)

    def test_cross_filesystem_promotion_validates_copy_before_atomic_rename(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-promote-") as folder:
            root = Path(folder)
            source = root / "source"
            (source / "combined").mkdir(parents=True)
            for frame in range(2):
                write_png(source / "combined" / f"matte.{frame:04d}.png")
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
                queue.promote_output(source, destination, ["combined"], 2, 64, 48)
            self.assertFalse(source.exists())
            self.assertEqual(queue.validate_sequence(destination / "combined", 2, 64, 48).frame_count, 2)
            self.assertGreaterEqual(calls, 2)
            self.assertIn(source, synced_directories)
            self.assertGreaterEqual(synced_directories.count(root), 2)
            self.assertTrue(any(path.name.startswith(".final.partial-") for path in synced_directories))

    def test_cross_filesystem_validation_failure_removes_partial_and_keeps_source(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-promote-invalid-") as folder:
            root = Path(folder)
            source = root / "source"
            (source / "combined").mkdir(parents=True)
            write_png(source / "combined" / "matte.0000.png")
            destination = root / "final"

            with (
                mock.patch.object(queue.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")),
                mock.patch.object(
                    queue,
                    "validate_sequence",
                    side_effect=queue.QueueError("deliberately invalid copy"),
                ),
            ):
                with self.assertRaisesRegex(queue.QueueError, "deliberately invalid"):
                    queue.promote_output(source, destination, ["combined"], 1, 64, 48)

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

                with self.assertRaisesRegex(queue.QueueError, "Another instance"):
                    queue.BatchQueue(config, self.logger(), threading.Event())

                self.assertEqual(config.state_file.read_bytes(), state_before)
                state = json.loads(state_before)
                self.assertEqual(state["projects"]["shot.sammie"]["status"], "running")
            finally:
                first.process_lock.release()

    def run_fake(self, folder, name, stop_event=None, stall=1800):
        fixture = QueueFixture(Path(folder), project_names=(name,))
        fixture.data["stall_timeout"] = stall
        fixture.write_config()
        config = queue.load_config(fixture.config_path)
        project = queue.discover_projects(config)[0]
        runner = queue.SammieRunner(config, self.logger())
        started = []
        real_popen = subprocess.Popen

        def popen(*args, **kwargs):
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        try:
            with mock.patch.object(queue.subprocess, "Popen", side_effect=popen):
                return runner.run({
                    "input": str(project.path), "session_dir": str(Path(folder) / "session"),
                    "selection": project.selection, "settings": project.settings,
                    "preview_path": str(Path(folder) / "preview.jpg"), "detect_only": True,
                }, stop_event or threading.Event())
        finally:
            self.assertEqual(len(started), 1)
            self.assertIsNotNone(started[0].returncode, "The Sammie process is still alive")

    def test_runner_reports_crashes_garbage_and_silence_and_leaves_no_process(self):
        for name, error in (
            ("crash.mov", "without a result, with code 7"),
            ("garbage.mov", "Invalid message"),
            ("silent.mov", "no progress"),
        ):
            with (
                self.subTest(name=name),
                tempfile.TemporaryDirectory(prefix="sammie-queue-runner-") as folder,
                mock.patch.object(queue, "CANCEL_TIMEOUT", 0.3),
            ):
                with self.assertRaisesRegex(queue.QueueError, error):
                    self.run_fake(folder, name, stall=0.5)

    def test_a_child_that_ignores_the_cancellation_is_killed(self):
        with (
            tempfile.TemporaryDirectory(prefix="sammie-queue-kill-") as folder,
            mock.patch.object(queue, "CANCEL_TIMEOUT", 0.3),
        ):
            stop_event = threading.Event()
            timer = threading.Timer(0.5, stop_event.set)
            timer.start()
            started = time.monotonic()
            with self.assertRaises(queue.InterruptedRun):
                self.run_fake(folder, "stubborn.mov", stop_event)
            self.assertLess(time.monotonic() - started, 6)


class FakeProcessIntegrationTests(unittest.TestCase):
    def logger(self):
        logger = logging.getLogger("sammie_batch_queue.tests")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.setLevel(logging.INFO)
        return logger

    def test_full_serial_queue_and_resume_without_running_sammie_again(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-full-") as folder:
            fixture = QueueFixture(Path(folder))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(first.discovered, 2)
            self.assertEqual(first.completed, 2)
            self.assertEqual(first.failed, 0)
            for output in (fixture.outputs / "a" / "project", fixture.outputs / "b" / "project"):
                self.assertTrue((output / "report.txt").is_file())
                report_text = (output / "report.txt").read_text(encoding="utf-8")
                self.assertIn("Output type: Matting-Matte", report_text)
                self.assertIn("Outputs: combined", report_text)
                self.assertIn("Frames: 3", report_text)
                self.assertIn("Dimensions: 64x48", report_text)
                report = queue.validate_sequence(output / "combined", 3, 64, 48)
                self.assertEqual(report.frame_count, 3)
                self.assertGreater(report.total_bytes, 0)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state["schema_version"], 3)
            self.assertEqual(state["queue"]["terminal_state"], "complete")
            self.assertGreater(state["queue"]["wall_clock_seconds"], 0)
            self.assertGreater(state["queue"]["accumulated_processing_seconds"], 0)
            self.assertEqual(set(state["projects"]), {"a/project.sammie", "b/project.sammie"})
            self.assertTrue(all(
                record["status"] == "completed" for record in state["projects"].values()
            ))
            self.assertTrue(all(
                (record["expected_width"], record["expected_height"]) == (64, 48)
                for record in state["projects"].values()
            ))
            aggregate_json = json.loads(
                (fixture.outputs / "queue_summary.json").read_text(encoding="utf-8")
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
            aggregate_markdown = (fixture.outputs / "queue_summary.md").read_text(encoding="utf-8")
            self.assertIn("# Render queue summary", aggregate_markdown)
            self.assertIn("Frames in this run: 6 processed, 0 reused", aggregate_markdown)
            self.assertEqual(list((fixture.outputs / ".staging").iterdir()), [])

            mtimes = {path: path.stat().st_mtime_ns for path in fixture.outputs.rglob("*.png")}
            with mock.patch.object(queue.SammieRunner, "run", side_effect=AssertionError("must not run")):
                second = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(second.discovered, 2)
            self.assertEqual(second.completed, 0)
            self.assertEqual(second.skipped, 2)
            self.assertEqual(mtimes, {path: path.stat().st_mtime_ns for path in mtimes})
            second_report = json.loads(
                (fixture.outputs / "queue_summary.json").read_text(encoding="utf-8")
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
                (fixture.outputs / "queue_summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(aggregate_json["terminal_state"], "interrupted")
            self.assertTrue(aggregate_json["terminal_message"])
            self.assertIn("Interrupted", (fixture.outputs / "queue_summary.md").read_text(encoding="utf-8"))
            self.assertEqual(list((fixture.outputs / ".staging").iterdir()), [])

    def test_retry_uses_a_new_process_and_second_attempt_completes(self):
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
                (fixture.outputs / "queue_summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                aggregate["processing_seconds_this_run"],
                record["processing_seconds_this_run"],
            )
            self.assertTrue((fixture.outputs / "retry" / "report.txt").is_file())

    def run_without_memory(self, name, free, gpu_wait=1800, stop_event=None):
        """Run a clip that runs out of memory. free has the answers about the memory, and the last one repeats."""
        folder = tempfile.TemporaryDirectory(prefix="sammie-queue-memory-")
        self.addCleanup(folder.cleanup)
        fixture = QueueFixture(Path(folder.name), project_names=(name,))
        fixture.data["gpu_wait"] = gpu_wait
        fixture.write_config()
        config = queue.load_config(fixture.config_path)
        looks, stages = [], []

        def look(runner):
            looks.append(free[min(len(looks), len(free) - 1)])
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            stages.append(state["projects"][name]["stage"])
            if stop_event is not None:
                stop_event.set()
            return looks[-1]

        with (
            mock.patch.object(queue.SammieRunner, "_free_memory", look),
            mock.patch.object(queue, "GPU_CHECK_SECONDS", 0.01),
        ):
            summary = queue.BatchQueue(config, self.logger(), stop_event or threading.Event()).run()
        record = json.loads(config.state_file.read_text(encoding="utf-8"))["projects"][name]
        self.assertEqual(set(stages) - {"waiting_for_gpu"}, set())
        self.assertEqual(list((fixture.outputs / ".staging").iterdir()), [])
        return summary, record, looks

    def test_waits_for_the_memory_of_the_gpu_without_using_an_attempt(self):
        gib = 2**30
        for name in ("oom.sammie", "oom-log.sammie"):
            with self.subTest(name=name):
                # 2.43 + 0.16 + 0.5 GiB are needed. It was free for a moment, and then unknown
                summary, record, looks = self.run_without_memory(
                    name, [gib, 3 * gib, 4 * gib, 4 * gib, None, 4 * gib])
                self.assertEqual((summary.completed, summary.failed), (1, 0))
                self.assertEqual(record["attempts"], 1)
                self.assertEqual(len(looks), 8)

    def test_does_not_wait_for_memory_that_would_not_help(self):
        for name, gpu_wait in (("oom-alone.sammie", 1800), ("oom-always.sammie", 0)):
            with self.subTest(name=name):
                summary, record, looks = self.run_without_memory(name, [2**40], gpu_wait)
                self.assertEqual((summary.completed, summary.failed), (0, 1))
                self.assertEqual((record["attempts"], looks), (2, []))
                self.assertIn("out of memory", record["error"])

    def test_the_wait_for_memory_ends_and_does_not_start_again(self):
        for free in (0, 2**40):  # Never free, and free but it runs out of memory every time
            with self.subTest(free=free):
                summary, record, looks = self.run_without_memory("oom-always.sammie", [free], gpu_wait=1)
                self.assertEqual((summary.completed, summary.failed), (0, 1))
                self.assertEqual(record["attempts"], 1)
                self.assertGreater(len(looks), 3)
                self.assertIn("because of other programs", record["error"])

    def test_the_wait_for_memory_can_be_interrupted(self):
        with self.assertRaises(queue.InterruptedRun):
            self.run_without_memory("oom-always.sammie", [0], stop_event=threading.Event())

    def test_sammie_results_have_negative_controls(self):
        for name, error in (
            ("invalid-size.mov", "positive total_frames, width and height"),
            ("invalid-count.mov", "reported 2 frames"),
            ("missing-frame.mov", "Incomplete"),
            ("extra-folder.mov", "Unexpected"),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory(prefix="sammie-queue-result-") as folder:
                fixture = QueueFixture(Path(folder), project_names=(name,))
                fixture.data["job_retries"] = 0
                fixture.write_config()
                config = queue.load_config(fixture.config_path)
                summary = queue.BatchQueue(config, self.logger(), threading.Event()).run()
                self.assertEqual((summary.completed, summary.failed), (0, 1))
                state = json.loads(config.state_file.read_text(encoding="utf-8"))
                self.assertIn(error, state["projects"][name]["error"])
                self.assertFalse((fixture.outputs / Path(name).stem).exists())

    def test_the_three_outputs_are_validated_and_resumed(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-outputs-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.mov",))
            fixture.data["outputs"] = ["exr", "separate", "combined"]
            fixture.write_config()
            exr = np.zeros((48, 64, 3), np.float32)
            exr[:, :20] = 0.5
            self.assertTrue(cv2.imwrite(str(fixture.sammie / "frame.exr"), exr))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual((first.completed, first.failed), (1, 0))
            shot = fixture.outputs / "shot"
            self.assertEqual(
                sorted(p.name for p in shot.iterdir()), ["combined", "exr", "object_0", "report.txt"]
            )
            second = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(second.skipped, 1)

            cv2.imwrite(str(shot / "exr" / "shot.0001.exr"), exr * 4)
            third = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(third.failed, 1)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertIn("outside 0 to 1", state["projects"]["shot.mov"]["error"])

    def test_a_wrong_setting_stops_the_queue_before_any_render(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-setting-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("a.mov", "b.mov"))
            fixture.data["settings"]["gorw"] = 3
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            with mock.patch.object(queue.SammieRunner, "run", side_effect=AssertionError("must not run")):
                with self.assertRaisesRegex(queue.ConfigError, "a.mov: Unknown setting: gorw"):
                    queue.BatchQueue(config, self.logger(), threading.Event()).run()

    def test_unclear_selection_waits_for_review_without_stopping_the_queue(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-review-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("crowd.mov", "nobody.mov", "z.mov"))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual((first.completed, first.review, first.failed), (2, 1, 0))
            self.assertFalse((fixture.outputs / "nobody").exists())
            self.assertTrue((fixture.outputs / "preview" / "nobody.mov.jpg").is_file())
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state["projects"]["nobody.mov"]["status"], "review")
            self.assertEqual(state["projects"]["nobody.mov"]["attempts"], 1)
            report = json.loads((fixture.outputs / "queue_summary.json").read_text(encoding="utf-8"))
            self.assertEqual((report["terminal_state"], report["projects_review"]), ("review", 1))
            self.assertIn("objects changes", (fixture.outputs / "queue_summary.md").read_text(encoding="utf-8"))
            self.assertIn("objects changes", (fixture.outputs / "crowd" / "report.txt").read_text(encoding="utf-8"))

            # Without changes it is not repeated; with another selection for that clip it is, and only that one
            second = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual((second.completed, second.skipped, second.review), (0, 2, 1))
            (fixture.projects / "nobody.sammie").write_bytes(b"project")
            third = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual((third.completed, third.skipped, third.review), (0, 2, 1))
            fixture.data["exceptions"] = [{"pattern": "nobody.*", "selection": {"text": "dog"}}]
            fixture.write_config()
            config = queue.load_config(fixture.config_path)
            with mock.patch.object(
                queue.SammieRunner, "run", side_effect=queue.ReviewNeeded("again")
            ) as run:
                queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(run.call_count, 1)

    def test_preview_shows_every_clip_without_touching_the_state(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-preview-") as folder:
            fixture = QueueFixture(Path(folder), project_names=(
                "a & b.mov", "nobody.mov", "crash.mov", "day/saved.sammie",
            ))
            config = queue.load_config(fixture.config_path)
            page, pending = queue.BatchQueue(config, self.logger(), threading.Event()).preview()
            self.assertEqual(pending, 2)
            text = page.read_text(encoding="utf-8")
            self.assertEqual(text.count("<article"), 4)
            self.assertLess(text.index("crash.mov"), text.index("nobody.mov"))
            self.assertLess(text.index("nobody.mov"), text.index("a &amp; b.mov"))
            self.assertIn('src="a%20%26%20b.mov.jpg"', text)
            self.assertIn("Saved points", text)
            self.assertTrue((page.parent / "day" / "saved.sammie.jpg").is_file())
            self.assertFalse(config.state_file.exists())
            self.assertEqual(sorted(p.name for p in fixture.outputs.iterdir()), [".queue.lock", ".staging", "preview"])
            # Leaves the lock free for the render
            queue.BatchQueue(config, self.logger(), threading.Event()).process_lock.release()

    def test_project_changed_during_render_is_not_promoted_or_marked_complete(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-project-change-") as folder:
            fixture = QueueFixture(
                Path(folder), project_names=("changes-during-render.sammie",)
            )
            fixture.data["job_retries"] = 0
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
            self.assertIn("changed during", state["projects"]["changes-during-render.sammie"]["error"])
            self.assertFalse((fixture.outputs / "changes-during-render").exists())

    def test_resume_rejects_completed_output_when_report_is_missing(self):
        with tempfile.TemporaryDirectory(prefix="sammie-queue-report-") as folder:
            fixture = QueueFixture(Path(folder), project_names=("shot.sammie",))
            config = queue.load_config(fixture.config_path)
            first = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(first.completed, 1)
            (fixture.outputs / "shot" / "report.txt").unlink()
            second = queue.BatchQueue(config, self.logger(), threading.Event()).run()
            self.assertEqual(second.completed, 0)
            self.assertEqual(second.failed, 1)
            state = json.loads(config.state_file.read_text(encoding="utf-8"))
            self.assertIn("report.txt", state["projects"]["shot.sammie"]["error"])

    def test_real_sigint_returns_130_and_persists_the_interruption(self):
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
            state_path = fixture.config_path.parent / "state.json"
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
                self.assertTrue(running_seen, "The test did not reach an active job")
                process.send_signal(queue.signal.SIGINT)
                output, _ = process.communicate(timeout=20)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)
            self.assertEqual(process.returncode, 130, output)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["projects"]["slow.sammie"]["status"], "interrupted")
            self.assertEqual(list((fixture.outputs / ".staging").iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
