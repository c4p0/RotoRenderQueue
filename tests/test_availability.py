import json
import logging
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from roto_render_queue import availability
from roto_render_queue import main as queue
from tests.test_batch_queue import QueueFixture, wait_until
from tests.test_worker import WorkerCase

GB = 10**9


class RuleTests(unittest.TestCase):
    def test_hours(self):
        def inside(text, hour, minute=0):
            return availability.within_hours(availability.parse_hours(text), datetime(2026, 1, 1, hour, minute))
        for hour, expected in ((19, False), (20, True), (23, True), (0, True), (6, True), (7, False), (12, False)):
            self.assertEqual(inside("20:00-07:00", hour), expected, hour)
        for hour, expected in ((8, False), (9, True), (17, True), (18, False)):
            self.assertEqual(inside("9:00 - 18:00", hour), expected, hour)
        for wrong in ("20:00", "24:00-07:00", "20:60-07:00", "07:00-07:00", "night", ""):
            self.assertIsNone(availability.parse_hours(wrong), wrong)

    def test_only_x11_tells_whether_the_computer_is_in_use(self):
        with tempfile.TemporaryDirectory() as runtime:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime, "WAYLAND_DISPLAY": "", "DISPLAY": ":987"}):
                idle, reason = availability.idle_seconds()
                self.assertIsNone(idle)
                self.assertTrue(reason)
                with mock.patch.object(availability.subprocess, "run",
                                       return_value=SimpleNamespace(stdout="61500\n", stderr="", returncode=0)):
                    self.assertEqual(availability.idle_seconds(), (61.5, ""))
                    (Path(runtime) / "wayland-0").touch()
                    self.assertEqual(availability.idle_seconds(), (None, "Wayland"))

    def rules(self, idle=0, hours=None, gpu=lambda: None, sammie=lambda job: None):
        return availability.Availability(
            idle, hours, 2, (Path("/"),), gpu, sammie, logging.getLogger("sammie_batch_queue.availability_tests"))

    def test_the_gpu_is_only_looked_at_when_there_is_something_to_render(self):
        gpu = mock.Mock(return_value=None)
        rules = self.rules(gpu=gpu)
        self.assertIsNone(rules.waiting(False))
        gpu.assert_not_called()
        self.assertIsNone(rules.waiting(True))
        gpu.assert_called_once()

    def test_in_use_until_enough_minutes_pass_and_ignored_if_it_is_not_known(self):
        rules = self.rules(idle=15)
        with mock.patch.object(availability, "idle_seconds", return_value=(14 * 60, "")):
            self.assertEqual(rules.waiting(True)["reason"], "in_use")
        with mock.patch.object(availability, "idle_seconds", return_value=(15 * 60, "")):
            self.assertIsNone(rules.waiting(True))
        with mock.patch.object(availability, "idle_seconds", return_value=(None, "Wayland")):
            with self.assertLogs(rules.logger, "WARNING") as logs:
                self.assertIsNone(rules.waiting(True))
                self.assertIsNone(rules.waiting(True))
        self.assertEqual(len(logs.output), 1)

    def test_little_space_is_a_problem_until_there_is_more(self):
        rules = self.rules()
        with mock.patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=1 * GB)):
            self.assertEqual(rules.waiting(True)["reason"], "machine")
        self.assertEqual(rules.waiting(True)["reason"], "machine")  # It is not looked at again at once
        with mock.patch.object(availability, "PROBLEM_SECONDS", 0):
            with mock.patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=3 * GB)):
                self.assertIsNone(rules.waiting(True))

    def test_a_sammie_that_does_not_run_is_checked_again_with_the_same_job(self):
        answers = iter(["broken", "broken", None])
        sammie = mock.Mock(side_effect=lambda job: next(answers))
        rules = self.rules(sammie=sammie)
        self.assertEqual(rules.look({"input": "a"}), "broken")
        self.assertEqual(rules.look(), "broken")
        self.assertIsNone(rules.look())
        self.assertIsNone(rules.look())
        self.assertEqual(sammie.call_args_list, [mock.call({"input": "a"})] * 3)


class GpuTests(WorkerCase):
    def torch(self, cuda="'13.0'", zeros="pass"):
        return f"class version: cuda = {cuda}\ndef zeros(*args, **options):\n    {zeros}\n"

    def test_what_is_a_problem_of_the_gpu(self):
        broken = "raise RuntimeError('No CUDA GPUs are available')"
        runner = self.worker().runner
        with mock.patch.object(queue, "_uses_nvidia", return_value=True):
            for torch, expected in (
                (self.torch(), None),
                (self.torch(zeros=broken), "The GPU does not work: No CUDA GPUs are available"),
                (self.torch(zeros="raise RuntimeError('CUDA out of memory')"), None),  # gpu_wait is for that
                (self.torch(cuda="None", zeros=broken), None),  # Made for the processor or for another brand
                ("raise ImportError('no torch')", None),
            ):
                (self.sammie / "torch.py").write_text(torch, encoding="utf-8")
                shutil.rmtree(self.sammie / "__pycache__", ignore_errors=True)
                with self.subTest(torch=torch):
                    self.assertEqual(runner.gpu_problem(), expected)
            (self.sammie / "torch.py").write_text(self.torch(zeros=broken), encoding="utf-8")
            shutil.rmtree(self.sammie / "__pycache__", ignore_errors=True)
            (self.sammie / "sammie" / "settings_manager.py").write_text(
                "class get_settings_manager:\n    def get_app_setting(self, name, default): return name == 'force_cpu'\n")
            self.assertIsNone(runner.gpu_problem())
        with mock.patch.object(queue, "_uses_nvidia", return_value=False):
            self.assertIsNone(runner.gpu_problem())

    def test_without_a_visible_card_the_processor_is_wanted(self):
        for value in ("", "-1"):
            with mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": value}):
                self.assertFalse(queue._uses_nvidia())


class LocalQueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="sammie-availability-")
        self.addCleanup(folder.cleanup)
        self.fixture = QueueFixture(Path(folder.name), ("a.sammie", "b.sammie", "c.sammie"))
        self.logger = logging.getLogger("sammie_batch_queue.availability_tests")
        patch = mock.patch.multiple(availability, WAIT_SECONDS=0.05, PROBLEM_SECONDS=0.05)
        patch.start()
        self.addCleanup(patch.stop)

    def batch(self, gpu=lambda: None, watch=False, **data):
        self.fixture.data.update(data)
        self.fixture.write_config()
        self.config = queue.load_config(self.fixture.config_path)
        batch = queue.BatchQueue(self.config, self.logger, threading.Event(), watch=watch)
        batch.availability.check_gpu = gpu
        return batch

    def start(self, batch):
        def run():
            try:
                batch.run()
            except queue.InterruptedRun:
                pass
        thread = threading.Thread(target=run)
        thread.start()

        def stop():
            batch.stop_event.set()
            thread.join(15)
            self.assertFalse(thread.is_alive())
        self.addCleanup(stop)
        return stop

    def states(self):
        return [clip["status"] for clip in queue.queue_status(self.config)["clips"]]

    def test_a_broken_gpu_stops_the_queue_and_the_clips_wait(self):
        looks = iter([None, "The GPU does not work"])
        with self.assertRaisesRegex(queue.MachineProblem, "The GPU does not work"):
            self.batch(lambda: next(looks)).run()
        self.assertEqual(self.states(), ["completed", "pending", "pending"])
        status = queue.queue_status(self.config)
        self.assertEqual((status["state"], status["message"]), ("failed", "The GPU does not work"))
        summary = self.batch().run()
        self.assertEqual((summary.completed, summary.skipped, summary.failed), (2, 1, 0))

    def test_a_clip_that_fails_because_of_the_gpu_is_not_failed(self):
        batch = self.batch()
        looks = iter([None, "The GPU does not work"])
        batch.availability.check_gpu = lambda: next(looks, "The GPU does not work")
        with mock.patch.object(batch.runner, "run", side_effect=queue.QueueError("CUDA error")) as run:
            with self.assertRaises(queue.MachineProblem):
                batch.run()
        run.assert_called_once()
        self.assertEqual(self.states(), ["pending"] * 3)

    def test_a_bad_clip_still_fails_alone(self):
        shutil.copy(self.fixture.projects / "a.sammie", self.fixture.projects / "crash.sammie")
        summary = self.batch(job_retries=0).run()
        self.assertEqual((summary.completed, summary.failed), (3, 1))

    def test_a_clip_that_breaks_the_computer_each_time_is_not_tried_for_ever(self):
        batch = self.batch(watch=True)
        broken = threading.Event()
        batch.availability.check_gpu = lambda: "The GPU does not work" if broken.is_set() else None
        real, calls = batch.runner.run, []

        def run(job, *args):
            if not job["input"].endswith("a.sammie"):
                return real(job, *args)
            calls.append(job)
            broken.set()
            threading.Timer(0.3, broken.clear).start()
            raise queue.QueueError("CUDA error")
        with mock.patch.object(batch.runner, "run", side_effect=run):
            self.start(batch)
            wait_until(lambda: self.states() == ["failed", "completed", "completed"])
        self.assertLessEqual(len(calls), 4)

    def test_with_watch_it_waits_for_the_repair(self):
        broken = threading.Event()
        broken.set()
        batch = self.batch(lambda: "The GPU does not work" if broken.is_set() else None, watch=True)
        stop = self.start(batch)
        wait_until(lambda: (queue.queue_status(self.config)["waiting"] or {}).get("reason") == "machine")
        broken.clear()
        wait_until(lambda: self.states() == ["completed"] * 3)
        self.assertIsNone(queue.queue_status(self.config)["waiting"])
        stop()

    def test_it_waits_while_the_computer_is_in_use_and_ends_what_it_was_rendering(self):
        used = threading.Event()
        batch = self.batch(only_when_idle=15)
        real = batch.runner.run

        def run(job, *args):
            used.set()  # Somebody comes back in the middle of the first clip
            return real(job, *args)
        with mock.patch.object(availability, "idle_seconds", lambda: (0 if used.is_set() else 1000, "")), \
                mock.patch.object(batch.runner, "run", side_effect=run):
            self.start(batch)
            wait_until(lambda: self.states() == ["completed", "pending", "pending"])
            wait_until(lambda: (queue.queue_status(self.config)["waiting"] or {}).get("reason") == "in_use")
            self.assertTrue(json.dumps(queue.queue_status(self.config)))
            batch.stop_event.set()
            wait_until(lambda: not queue.queue_status(self.config)["running"])
        self.assertIsNone(queue.queue_status(self.config)["waiting"])

    def test_wrong_values(self):
        for data in ({"render_hours": "night"}, {"render_hours": 20}, {"only_when_idle": -1}, {"min_free_gb": "x"}):
            with self.subTest(data=data), self.assertRaises(queue.ConfigError):
                self.batch(**{"render_hours": None, "only_when_idle": 0, "min_free_gb": 2, **data})


class RenderMachineTests(WorkerCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.multiple(availability, PROBLEM_SECONDS=0.05)
        patch.start()
        self.addCleanup(patch.stop)

    def information(self, machine):
        return json.loads((self.shared / "workers" / f"{machine.id}.json").read_text(encoding="utf-8"))

    def test_a_broken_machine_leaves_the_jobs_to_the_others(self):
        ids = [self.send(f"shot{number}") for number in range(6)]
        good, bad = self.worker("good"), self.worker("bad")
        # Its GPU breaks while it renders the first one
        broken = threading.Event()
        bad.availability.check_gpu = lambda: "The GPU does not work" if broken.is_set() else None

        def run(*args):
            broken.set()
            raise queue.QueueError("CUDA error")
        with mock.patch.object(bad.runner, "run", side_effect=run) as render:
            self.start(bad)
            wait_until(broken.is_set)
            self.start(good)
            wait_until(lambda: all(self.state(job) == "completed" for job in ids))
            wait_until(lambda: (self.information(bad)["waiting"] or {}).get("reason") == "machine")
        render.assert_called_once()
        self.assertEqual({self.job(job).status["worker_name"] for job in ids}, {"good"})

    def test_a_job_that_breaks_every_machine_fails_in_the_end(self):
        job = self.send("shot")
        machine = self.worker()
        broken = threading.Event()
        machine.availability.check_gpu = lambda: "The GPU does not work" if broken.is_set() else None

        def run(*args):
            broken.set()
            threading.Timer(0.2, broken.clear).start()
            raise queue.QueueError("CUDA error")
        with mock.patch.object(machine.runner, "run", side_effect=run) as render:
            self.start(machine)
            wait_until(lambda: self.state(job) == "failed")
        self.assertEqual(render.call_count, availability.MAX_MACHINE_FAILURES)

    def test_a_bad_job_does_not_stop_the_machine(self):
        bad, good = self.send("crash"), self.send("shot")
        self.start(self.worker(job_retries=0))
        wait_until(lambda: self.state(bad) == "failed" and self.state(good) == "completed")

    def test_out_of_hours_and_once(self):
        job = self.send("shot")
        machine = self.worker(render_hours="20:00-07:00")
        with mock.patch.object(availability, "within_hours", return_value=False):
            stop = self.start(machine)
            wait_until(lambda: machine.waiting is not None and self.information(machine)["waiting"])
            self.assertEqual(self.information(machine)["waiting"]["reason"], "hours")
            self.assertEqual(self.state(job), "waiting")
        wait_until(lambda: self.state(job) == "completed")
        stop()
        self.send("another")
        broken = self.worker("two")
        broken.availability.check_gpu = lambda: "The GPU does not work"
        with self.assertRaisesRegex(queue.QueueError, "The GPU does not work"):
            broken.run(once=True)


if __name__ == "__main__":
    unittest.main()
