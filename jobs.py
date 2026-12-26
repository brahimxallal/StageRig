"""The jobs of Third Hand: downloads, analyses and videos. Each has a number that a phone can ask for.

Questions are answered from memory. A small SQLite file keeps the list for the next start, and only a thread of its own
writes there, so nobody who holds a lock waits for the disk. The list is news, not the truth: which songs and videos
there are stands in the library and next to the videos."""
import contextlib
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

ACTIVE = ("queued", "running", "waiting")
ENDED = ("done", "failed", "cancelled", "expired")
KEEP, MOST = 30 * 86400, 1000  # Seconds and number of the ended jobs that are remembered.
FIELDS = {"id": "TEXT PRIMARY KEY", "kind": "TEXT", "item": "TEXT", "title": "TEXT", "state": "TEXT", "stage": "TEXT",
          "percent": "INTEGER", "code": "TEXT", "text": "TEXT", "tries": "INTEGER", "asked": "REAL", "changed": "REAL"}
LAYOUT = 1  # Another number in the file means other columns. Then the list starts empty.


class JobStore:
    """Every method may be called from any thread and with any lock held. A job goes out as a copy."""

    def __init__(self, path=None, log=lambda event, **more: None, clock=time.time):
        self.path, self.log, self.clock = path and Path(path), log, clock
        self.lock = threading.Lock()
        self.jobs, self._new, self._file, self._thread, self._newest = {}, set(), None, None, 0
        self._news, self._closing = threading.Event(), False

    # --- The file ---

    def open(self):
        """Read what the last start left. Its unfinished jobs are over: what is still wanted gets a new one."""
        if not self.path or self._file:
            return
        try:
            self._file, rows = self._read()
        except (sqlite3.Error, OSError) as error:  # Another Third Hand has it, or the disk doesn't let us.
            self.log("jobs-in-memory", level="warn", reason=str(error))
            return
        now = self.clock()
        with self.lock:
            left = [job for job in rows if job["state"] in ACTIVE]
            for job in left:
                job.update(state="expired", stage="", changed=now)
            self.jobs = {**{job["id"]: job for job in rows}, **self.jobs}
            self._new |= {job["id"] for job in left}
            self._forget(now)
        if left:  # Without this a crash in the next minutes would leave them unfinished in the file.
            self._news.set()
        for job in left[-20:]:
            self.log("job-expired", flowId=job["id"], kind=job["kind"], item=job["item"], reason="Left from an earlier start")
        self._thread = threading.Thread(target=self._write, name="jobs", daemon=True)
        self._thread.start()

    def _read(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for again in (False, True):
            file = sqlite3.connect(self.path, timeout=1, isolation_level=None, check_same_thread=False)
            try:
                # Exclusive: a second Third Hand would take the jobs of this one for abandoned ones.
                for line in ("PRAGMA locking_mode=EXCLUSIVE", "PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "BEGIN IMMEDIATE"):
                    file.execute(line).fetchall()
                if file.execute("PRAGMA user_version").fetchone()[0] != LAYOUT:
                    file.execute("DROP TABLE IF EXISTS jobs")
                    file.execute("PRAGMA user_version=%d" % LAYOUT)
                file.execute("CREATE TABLE IF NOT EXISTS jobs (%s)" % ", ".join(" ".join(pair) for pair in FIELDS.items()))
                rows = file.execute("SELECT %s FROM jobs ORDER BY asked" % ", ".join(FIELDS)).fetchall()
                file.execute("COMMIT")
                return file, [dict(zip(FIELDS, row)) for row in rows]
            except sqlite3.DatabaseError as error:
                file.close()
                if again or isinstance(error, sqlite3.OperationalError):
                    raise
                os.replace(self.path, self.path.with_suffix(".broken"))
                for more in ("-wal", "-shm"):
                    with contextlib.suppress(OSError):
                        os.unlink(str(self.path) + more)

    def _write(self):
        """The thread of the file. What follows closely becomes one transaction."""
        while not self._closing:
            self._news.wait()
            time.sleep(0 if self._closing else 0.3)
            self._save()

    def _save(self):
        self._news.clear()
        with self.lock:
            new, self._new = self._new, set()
            rows = [tuple(self.jobs[one].values()) for one in new if one in self.jobs]
            gone = [(one,) for one in new if one not in self.jobs]
        try:
            self._file.execute("BEGIN IMMEDIATE")
            self._file.executemany("INSERT OR REPLACE INTO jobs VALUES (%s)" % ", ".join("?" * len(FIELDS)), rows)
            self._file.executemany("DELETE FROM jobs WHERE id = ?", gone)
            self._file.execute("COMMIT")
        except sqlite3.Error as error:  # A full disk. The next change tries all of it again.
            with contextlib.suppress(sqlite3.Error):
                self._file.execute("ROLLBACK")
            with self.lock:
                self._new |= new
            self.log("jobs-not-saved", level="warn", reason=str(error))

    def close(self):
        if self._thread:
            self._closing = True
            self._news.set()
            self._thread.join(5)
            self._save()
            self._file.close()
            self._thread = self._file = None

    # --- The jobs ---

    def want(self, kind, item, title="", stage=""):
        """The unfinished job of this kind for this item. It is made if there is none."""
        with self.lock:
            job = self._last(kind, item)
            if not job or job["state"] in ENDED:
                self._newest = now = max(self.clock(), self._newest + 1e-5)  # The clock of Windows can stand still for 15 ms.
                job = dict(zip(FIELDS, ("j_" + secrets.token_hex(6), kind, item, title, "queued", stage, 0, "", "", 0, now, now)))
                self.jobs[job["id"]] = job
                self._forget(now)
                self._changed(job)
            return dict(job)

    def step(self, number, **new):
        """What is new about an unfinished job. Percent alone aren't worth a visit to the disk."""
        with self.lock:
            job = self.jobs.get(number)
            if not job or job["state"] in ENDED or all(job[key] == value for key, value in new.items()):
                return False
            job.update(new, changed=self.clock())
            if set(new) != {"percent"}:
                self._changed(job)
            return True

    def end(self, number, state, code="", text=""):
        return self.step(number, state=state, code=code, text=text, **({"percent": 100} if state == "done" else {}))

    def get(self, number):
        with self.lock:
            return dict(self.jobs[number]) if number in self.jobs else None

    def last(self, kind, item):
        """The newest job of this kind for this item, or None."""
        with self.lock:
            job = self._last(kind, item)
            return job and dict(job)

    def latest(self, kind):
        """The newest job of this kind for every item, in one pass: {item: job}."""
        with self.lock:
            return {job["item"]: dict(job) for job in self.jobs.values() if job["kind"] == kind}

    def active(self, *kinds):
        """The unfinished jobs, oldest first. Without a kind all of them."""
        with self.lock:
            return [dict(job) for job in self.jobs.values() if job["state"] in ACTIVE and (not kinds or job["kind"] in kinds)]

    def _last(self, kind, item):
        return next((job for job in reversed(self.jobs.values()) if job["item"] == item and job["kind"] == kind), None)

    def _changed(self, job):
        self._new.add(job["id"])
        self._news.set()

    def _forget(self, now):
        ended = [job for job in self.jobs.values() if job["state"] in ENDED]
        for place, job in enumerate(ended):
            if now - job["changed"] > KEEP or place < len(ended) - MOST:
                del self.jobs[job["id"]]
                self._changed(job)
