"""The list of jobs: one per thing, kept for the next start, and never a reason to wait for the disk."""
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

import jobs
from jobs import JobStore


class JobTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path, self.events, self.now = Path(folder.name) / "runtime" / "jobs.db", [], 1000.0

    def store(self, path="", **more):
        store = JobStore(self.path if path == "" else path, lambda event, **what: self.events.append((event, what)),
                         lambda: self.now, **more)
        self.addCleanup(store.close)
        store.open()
        return store

    def saved(self):
        """What stands in the file, read by a stranger after the store has let go of it."""
        file = sqlite3.connect(self.path)
        try:
            return {row[0]: row[1:] for row in file.execute("SELECT id, state, stage, percent FROM jobs")}
        finally:
            file.close()

    def test_one_job_at_a_time_for_each_thing(self):
        store = self.store(None)
        first = store.want("download", "row1", "Houdini")
        self.assertEqual(store.want("download", "row1")["id"], first["id"])
        self.assertNotEqual(store.want("analysis", "row1")["id"], first["id"])
        self.assertNotEqual(store.want("download", "row2")["id"], first["id"])
        self.assertTrue(store.step(first["id"], state="running", stage="downloading", percent=40))
        self.assertFalse(store.step(first["id"], percent=40))
        self.assertTrue(store.end(first["id"], "done"))
        self.assertEqual((store.get(first["id"])["state"], store.get(first["id"])["percent"]), ("done", 100))
        self.assertFalse(store.step(first["id"], percent=50), "Late words change nothing any more.")
        again = store.want("download", "row1")
        self.assertNotEqual(again["id"], first["id"])
        self.assertEqual(store.last("download", "row1")["id"], again["id"])
        self.assertEqual([job["kind"] for job in store.active()], ["analysis", "download", "download"])
        self.assertEqual([job["item"] for job in store.active("download")], ["row2", "row1"])
        self.assertIsNone(store.get("j_nothing"))
        self.assertIsNone(store.last("mix", "row1"))

    def test_nobody_can_change_a_job_from_outside(self):
        store = self.store(None)
        job = store.want("download", "row1")
        job["state"] = "done"
        store.active()[0]["state"] = "failed"
        store.get(job["id"])["state"] = store.last("download", "row1")["state"] = "expired"
        self.assertEqual(store.get(job["id"])["state"], "queued")

    def test_what_an_earlier_start_left_unfinished_is_over(self):
        store = self.store()
        old, waits, done = (store.want("download", item)["id"] for item in ("row1", "row2", "row3"))
        store.step(old, state="running", stage="downloading")
        store.step(waits, state="waiting", stage="waiting")
        store.end(done, "done")
        store.close()
        self.assertEqual({row[0] for row in self.saved().values()}, {"running", "waiting", "done"})
        self.now += 60
        store = self.store()
        self.assertEqual(store.active(), [])
        self.assertEqual([store.get(one)["state"] for one in (old, waits, done)], ["expired", "expired", "done"])
        self.assertEqual([(event, more["flowId"]) for event, more in self.events], [("job-expired", old), ("job-expired", waits)])
        self.assertNotEqual(store.want("download", "row1")["id"], old, "A new wish is a new job.")
        store.close()
        self.assertEqual(self.saved()[old][0], "expired")

    def test_a_crash_right_after_the_start_still_leaves_the_old_jobs_expired(self):
        store = self.store()
        job = store.want("download", "row1")
        store.close()
        self.store()  # Nothing is asked of this one.
        home, until, state = self.path, time.monotonic() + 5, ""
        while state != "expired" and time.monotonic() < until:
            time.sleep(.05)
            folder = home.parent.with_name("left")
            shutil.rmtree(folder, ignore_errors=True)
            shutil.copytree(home.parent, folder)  # The files as they lie there while it still runs.
            self.path = folder / home.name
            state = self.saved()[job["id"]][0]
        self.assertEqual(state, "expired")

    def test_the_newest_job_of_every_thing_at_once(self):
        store = self.store(None)
        store.end(store.want("download", "row1")["id"], "failed", "refused", "No.")
        new = store.want("download", "row1")
        failed = store.want("download", "row2")
        store.end(failed["id"], "failed", "blocked", "Not now.")
        store.want("analysis", "row3")
        latest = store.latest("download")
        self.assertEqual({item: (job["id"], job["state"]) for item, job in latest.items()},
                         {"row1": (new["id"], "queued"), "row2": (failed["id"], "failed")})
        latest["row1"]["state"] = "done"
        self.assertEqual(store.get(new["id"])["state"], "queued")

    def test_nobody_waits_for_the_disk(self):
        store, free, held = self.store(), threading.Event(), threading.Event()
        file = store._file

        class Slow:
            def execute(self, *line):
                held.set()
                free.wait(10)
                return file.execute(*line)

            def __getattr__(self, name):
                return getattr(file, name)

        store._file = Slow()
        first = store.want("download", "row1")
        self.assertTrue(held.wait(5))
        began = time.perf_counter()
        for percent in range(200):
            store.step(first["id"], state="running", percent=percent)
        store.want("download", "row2")
        self.assertLess(time.perf_counter() - began, 5)  # The disk lets go after ten.
        # Third Hand is closed in this moment. What came while the disk was busy still gets there.
        closing = threading.Thread(target=store.close)
        closing.start()
        while not store._closing:
            time.sleep(.001)
        free.set()
        closing.join(10)
        self.assertEqual(sorted(row[0] for row in self.saved().values()), ["queued", "running"])

    def test_a_job_keeps_its_place_when_the_clock_stands_still(self):
        store = self.store()
        made = []
        for _ in range(30):
            made.append(store.want("download", "row1")["id"])
            store.end(made[-1], "done")
        store.close()
        store = self.store()
        self.assertEqual(list(store.jobs), made)
        self.assertEqual(store.last("download", "row1")["id"], made[-1])

    def test_percent_alone_are_not_written(self):
        store = self.store()
        job = store.want("download", "row1")
        store._save()
        store.step(job["id"], state="running", stage="downloading", percent=1)
        store._save()
        store.step(job["id"], percent=50)
        self.assertEqual(store.get(job["id"])["percent"], 50)
        store.close()
        self.assertEqual(self.saved()[job["id"]], ("running", "downloading", 1))

    def test_a_second_third_hand_leaves_the_jobs_of_the_first_alone(self):
        first = self.store()
        job = first.want("download", "row1")
        second = self.store()
        self.assertEqual((second.active(), self.events[-1][0]), ([], "jobs-in-memory"))
        second.want("download", "row2")
        second.close()
        self.assertEqual(first.get(job["id"])["state"], "queued")
        first.close()
        self.assertEqual(list(self.saved()), [job["id"]])

    def test_a_damaged_file_is_put_aside(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"this is no database, " * 100)
        store = self.store()
        store.want("download", "row1")
        store.close()
        self.assertEqual(len(self.saved()), 1)
        self.assertTrue(self.path.with_suffix(".broken").read_bytes().startswith(b"this is no database"))

    def test_the_file_of_another_version_starts_empty(self):
        self.path.parent.mkdir(parents=True)
        file = sqlite3.connect(self.path)
        file.executescript("CREATE TABLE jobs (id TEXT, what TEXT); INSERT INTO jobs VALUES ('1', '2'); PRAGMA user_version=99")
        file.close()
        store = self.store()
        job = store.want("download", "row1")
        store.close()
        self.assertEqual(list(self.saved()), [job["id"]])

    def test_a_write_that_failed_is_tried_again_with_the_next_change(self):
        store = self.store()
        file, store._file = store._file, None

        class Full:
            def execute(self, line, *values):
                raise sqlite3.OperationalError("database or disk is full")
            executemany = execute

        store._file = Full()
        first = store.want("download", "row1")
        until = time.monotonic() + 5
        while not self.events and time.monotonic() < until:
            time.sleep(.01)
        self.assertEqual(self.events[0][0], "jobs-not-saved")
        store._file = file
        second = store.want("download", "row2")
        store.close()
        self.assertEqual(set(self.saved()), {first["id"], second["id"]})

    def test_old_jobs_are_forgotten(self):
        store = self.store()
        old = store.want("download", "row0")
        store.end(old["id"], "failed", "refused", "The site refused it.")
        store._save()
        running = store.want("analysis", "row0")
        self.now += jobs.KEEP + 1
        new = store.want("download", "row1")
        self.assertIsNone(store.get(old["id"]))
        self.assertEqual([job["id"] for job in store.active()], [running["id"], new["id"]])
        for number in range(jobs.MOST + 5):
            store.end(store.want("mix", str(number))["id"], "done")
        store.want("mix", "last")
        self.assertEqual(sum(job["state"] == "done" for job in store.jobs.values()), jobs.MOST)
        store.close()
        self.assertNotIn(old["id"], self.saved())
        self.assertEqual(len(self.saved()), jobs.MOST + 3)


if __name__ == "__main__":
    unittest.main()
