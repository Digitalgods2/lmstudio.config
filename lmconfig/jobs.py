"""Background jobs: long tasks run one at a time on a worker thread and report progress.

The page polls a job's progress, so a task keeps running when the page is closed, as long
as the app itself (run.bat / run.sh) stays open.
"""
import itertools
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone

KEEP_FINISHED = 30  # finished jobs kept in memory for the page to show


class InsufficientMemory(RuntimeError):
    """A benchmark was blocked before loading the model."""


class Cancelled(Exception):
    """Raised inside a job when the user stops it."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Job:
    def __init__(self, job_id, kind, title, rel=None, estimate_s=None):
        self.id, self.kind, self.title, self.rel = job_id, kind, title, rel
        self.estimate_s = estimate_s
        self.status = "queued"  # queued | running | done | failed | cancelled
        self.created_at, self.started_at, self.finished_at = _now(), None, None
        self._t0 = None
        self.stage, self.step, self.total = "Waiting for the job ahead of it to finish", 0, None
        self.log, self.result, self.error = [], None, None
        self._cancel = threading.Event()
        self._lock = threading.Lock()

    # Called from the task while it runs.
    def progress(self, stage, step=None, total=None):
        with self._lock:
            self.stage = stage
            if total is not None:
                self.total = total
            if step is not None:
                self.step = step
            self.log.append((round(time.time() - (self._t0 or time.time())), stage))
            del self.log[:-200]
        self.check()

    def advance(self, stage):
        """Move one step forward and describe the new step."""
        self.progress(stage, step=self.step + 1)

    def check(self):
        if self._cancel.is_set():
            raise Cancelled()

    @property
    def cancelled(self):
        return self._cancel.is_set()

    def eta_s(self):
        if self.status != "running" or not self._t0:
            return self.estimate_s if self.status == "queued" else None
        elapsed = time.time() - self._t0
        if self.total and self.step:
            return max(0, elapsed / self.step * (self.total - self.step))
        if self.estimate_s:
            return max(0, self.estimate_s - elapsed)
        return None

    def snapshot(self, with_result=False):
        with self._lock:
            out = {"id": self.id, "kind": self.kind, "title": self.title, "rel": self.rel,
                   "status": self.status, "created_at": self.created_at, "started_at": self.started_at,
                   "finished_at": self.finished_at, "stage": self.stage, "step": self.step, "total": self.total,
                   "elapsed_s": round(time.time() - self._t0) if self._t0 and not self.finished_at else None,
                   "eta_s": None, "error": self.error, "log": list(self.log[-40:]),
                   "cancel_requested": self._cancel.is_set()}
        eta = self.eta_s()
        out["eta_s"] = round(eta) if eta is not None else None
        if with_result:
            out["result"] = self.result
        return out


class Runner:
    """Runs submitted jobs one after another on a single worker thread."""

    def __init__(self):
        self._jobs = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._thread = threading.Thread(target=self._work, name="lmconfig-jobs", daemon=True)
        self._thread.start()

    def submit(self, kind, title, fn, rel=None, estimate_s=None):
        """fn(job) -> result. Returns the queued job."""
        job = Job(next(self._ids), kind, title, rel, estimate_s)
        job._fn = fn
        with self._wake:
            self._jobs.append(job)
            self._wake.notify()
        return job

    def get(self, job_id):
        with self._lock:
            return next((j for j in self._jobs if j.id == job_id), None)

    def list(self):
        with self._lock:
            return list(self._jobs)

    def active(self):
        return [j for j in self.list() if j.status in ("queued", "running")]

    def cancel(self, job_id):
        job = self.get(job_id)
        if not job or job.status not in ("queued", "running"):
            return job
        job._cancel.set()
        with self._lock:
            if job.status == "queued":  # never started: drop it now
                job._fn = None  # release captured inputs, including per-run research credentials
                job.status, job.finished_at, job.stage = "cancelled", _now(), "Stopped before it started"
        return job

    def _next(self):
        with self._wake:
            while True:
                job = next((j for j in self._jobs if j.status == "queued"), None)
                if job:
                    job.status, job.started_at, job._t0 = "running", _now(), time.time()
                    job.stage = "Starting"
                    return job
                self._wake.wait()

    def _work(self):
        while True:
            job = self._next()
            awake = _KeepAwake()
            try:
                job.result = job._fn(job)
                job.status, job.stage = "done", "Finished"
            except Cancelled:
                job.status, job.stage = "cancelled", "Stopped"
            except Exception as e:  # report it on the job, keep the worker alive
                if job.cancelled:  # stopping aborts the request in flight, which surfaces as an error
                    job.status, job.stage = "cancelled", "Stopped"
                else:
                    job.status, job.error = "failed", "%s" % e if isinstance(e, (ValueError, RuntimeError)) else "%s: %s" % (type(e).__name__, e)
                    job.stage = "Failed"
                    if not isinstance(e, InsufficientMemory):
                        traceback.print_exc()
            finally:
                awake.release()
                job.finished_at = _now()
                job._fn = None
                self._prune()

    def _prune(self):
        with self._lock:
            done = [j for j in self._jobs if j.status not in ("queued", "running")]
            for j in done[:-KEEP_FINISHED]:
                self._jobs.remove(j)


class _KeepAwake:
    """Keep the computer from sleeping while a job runs (Windows and macOS)."""

    def __init__(self):
        self._proc = None
        try:
            if sys.platform == "win32":
                import ctypes
                # ES_CONTINUOUS | ES_SYSTEM_REQUIRED, for the worker thread
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
            elif sys.platform == "darwin":
                import os
                self._proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass  # best effort

    def release(self):
        try:
            if sys.platform == "win32":
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            elif self._proc:
                self._proc.terminate()
        except Exception:
            pass
