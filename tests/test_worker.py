import errno
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import yaml

from roto_render_queue import job_folder, messages, worker
from roto_render_queue import main as queue
from tests.test_batch_queue import FAKE_SAMMIE, ROOT, wait_until

FAST = {"POLL_SECONDS": 0.05, "REQUEST_SECONDS": 0.05, "RETRY_SECONDS": 0.05}


class WorkerCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="sammie-worker-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.addCleanup(messages.set_language, "en")
        for patch in (mock.patch.multiple(worker, **FAST),
                      mock.patch.multiple(job_folder, BEAT_SECONDS=0.1, SILENCE_SECONDS=0.6)):
            patch.start()
            self.addCleanup(patch.stop)
        self.sammie = self.root / "sammie"
        shutil.copytree(FAKE_SAMMIE, self.sammie)
        (self.sammie / ".venv" / "bin").mkdir(parents=True)
        os.symlink(sys.executable, self.sammie / ".venv" / "bin" / "python")
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.jobs = job_folder.JobFolder(self.shared, create=True)

    def logger(self):
        logger = logging.getLogger("sammie_batch_queue.worker_tests")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        return logger

    def send(self, name, **info):
        folder = self.jobs.begin(name)
        (folder / f"{name}.sammie").write_bytes(name.encode())
        return self.jobs.submit(folder, name, f"{name}.sammie", **info)

    def config(self, name="one", **data):
        path = self.root / f"{name}.yaml"
        path.write_text(yaml.safe_dump({
            "name": name, "jobs_dir": str(self.shared), "work_dir": str(self.root / f"work-{name}"),
            "sammie_path": str(self.sammie), "log_file": f"{name}.log", **data,
        }), encoding="utf-8")
        return path

    def worker(self, name="one", **data):
        return worker.Worker(worker.load_worker_config(self.config(name, **data)), self.logger(), threading.Event())

    def start(self, machine):
        """Run a machine in a thread until the end of the test."""
        def run():
            try:
                machine.run()
            except queue.InterruptedRun:
                pass
        thread = threading.Thread(target=run)
        thread.start()

        def stop():
            machine.stop_event.set()
            thread.join(15)
            self.assertFalse(thread.is_alive())
        self.addCleanup(stop)
        return stop

    def job(self, job_id):
        return job_folder.JobFolder(self.shared).read(job_id)

    def state(self, job_id):
        return self.job(job_id).state


class JobFolderTests(WorkerCase):
    def test_a_folder_is_only_prepared_when_asked_and_empty(self):
        # An empty folder may be a network folder that is not mounted
        empty = self.root / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(job_folder.JobFolderError, "not a folder of render jobs"):
            job_folder.JobFolder(empty)
        (empty / "photo.jpg").touch()
        with self.assertRaisesRegex(job_folder.JobFolderError, "must be empty"):
            job_folder.JobFolder(empty, create=True)
        with self.assertRaisesRegex(job_folder.JobFolderError, "does not exist"):
            job_folder.JobFolder(self.root / "nowhere", create=True)
        (self.shared / job_folder.MARKER).write_text('{"version": 99}')
        with self.assertRaisesRegex(job_folder.JobFolderError, "99"):
            job_folder.JobFolder(self.shared)

    def test_equal_names_do_not_collide_and_a_job_being_copied_is_not_seen(self):
        first, second = self.send("shot"), self.send("shot")
        self.assertNotEqual(first, second)
        copying = self.jobs.begin("plano ñ/../1")
        self.assertEqual(copying.parent, self.jobs.incoming_dir)
        self.assertEqual({job.id for job in self.jobs.jobs()}, {first, second})
        self.jobs.discard(copying)
        self.assertFalse(copying.exists())

    def test_order_and_requests(self):
        ids = [self.send(name) for name in "abc"]
        with mock.patch.object(job_folder.uuid, "uuid4", wraps=job_folder.uuid.uuid4):
            self.jobs.set_priority(self.job(ids[2]), 5)
        self.assertEqual(self.jobs.jobs()[0].id, ids[2])
        self.jobs.cancel(self.job(ids[0]))
        self.assertEqual(self.state(ids[0]), "cancelled")
        self.jobs.retry(self.job(ids[0]))
        self.assertEqual(self.state(ids[0]), "waiting")
        self.jobs.delete(self.job(ids[1]))
        self.assertIsNone(self.job(ids[1]))
        self.assertEqual(list(self.jobs.incoming_dir.iterdir()), [])

    def test_only_one_claims_and_strange_folders_are_ignored(self):
        job = self.job(self.send("a"))
        winners = []
        barrier = threading.Barrier(16)

        def claim():
            barrier.wait()
            if self.jobs.claim(job, {"state": "running"}):
                winners.append(1)
        threads = [threading.Thread(target=claim) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(winners), 1)
        for name, content in (("no-info", "{}"), ("outside", '{"input": "../x"}'), ("broken", "{")):
            (self.jobs.jobs_dir / name).mkdir()
            (self.jobs.jobs_dir / name / "job.json").write_text(content)
        self.assertEqual([found.id for found in self.jobs.jobs()], [job.id])

    def test_silence_only_counts_while_looking(self):
        beats, clock = job_folder.Beats(), [100.0]
        with mock.patch.object(job_folder.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(job_folder, "SILENCE_SECONDS", 180):
            self.assertEqual(beats.silence("a", 1), 0)
            clock[0] += 50
            self.assertEqual(beats.silence("a", 1), 50)
            clock[0] += 3600  # The network failed for everybody
            self.assertEqual(beats.silence("a", 1), 0)
            clock[0] += 50
            self.assertEqual(beats.silence("a", 1), 50)
            self.assertEqual(beats.silence("a", 2), 0)

    def test_accepts(self):
        machine = {"models": ["VideoMaMa"], "max_resolution": 1080}
        self.assertTrue(job_folder.accepts(machine, {"model": "VideoMaMa", "resolution": 1080}))
        self.assertTrue(job_folder.accepts(machine, {}))
        self.assertTrue(job_folder.accepts({"models": [], "max_resolution": 0}, {"model": "x", "resolution": 9999}))
        self.assertFalse(job_folder.accepts(machine, {"model": "MatAnyone2"}))
        self.assertFalse(job_folder.accepts(machine, {"model": "VideoMaMa", "resolution": 2160}))


class WorkerTests(WorkerCase):
    def test_config(self):
        config = worker.load_worker_config(self.config(language="es", models=["VideoMaMa"]))
        self.assertEqual((config.models, config.outputs, config.output_dir), (("VideoMaMa",), ("combined",), None))
        for data in ({"models": ["x"]}, {"outputs": []}, {"strange": 1}, {"work_dir": str(self.shared / "w")},
                     {"output_dir": str(self.root / "work-one")}, {"sammie_path": str(self.root)}):
            with self.subTest(data=data), self.assertRaises(queue.ConfigError):
                worker.load_worker_config(self.config(**data))
        for name in ("worker.example.yaml", "worker.example.es.yaml"):
            data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
            data.update(jobs_dir=str(self.shared), work_dir=str(self.root / "w"), sammie_path=str(self.sammie))
            path = self.root / "example.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            worker.load_worker_config(path)

    def test_renders_everything_once_and_reports_each_result(self):
        ids = {name: self.send(name) for name in ("good", "crash", "no-points", "missing-frame")}
        results = self.worker(job_retries=0).run(once=True)
        self.assertEqual(Counter(results), {"completed": 1, "failed": 2, "review": 1})
        job = self.job(ids["good"])
        self.assertEqual(job.output, job.path / "output")
        self.assertEqual(queue.validate_sequence(job.output / "combined", 3, 64, 48).frame_count, 3)
        self.assertTrue((job.output / "combined" / "good.0000.png").exists())
        self.assertIn(str(job.input), (job.output / "report.txt").read_text())
        self.assertEqual(job.status["frames"], 3)
        self.assertEqual(self.state(ids["no-points"]), "review")
        self.assertIn("7", self.job(ids["crash"]).status["error"])
        self.assertFalse((self.job(ids["missing-frame"]).path / "output").exists())
        self.assertEqual(self.worker().run(once=True), [])
        self.assertEqual(self.jobs.workers()[0]["state"], "stopped")
        self.assertEqual(list((self.root / "work-one").glob("staging")), [])

    def test_retry_keeps_the_previous_result(self):
        job_id = self.send("good")
        self.worker().run(once=True)
        self.jobs.retry(self.job(job_id))
        self.assertEqual(self.worker().run(once=True), ["completed"])
        job = self.job(job_id)
        self.assertEqual(job.claim, 2)
        self.assertTrue((job.path / "replaced-2" / "report.txt").exists())
        self.assertTrue((job.path / "output" / "report.txt").exists())

    def test_another_output_folder(self):
        output = self.root / "results"
        output.mkdir()
        job_id = self.send("good")
        self.worker(output_dir=str(output)).run(once=True)
        self.assertEqual(self.job(job_id).output, output / job_id)
        self.assertTrue((output / job_id / "report.txt").exists())
        self.jobs.retry(self.job(job_id))
        self.worker(output_dir=str(output)).run(once=True)
        self.assertTrue((output / "replaced" / f"{job_id}-2" / "report.txt").exists())

    def test_cancel_a_running_job_and_pause(self):
        slow = self.send("slow")
        machine = self.worker()
        self.start(machine)
        wait_until(lambda: self.job(slow).status.get("stage") == "loading")
        self.jobs.pause(True)
        good = self.send("good")
        self.jobs.cancel(self.job(slow))
        wait_until(lambda: self.state(slow) == "cancelled")
        time.sleep(0.3)
        self.assertEqual(self.state(good), "waiting")
        self.jobs.pause(False)
        wait_until(lambda: self.state(good) == "completed")

    def test_a_machine_only_takes_what_it_can_render(self):
        big = self.send("big", needs={"model": "VideoMaMa", "resolution": 2160})
        other = self.send("other", needs={"model": "MatAnyone2", "resolution": 480})
        self.assertEqual(self.worker("small", models=["VideoMaMa"], max_resolution=1080).run(once=True), [])
        self.assertEqual(self.worker("large", models=["VideoMaMa"]).run(once=True), ["completed"])
        self.assertEqual((self.state(big), self.state(other)), ("completed", "waiting"))

    def test_an_orderly_stop_gives_the_job_back_at_once(self):
        job_id = self.send("slow")
        machine = self.worker()
        stop = self.start(machine)
        wait_until(lambda: self.job(job_id).status.get("stage") == "loading")
        stop()
        self.assertEqual(self.state(job_id), "waiting")

    def test_a_job_that_stops_every_machine_is_left(self):
        job_id = self.send("good")
        for _ in range(job_folder.MAX_ABANDONED):
            self.assertIsNotNone(self.jobs.claim(self.job(job_id), {"state": "running", "worker": "dead"}))
        machine = self.worker()
        self.start(machine)
        wait_until(lambda: self.state(job_id) == "failed")
        self.assertIn("3", self.job(job_id).status["error"])
        self.jobs.retry(self.job(job_id))
        wait_until(lambda: self.state(job_id) == "completed")

    def test_the_wrong_clock_of_another_machine_does_not_matter(self):
        job_id = self.send("good")
        claim = self.jobs.claim(self.job(job_id), {"state": "running", "worker": "other", "beat": "x"})
        machine = self.worker()
        self.start(machine)
        for beat in range(15):  # Alive, although its date is from 1999
            job_folder.write_json(claim / "status.json", {
                "state": "running", "worker": "other", "beat": beat, "started_at": "1999-01-01T00:00:00+00:00"})
            os.utime(claim / "status.json", (0, 0))
            time.sleep(0.1)
        self.assertEqual(self.job(job_id).claim, 1)
        wait_until(lambda: self.state(job_id) == "completed")

    def test_a_silent_machine_that_comes_back_discards_its_result(self):
        job_id = self.send("slow")
        machine = self.worker()
        self.start(machine)
        wait_until(lambda: self.job(job_id).status.get("stage") == "loading")
        self.jobs.claim(self.job(job_id), {"state": "completed", "worker": "other"})
        wait_until(lambda: machine.current is None)
        self.assertEqual(self.job(job_id).status, {"state": "completed", "worker": "other"})
        self.assertEqual(machine.results, [])

    def test_the_render_is_not_lost_if_the_network_goes_away(self):
        job_id = self.send("good")
        machine = self.worker()
        away = self.root / "unplugged"
        runs = []
        real = queue.SammieRunner.run

        def run(*args):
            runs.append(1)
            result = real(*args)
            self.shared.rename(away)
            return result
        with mock.patch.object(queue.SammieRunner, "run", run):
            self.start(machine)
            wait_until(away.exists)
            time.sleep(0.5)
            self.assertFalse(self.shared.exists())  # Nothing is written where the folder was
            away.rename(self.shared)
            wait_until(lambda: self.state(job_id) == "completed")
        self.assertEqual(len(runs), 1)

    def test_a_full_disk_fails_the_job_without_rendering_again(self):
        job_id = self.send("good")
        real, runs = queue.SammieRunner.run, []

        def run(*args):
            runs.append(1)
            return real(*args)
        full = queue.QueueError(os.strerror(errno.ENOSPC))
        with mock.patch.object(queue.SammieRunner, "run", run), \
                mock.patch.object(queue, "promote_output", side_effect=full) as promote:
            self.assertEqual(self.worker().run(once=True), ["failed"])
        self.assertEqual((len(runs), promote.call_count), (1, worker.DELIVERY_ATTEMPTS))
        self.assertIn("space", self.job(job_id).status["error"])

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_a_job_without_permissions_does_not_stop_the_others(self):
        closed, unreadable, good = (self.send(name) for name in ("closed", "unreadable", "good"))
        folder = self.shared / "jobs" / closed
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        (self.shared / "jobs" / unreadable / "job.json").chmod(0)
        machine = self.worker()
        self.assertEqual(sorted(machine.run(once=True)), ["completed", "failed", "failed"])
        self.assertEqual(set(machine.left_out), {closed, unreadable})
        self.assertEqual(self.state(good), "completed")
        folder.chmod(0o755)
        self.assertEqual(self.worker().run(once=True).count("completed"), 1)
        self.assertEqual(self.state(closed), "completed")

    def test_a_claim_that_cannot_be_written_is_given_back(self):
        job = self.job(self.send("one"))
        with mock.patch.object(job_folder, "write_json", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.jobs.claim(job, {"state": "running"})
        self.assertEqual(self.state(job.id), "waiting")

    def test_a_job_with_an_impossible_input_name_is_ignored(self):
        path = self.shared / "jobs" / self.send("one") / "job.json"
        for name in ("a\0b", ".."):
            path.write_text(json.dumps({"input": name}), encoding="utf-8")
            self.assertEqual(self.worker().run(once=True), [])

    def test_a_project_that_is_not_complete(self):
        job_id = self.send("good")
        self.job(job_id).input.write_bytes(b"go")
        self.assertEqual(self.worker().run(once=True), ["failed"])
        self.assertIn("not complete", self.job(job_id).status["error"])

    def test_it_waits_for_a_folder_that_is_not_mounted_yet(self):
        self.shared.rename(self.root / "later")
        self.shared.mkdir()
        with self.assertRaisesRegex(queue.QueueError, "not a folder"):
            self.worker().run(once=True)
        self.start(self.worker())
        time.sleep(0.2)
        self.assertEqual(list(self.shared.iterdir()), [])
        self.shared.rmdir()
        (self.root / "later").rename(self.shared)
        job_id = self.send("good")
        wait_until(lambda: self.state(job_id) == "completed")

    def test_only_one_program_for_each_work_folder(self):
        machine = self.worker()
        self.addCleanup(machine.lock.release)
        with self.assertRaises(queue.QueueError):
            self.worker()


class SeveralMachinesTests(WorkerCase):
    CODE = (
        "import sys; from roto_render_queue import worker, job_folder\n"
        "for name, value in {fast}.items(): setattr(worker, name, value)\n"
        "job_folder.BEAT_SECONDS = 0.2; job_folder.SILENCE_SECONDS = 2\n"
        "raise SystemExit(worker.main(sys.argv[1:]))"
    )

    def program(self, name, *options):
        process = subprocess.Popen(
            [sys.executable, "-c", self.CODE.format(fast=FAST), "--config", str(self.config(name)), *options],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def end():
            if process.poll() is None:
                process.kill()
            process.wait()
        self.addCleanup(end)
        return process

    def test_three_machines_share_the_jobs_and_one_dies(self):
        ids = [self.send(f"shot{number}") for number in range(12)]
        slow = self.send("slow")
        self.jobs.set_priority(self.job(slow), 1)
        victim = self.program("victim")
        wait_until(lambda: self.job(slow).status.get("stage") == "loading")
        os.kill(victim.pid, signal.SIGKILL)
        victim.wait()
        others = [self.program(name) for name in ("second", "third")]
        wait_until(lambda: all(self.state(job_id) == "completed" for job_id in ids), 40)
        wait_until(lambda: self.job(slow).claim == 2 and self.job(slow).status.get("stage") == "loading", 40)
        self.assertEqual([self.job(job_id).claim for job_id in ids], [1] * len(ids))  # Nothing twice
        names = {self.job(job_id).status["worker_name"] for job_id in ids}
        self.assertEqual(names, {"second", "third"})
        self.jobs.cancel(self.job(slow))
        wait_until(lambda: self.state(slow) == "cancelled")
        for process in others:
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(15), 130)
        states = {machine["name"]: machine["state"] for machine in self.jobs.workers()}
        self.assertEqual((states["second"], states["third"]), ("stopped", "stopped"))

    def test_command_line(self):
        def run(*options, config=None):
            return subprocess.run(
                [sys.executable, str(ROOT / "roto_render_queue" / "worker.py"), "--config",
                 str(config or self.config()), *options], capture_output=True, text=True, timeout=30)
        self.assertEqual(run("--create").returncode, 0)
        job_id = self.send("good")
        done = run("--once")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.state(job_id), "completed")
        self.send("crash")
        self.assertEqual(run("--once").returncode, 1)
        empty = self.root / "empty"
        empty.mkdir()
        done = run("--once", config=self.config("two", jobs_dir=str(empty), language="es"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("No es una carpeta de trabajos", done.stderr)


class GpuMemoryTests(WorkerCase):
    def test_waits_for_the_memory_of_the_gpu(self):
        waits, gives_up = self.send("oom"), self.send("oom-always")
        with (
            mock.patch.object(queue.SammieRunner, "_free_memory", return_value=2**40),
            mock.patch.object(queue, "GPU_CHECK_SECONDS", 0.01),
        ):
            self.worker(gpu_wait=1).run(once=True)
        self.assertEqual((self.state(waits), self.state(gives_up)), ("completed", "failed"))


if __name__ == "__main__":
    unittest.main()
