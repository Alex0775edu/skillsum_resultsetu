"""
Bulk Result Processor Orchestrator.
Manages background job queues, privacy-conscious logging, automated TTL retention,
and export generation.

Durability: the job object is a view over state kept in a job store (see
``engine/jobstore.py``). Every step writes the state back, and every generated
file is written to the store, so a status poll or a download served by a
different server instance still sees the batch. On a single long-running
instance the same code drives a worker thread; on serverless hosts the status
poll advances the job, and a short lease stops two instances from working on
the same record at once.
"""
import os
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional

from connectors.base import BaseConnector, StudentResult
from connectors.registry import get_registry
from brand_config import JOB_RETENTION_MINUTES
from engine.security import sanitize_job_id
from engine.jobstore import BaseJobStore, StoreUnavailable, get_job_store
from .exporter import ResultExporter


def _browser_hint(message: str) -> str:
    """Explain the common serverless failure mode in plain words."""
    lowered = message.lower()
    if "driver" in lowered or "chrome" in lowered or "browser" in lowered:
        return ("This server has no browser installed, so live portal scraping cannot run here. "
                "Use the demo portal, or run the app locally / on a host with Chrome available.")
    return "The portal connector could not start. Check the portal URL and try again."


MAX_JOB_RUNTIME_SECONDS = 15 * 60
MAX_JOBS_IN_MEMORY = 250
# Jobs that may be queued or running at once. Work above MAX_WORKER_THREADS
# waits in the queue instead of failing, so a burst of users slows down rather
# than getting errors.
MAX_ACTIVE_JOBS = 100
MAX_WORKER_THREADS = 32
MAX_ACTIVE_JOBS_PER_CLIENT = 5
# How long one instance may hold a job before another may take it over. The
# holder renews it as it works, so this only expires when the holder dies.
LEASE_SECONDS = 60
# Records processed per status poll on a serverless host (kept small so the
# request stays well inside the function time limit).
PUMP_RECORDS = 2
PUMP_TIME_BUDGET = 6.0
EXPORT_KEYS = ("consolidated_excel", "subject_excel", "marksheets_zip", "complete_zip")


class ProcessingJob:
    """Represents a bulk processing session."""

    def __init__(
        self,
        job_id: str,
        portal_url: str,
        connector_id: str,
        students: List[Dict[str, Any]],
        options: Dict[str, Any],
        storage_dir: str = "",
        client_key: str = "",
        access_token: str = "",
    ):
        self.job_id = sanitize_job_id(job_id)
        # Capability token: whoever holds it may read this job. It never appears
        # in logs, URLs printed by the server, or another user's responses.
        self.access_token = access_token or secrets.token_urlsafe(32)
        self.client_key = client_key
        self.lock = threading.Lock()
        self.portal_url = portal_url
        self.connector_id = connector_id
        self.students = students
        self.options = options
        self.storage_dir = storage_dir

        self.pdf_dir = os.path.join(storage_dir, "marksheets") if storage_dir else ""
        self.exports_dir = os.path.join(storage_dir, "exports") if storage_dir else ""
        for directory in (self.pdf_dir, self.exports_dir):
            if directory:
                os.makedirs(directory, exist_ok=True)

        self.status = "queued"  # queued, running, completed, cancelled, expired, failed
        self.next_index = 0  # next student index to process (resumable on serverless)
        self.last_progress_at = time.time()
        self.deadline = time.time() + MAX_JOB_RUNTIME_SECONDS
        self.inflight = None  # [index, started_at] of the record being processed
        self.is_cancelled = False
        self.created_at = time.time()
        self.total = len(students)
        self.processed = 0
        self.successful = 0
        self.failed = 0
        self.skipped = 0
        self.current_display = ""
        self.start_time: Optional[float] = None
        self.end_time: Optional[float] = None
        self.logs: List[str] = []
        # Enrollments waiting for a retry. The status poll drains this queue on
        # serverless hosts, where a daemon thread would be frozen mid-retry.
        self.retry_queue: List[str] = []

        # Store results keyed by enrollment
        self.results: Dict[str, StudentResult] = {}
        for s in students:
            enr = s.get("enrollment", "")
            self.results[enr] = StudentResult(
                enrollment=enr,
                student_name=s.get("name", ""),
                status="Pending"
            )

        # Artifact names inside the job store (not filesystem paths)
        self.generated_files = {key: None for key in EXPORT_KEYS}

    def add_log(self, message: str) -> None:
        """Add timestamped privacy-safe activity log message."""
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.logs.append(f"[{timestamp}] {message}")
        if len(self.logs) > 500:
            self.logs = self.logs[-500:]

    def get_progress_percent(self) -> float:
        if self.total == 0:
            return 100.0
        return round((self.processed / self.total) * 100, 1)

    def get_elapsed_seconds(self) -> float:
        if not self.start_time:
            return 0.0
        end = self.end_time or time.time()
        return round(end - self.start_time, 1)

    def expires_at_iso(self) -> str:
        """When this session's stored data is dropped (created_at + retention)."""
        expires = datetime.fromtimestamp(self.created_at) + timedelta(minutes=JOB_RETENTION_MINUTES)
        return expires.strftime("%Y-%m-%dT%H:%M:%S")

    def remaining_retries(self) -> int:
        return len(self.retry_queue)

    def to_dict(self) -> Dict[str, Any]:
        results = []
        for r in self.results.values():
            item = r.to_dict()
            # Never expose server filesystem paths or connector raw payloads.
            # ``pdf_path`` now holds a store artifact name, which the client
            # only ever sees as a boolean.
            item.pop("pdf_path", None)
            item.pop("pdf_artifact", None)
            item.pop("raw_data", None)
            item["has_pdf"] = bool(r.pdf_artifact or r.pdf_path)
            results.append(item)
        return {
            "job_id": self.job_id,
            "portal_url": self.portal_url,
            "connector_id": self.connector_id,
            "status": self.status,
            "total": self.total,
            "processed": self.processed,
            "successful": self.successful,
            "failed": self.failed,
            "skipped": self.skipped,
            "percent": self.get_progress_percent(),
            "elapsed_seconds": self.get_elapsed_seconds(),
            "current_display": self.current_display,
            "recent_logs": self.logs[-15:],
            "results": results,
            "expires_at": self.expires_at_iso(),
            "retries_pending": self.remaining_retries(),
            "files": {k: bool(v) for k, v in self.generated_files.items()},
        }

    # -- persistence -------------------------------------------------------
    def to_state(self) -> Dict[str, Any]:
        """JSON-safe snapshot written to the job store."""
        return {
            "job_id": self.job_id,
            "access_token": self.access_token,
            "client_key": self.client_key,
            "portal_url": self.portal_url,
            "connector_id": self.connector_id,
            "students": self.students,
            "options": self.options,
            "status": self.status,
            "next_index": self.next_index,
            "inflight": self.inflight,
            "is_cancelled": self.is_cancelled,
            "created_at": self.created_at,
            "deadline": self.deadline,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "total": self.total,
            "processed": self.processed,
            "successful": self.successful,
            "failed": self.failed,
            "skipped": self.skipped,
            "current_display": self.current_display,
            "last_progress_at": self.last_progress_at,
            "logs": self.logs[-200:],
            "retry_queue": list(self.retry_queue),
            "generated_files": dict(self.generated_files),
            "results": {enr: r.to_dict() for enr, r in self.results.items()},
        }

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> "ProcessingJob":
        job = cls(
            job_id=state["job_id"],
            portal_url=state.get("portal_url", ""),
            connector_id=state.get("connector_id", ""),
            students=state.get("students", []),
            options=state.get("options", {}),
            storage_dir="",
            client_key=state.get("client_key", ""),
            access_token=state.get("access_token", ""),
        )
        for field in ("status", "next_index", "is_cancelled", "created_at", "deadline",
                      "start_time", "end_time", "total", "processed", "successful",
                      "failed", "skipped", "current_display", "last_progress_at"):
            if field in state:
                setattr(job, field, state[field])
        job.inflight = tuple(state["inflight"]) if state.get("inflight") else None
        job.logs = list(state.get("logs", []))
        job.retry_queue = list(state.get("retry_queue", []))
        job.generated_files = {key: state.get("generated_files", {}).get(key) for key in EXPORT_KEYS}
        job.results = {}
        for enr, payload in (state.get("results") or {}).items():
            try:
                job.results[enr] = StudentResult.from_dict(payload)
            except Exception:
                job.results[enr] = StudentResult(enrollment=enr, status="Failed",
                                                 error_message="Stored record could not be restored.")
        return job


class BatchProcessor:
    """Manages bulk processing jobs, worker threads, and temporary file cleanup."""

    def __init__(self, base_storage_dir: str = "temp_storage", store: Optional[BaseJobStore] = None):
        self.base_storage_dir = base_storage_dir
        os.makedirs(self.base_storage_dir, exist_ok=True)
        self.store = store or get_job_store(self.base_storage_dir)
        self._lock = threading.Lock()
        self._running_workers = 0
        self._active = 0  # per-instance counter, used only as back-pressure

        # The retention thread is a convenience on a normal server. On a
        # serverless host the process is frozen between requests, so expiry is
        # also enforced on every read and by the store's own TTLs.
        self._cleaner_thread = threading.Thread(target=self._retention_cleaner_loop, daemon=True)
        self._cleaner_thread.start()

    # -- storage helpers ---------------------------------------------------
    def _ttl_seconds(self) -> int:
        return max(60, int(JOB_RETENTION_MINUTES * 60))

    def _save(self, job: ProcessingJob) -> None:
        self.store.save_state(job.job_id, job.to_state(), self._ttl_seconds())

    def _job_dir(self, job_id: str) -> str:
        return os.path.join(self.base_storage_dir, job_id)

    def _retention_cleaner_loop(self) -> None:
        """Periodically purge stored jobs older than JOB_RETENTION_MINUTES."""
        retention_seconds = JOB_RETENTION_MINUTES * 60
        while True:
            time.sleep(60)
            try:
                for job_id in self.store.list_job_ids():
                    state = self.store.load_state(job_id)
                    if not state:
                        continue
                    if (time.time() - float(state.get("created_at", 0))) > retention_seconds:
                        self.cleanup_job(job_id)
                self.store.purge_expired()
            except Exception:
                # A store hiccup must never kill the cleaner thread.
                continue

    # -- counts ------------------------------------------------------------
    def job_count(self) -> int:
        try:
            return len(self.store.list_job_ids())
        except Exception:
            return self._active

    def active_job_count(self) -> int:
        return self._active

    def can_accept_job(self, client_key: str = "") -> bool:
        """Back-pressure: refuse new work when this instance or client is full."""
        with self._lock:
            if self._active >= MAX_ACTIVE_JOBS:
                return False
        if client_key:
            try:
                mine = 0
                for job_id in self.store.client_job_ids(self._client_index_key(client_key)):
                    state = self.store.load_state(job_id)
                    if state and state.get("status") in ("queued", "running"):
                        mine += 1
                if mine >= MAX_ACTIVE_JOBS_PER_CLIENT:
                    return False
            except StoreUnavailable:
                raise
        return True

    @staticmethod
    def _client_index_key(client_key: str) -> str:
        # Keep the raw IP out of the store's key names.
        import hashlib
        return hashlib.sha256(str(client_key or "unknown").encode("utf-8")).hexdigest()[:24]

    # -- lifecycle ---------------------------------------------------------
    def create_job(
        self,
        portal_url: str,
        connector_id: str,
        students: List[Dict[str, Any]],
        options: Dict[str, Any],
        client_key: str = "",
        client_job_key: str = "",
    ) -> ProcessingJob:
        # Resume an interrupted batch instead of querying the portal again.
        if client_job_key:
            existing = self._resume_target(client_key, client_job_key)
            if existing:
                return existing

        # 24 random bytes -> 32 url-safe characters. Guessing a live job id is
        # not feasible, and the access token is a second, independent secret.
        job_id = sanitize_job_id(secrets.token_urlsafe(24))
        job = ProcessingJob(job_id, portal_url, connector_id, students, options,
                            self._job_dir(job_id), client_key)
        self._save(job)
        with self._lock:
            self._active += 1
        if client_key:
            self.store.add_client_job(self._client_index_key(client_key), job_id, self._ttl_seconds())
        if client_job_key:
            self.store.remember_client_key(self._resume_key(client_key, client_job_key), job_id, self._ttl_seconds())
        return job

    @staticmethod
    def _resume_key(client_key: str, client_job_key: str) -> str:
        import hashlib
        return hashlib.sha256(f"{client_key}|{client_job_key}".encode("utf-8")).hexdigest()[:40]

    def _resume_target(self, client_key: str, client_job_key: str) -> Optional[ProcessingJob]:
        try:
            job_id = self.store.job_id_for_client_key(self._resume_key(client_key, client_job_key))
        except StoreUnavailable:
            return None
        if not job_id:
            return None
        job = self.get_job(job_id)
        if not job or job.status in ("cancelled", "failed"):
            return None
        job.add_log("Resumed the existing batch after a lost status poll.")
        return job

    def find_resumable(self, client_key: str, client_job_key: str) -> Optional[ProcessingJob]:
        """Return the batch this browser already started, if it is still live."""
        if not client_job_key:
            return None
        return self._resume_target(client_key, client_job_key)

    def get_job(self, job_id: str) -> Optional[ProcessingJob]:
        try:
            clean_id = sanitize_job_id(job_id)
        except Exception:
            return None
        try:
            state = self.store.load_state(clean_id)
        except StoreUnavailable:
            raise
        if state is None:
            return None
        job = ProcessingJob.from_state(state)
        # Retention is enforced on read, not only by the cleaner thread, so an
        # expired session is never served on hosts where the thread is frozen.
        if (time.time() - job.created_at) > JOB_RETENTION_MINUTES * 60:
            self.cleanup_job(clean_id)
            return None
        return job

    def start_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job or job.status != "queued":
            return False
        # On a serverless host the background thread is frozen as soon as the
        # response is sent, and a frozen thread that already claimed a record
        # would stall the batch. There the poll drives the work instead.
        if os.environ.get("VERCEL"):
            return True
        self._dispatch()
        return True

    def _dispatch(self) -> None:
        """Start queued jobs while worker slots are free."""
        while True:
            with self._lock:
                if self._running_workers >= MAX_WORKER_THREADS:
                    return
            candidate = self._next_queued_job()
            if candidate is None:
                return
            with self._lock:
                self._running_workers += 1
            threading.Thread(target=self._worker_entry, args=(candidate,), daemon=True).start()

    def _next_queued_job(self) -> Optional[str]:
        try:
            for job_id in self.store.list_job_ids():
                state = self.store.load_state(job_id)
                if state and state.get("status") == "queued":
                    return job_id
        except StoreUnavailable:
            return None
        return None

    def _worker_entry(self, job_id: str) -> None:
        try:
            self._run_job_worker(job_id)
        except Exception as exc:
            try:
                job = self.get_job(job_id)
                if job:
                    job.add_log(f"Worker error: {str(exc)[:120]}")
                    self._save(job)
            except Exception:
                pass
        finally:
            with self._lock:
                self._running_workers = max(0, self._running_workers - 1)
            self._dispatch()

    def cancel_job(self, job_id: str) -> bool:
        """Cancel an in-flight bulk processing job."""
        job = self.get_job(job_id)
        if not job or job.status not in ("queued", "running"):
            return False
        job.is_cancelled = True
        job.status = "cancelled"
        job.retry_queue = []
        job.add_log("Processing cancelled by user request.")
        self._save(job)
        return True

    @staticmethod
    def _mask_id(identifier: str) -> str:
        """Privacy mask for student enrollment numbers in activity logs."""
        clean = str(identifier).strip()
        if len(clean) <= 4:
            return f"***{clean}"
        return f"...{clean[-4:]}"

    # -- retry -------------------------------------------------------------
    def retry_single(self, job_id: str, enrollment: str) -> bool:
        """Queue one failed student for another attempt."""
        job = self.get_job(job_id)
        if not job or job.status == "running":
            return False
        student_data = next((s for s in job.students if s.get("enrollment") == enrollment), None)
        if not student_data:
            return False
        if enrollment not in job.retry_queue:
            job.retry_queue.append(enrollment)
        job.status = "running"
        job.add_log(f"Queued a retry for one record ({self._mask_id(enrollment)})")
        self._save(job)
        self._kick_retry_worker(job.job_id)
        return True

    def retry_all_failed(self, job_id: str) -> bool:
        """Queue every failed record for another attempt."""
        job = self.get_job(job_id)
        if not job or job.status == "running":
            return False
        failed = [enr for enr, r in job.results.items() if r.status == "Failed"]
        if not failed:
            return False
        for enr in failed:
            if enr not in job.retry_queue:
                job.retry_queue.append(enr)
        job.status = "running"
        job.add_log(f"Queued {len(failed)} failed records for retry")
        self._save(job)
        self._kick_retry_worker(job.job_id)
        return True

    def _kick_retry_worker(self, job_id: str) -> None:
        """On a normal server a thread drains the retry queue; on serverless
        the status poll does it (a daemon thread would be frozen)."""
        if os.environ.get("VERCEL"):
            return
        threading.Thread(target=self._worker_entry, args=(job_id,), daemon=True).start()

    def _advance_retry(self, job: ProcessingJob, connector: BaseConnector,
                       max_records: Optional[int] = None, lease_token: Optional[str] = None) -> None:
        registry = get_registry()
        handled = 0
        while job.retry_queue:
            if max_records is not None and handled >= max_records:
                return
            enrollment = job.retry_queue[0]
            student = next((s for s in job.students if s.get("enrollment") == enrollment), None)
            if not student:
                job.retry_queue.pop(0)
                continue
            masked = self._mask_id(enrollment)
            job.current_display = f"Retry ({masked})"
            job.add_log(f"Retrying record ({masked})...")
            retry_options = dict(job.options)
            retry_options["force_download"] = True
            try:
                res = connector.fetch_result(job.portal_url, student, retry_options, job.pdf_dir or self._job_dir(job.job_id))
                if res.status in ("Success", "Cached"):
                    self._store_pdf_artifact(job, res)
            except Exception as exc:
                res = StudentResult(enrollment=enrollment, status="Failed",
                                    error_message=f"Retry exception: {str(exc)[:100]}")
            old = job.results.get(enrollment)
            if old and old.status == "Failed" and job.failed > 0:
                job.failed -= 1
            job.results[enrollment] = res
            if res.status in ("Success", "Cached"):
                job.successful += 1
                job.add_log(f"Retry succeeded for record ({masked})")
            else:
                job.failed += 1
                job.add_log(f"Retry failed for record ({masked}): {res.error_message}")
            job.retry_queue.pop(0)
            handled += 1
            if lease_token:
                self.store.renew_lease(f"job:{job.job_id}", lease_token, LEASE_SECONDS)
            self._save(job)
            time.sleep(0.2)

    # -- main loop ---------------------------------------------------------
    def _run_job_worker(self, job_id: str) -> None:
        """Run a job on a worker thread (normal server only)."""
        lease = self.store.acquire_lease(f"job:{job_id}", LEASE_SECONDS)
        if not lease:
            return
        try:
            job = self.get_job(job_id)
            if not job or job.status not in ("queued", "running"):
                return
            job.status = "running"
            job.start_time = job.start_time or time.time()
            job.add_log(f"Bulk processing started. Total student records: {job.total}")
            self._save(job)

            connector = get_registry().get_by_id(job.connector_id)
            if not connector:
                job.status = "failed"
                job.add_log(f"ERROR: Connector '{job.connector_id}' not found in registry.")
                self._save(job)
                return
            try:
                connector.initialize()
            except Exception as exc:
                job.status = "failed"
                job.add_log(f"Could not start the portal connector: {str(exc)[:140]}")
                job.add_log(_browser_hint(str(exc)))
                job.end_time = time.time()
                job.current_display = ""
                try:
                    connector.cleanup()
                except Exception:
                    pass
                self._save(job)
                return

            try:
                job.add_log(f"Connected to portal handler: {connector.name}")
                if job.retry_queue:
                    self._advance_retry(job, connector, lease_token=lease)
                else:
                    self._advance(job, connector, lease_token=lease)
            except Exception as exc:
                job.add_log(f"Fatal job error: {str(exc)[:120]}")
            finally:
                self._finish(job, connector)
        finally:
            self.store.release_lease(f"job:{job_id}", lease)

    def _should_save(self, job: ProcessingJob, handled: int, last_save: float) -> bool:
        if job.total <= 50:
            return True
        return handled % 5 == 0 or (time.time() - last_save) > 2.0

    def _process_one(self, job: ProcessingJob, index: int, student: Dict[str, Any],
                     connector: BaseConnector) -> None:
        """Fetch, verify and record one student's result."""
        enrollment = student.get("enrollment", "")
        masked = self._mask_id(enrollment)
        job.current_display = f"Record [{index}/{job.total}] ({masked})"
        job.add_log(f"Processing record [{index}/{job.total}] ({masked})...")

        try:
            res = connector.fetch_result(
                portal_url=job.portal_url,
                student_data=student,
                options=job.options,
                output_dir=job.pdf_dir or self._job_dir(job.job_id)
            )

            # Result verification & boundary check
            from engine.analytics import ResultVerifier
            res.verification_flags = ResultVerifier.verify(res)
            if res.verification_flags:
                res.is_verified = False

            # Ensure PDF exists if requested
            if job.options.get("download_pdf", True) and not res.pdf_path and res.status in ("Success", "Cached"):
                self._generate_pdf(job, res)

            self._store_pdf_artifact(job, res)

            with job.lock:
                job.results[enrollment] = res
                job.processed += 1
                if res.status in ("Success", "Cached"):
                    job.successful += 1
                elif res.status == "Skipped":
                    job.skipped += 1
                else:
                    job.failed += 1

            if res.status in ("Success", "Cached"):
                job.add_log(f"Record [{index}/{job.total}] extracted successfully")
            elif res.status == "Skipped":
                job.add_log(f"Record [{index}/{job.total}] skipped: {res.error_message}")
            else:
                job.add_log(f"Record [{index}/{job.total}] failed: {res.error_message}")

        except Exception as ex:
            with job.lock:
                job.processed += 1
                job.failed += 1
            err_res = StudentResult(
                enrollment=enrollment,
                student_name=student.get("name", ""),
                status="Failed",
                error_message=f"Processing exception: {str(ex)[:100]}"
            )
            job.results[enrollment] = err_res
            job.add_log(f"Exception on record [{index}/{job.total}]: {str(ex)[:80]}")

        job.last_progress_at = time.time()

    def _generate_pdf(self, job: ProcessingJob, res: StudentResult) -> None:
        base_name = "".join(ch for ch in res.enrollment if ch.isalnum() or ch in ("_", "-"))
        directory = job.pdf_dir or self._job_dir(job.job_id)
        try:
            os.makedirs(directory, exist_ok=True)
            gen_pdf = os.path.join(directory, f"{base_name}.pdf")
            ResultExporter.generate_individual_student_pdf(res, gen_pdf)
            if os.path.exists(gen_pdf):
                res.pdf_path = gen_pdf
        except Exception:
            pass

    def _store_pdf_artifact(self, job: ProcessingJob, res: StudentResult) -> None:
        """Copy a generated marksheet into the job store and keep its name."""
        path = res.pdf_path
        if not path:
            return
        try:
            if not os.path.exists(path):
                return
            with open(path, "rb") as handle:
                data = handle.read()
            name = "pdf-" + "".join(ch for ch in res.enrollment if ch.isalnum() or ch in ("_", "-")) + ".pdf"
            self.store.put_artifact(job.job_id, name, data, self._ttl_seconds())
            res.pdf_artifact = name
        except OSError:
            return

    def _advance(self, job: ProcessingJob, connector: BaseConnector,
                 max_records: Optional[int] = None, time_budget: Optional[float] = None,
                 lease_token: Optional[str] = None) -> None:
        """Process students from job.next_index onwards, optionally in bounded slices."""
        started = time.time()
        handled = 0
        last_save = time.time()
        while True:
            if job.is_cancelled:
                job.add_log("Processing cancelled by user request.")
                job.status = "cancelled"
                return
            if time.time() > job.deadline:
                job.status = "failed"
                job.add_log(
                    "Job stopped after reaching the maximum run time "
                    f"({MAX_JOB_RUNTIME_SECONDS // 60} minutes). Process fewer records per run."
                )
                return
            if max_records is not None and handled >= max_records:
                return
            if time_budget is not None and handled and (time.time() - started) >= time_budget:
                return
            # Claim the next record atomically so a poll and a worker can never
            # process the same student twice.
            with job.lock:
                # A worker frozen mid-record (serverless) leaves its claim
                # behind; hand that record back so it is not silently lost.
                if job.inflight and (time.time() - job.inflight[1]) > 20:
                    job.next_index = min(job.next_index, job.inflight[0])
                    job.inflight = None
                if job.next_index >= len(job.students):
                    return
                index = job.next_index
                job.next_index += 1
                job.inflight = (index, time.time())
            student = job.students[index]
            try:
                self._process_one(job, index + 1, student, connector)
            finally:
                with job.lock:
                    if job.inflight and job.inflight[0] == index:
                        job.inflight = None
            handled += 1
            if lease_token:
                self.store.renew_lease(f"job:{job.job_id}", lease_token, LEASE_SECONDS)
            if self._should_save(job, handled, last_save):
                self._save(job)
                last_save = time.time()
            # Polite delay between requests to respect university servers
            time.sleep(0.2)

    def _finish(self, job: ProcessingJob, connector: BaseConnector) -> None:
        """Close a job out: cleanup, exports and final status."""
        was_open = job.status in ("queued", "running")
        try:
            connector.cleanup()
        except Exception:
            pass
        job.end_time = time.time()
        job.current_display = ""

        # Generate export files before completing status
        try:
            self._generate_exports(job)
            job.add_log("Export packages generated successfully.")
        except Exception as exp_err:
            job.add_log(f"Export generation notice: {str(exp_err)[:120]}")

        if not job.is_cancelled and job.status != "failed":
            job.status = "completed"
        job.add_log(
            f"Job finished in {job.get_elapsed_seconds()}s. "
            f"Success: {job.successful}, Failed: {job.failed}, Skipped: {job.skipped}"
        )
        self._save(job)
        if job.client_key:
            try:
                self.store.remove_client_job(self._client_index_key(job.client_key), job.job_id)
            except Exception:
                pass
        if was_open:
            with self._lock:
                self._active = max(0, self._active - 1)

    def pump(self, job_id: str, max_records: int = PUMP_RECORDS,
             time_budget: float = PUMP_TIME_BUDGET) -> Optional[ProcessingJob]:
        """Advance a running job inside the current request.

        Serverless hosts freeze background threads as soon as the response is
        sent, so the status endpoint drives the work forward a couple of records
        at a time. A short lease means two instances never work on the same
        record: the second one simply reports the current state. When a real
        worker thread holds the lease this is a no-op.
        """
        job = self.get_job(job_id)
        if not job or job.status not in ("queued", "running"):
            return job
        lease = self.store.acquire_lease(f"job:{job.job_id}", LEASE_SECONDS)
        if not lease:
            return job
        try:
            # Re-read under the lease: another instance may have advanced it
            # between the read above and the lease.
            fresh = self.get_job(job_id)
            if fresh is not None:
                job = fresh
            if job.status not in ("queued", "running"):
                return job
            if job.status == "queued":
                job.status = "running"
                job.start_time = job.start_time or time.time()

            connector = get_registry().get_by_id(job.connector_id)
            if not connector:
                job.status = "failed"
                job.add_log(f"ERROR: Connector '{job.connector_id}' not found in registry.")
                self._save(job)
                return job
            try:
                connector.initialize()
            except Exception as exc:
                job.status = "failed"
                job.add_log(f"Could not start the portal connector: {str(exc)[:140]}")
                job.add_log(_browser_hint(str(exc)))
                self._save(job)
                return job

            try:
                if job.retry_queue:
                    self._advance_retry(job, connector, max_records=max_records, lease_token=lease)
                else:
                    self._advance(job, connector, max_records=max_records,
                                  time_budget=time_budget, lease_token=lease)
            except Exception as exc:
                job.add_log(f"Processing step error: {str(exc)[:120]}")

            finished = (
                job.status == "running"
                and job.next_index >= len(job.students)
                and not job.inflight
                and not job.retry_queue
            )
            if finished:
                self._finish(job, connector)
            else:
                try:
                    connector.cleanup()
                except Exception:
                    pass
                self._save(job)
            return job
        finally:
            self.store.release_lease(f"job:{job.job_id}", lease)

    # -- exports -----------------------------------------------------------
    def _generate_exports(self, job: ProcessingJob) -> None:
        """Create Excel sheets, PDF marksheets ZIP and the Complete Package ZIP,
        then move every file into the job store so any instance can serve it."""
        results_list = list(job.results.values())
        if not results_list:
            return

        work_dir = job.exports_dir or os.path.join(self._job_dir(job.job_id), "exports")
        os.makedirs(work_dir, exist_ok=True)
        try:
            cons_path = os.path.join(work_dir, "consolidated_results.xlsx")
            ResultExporter.generate_consolidated_excel(results_list, job.options, cons_path)
            self._put_artifact(job, "consolidated_excel", cons_path)

            subj_path = os.path.join(work_dir, "subject_wise_results.xlsx")
            ResultExporter.generate_subject_wise_excel(results_list, job.options, subj_path)
            self._put_artifact(job, "subject_excel", subj_path)

            pdf_files = self._collect_pdf_files(job, results_list, work_dir)

            if pdf_files:
                zip_marksheets = os.path.join(work_dir, "marksheets_archive.zip")
                ResultExporter.create_marksheets_zip(pdf_files, zip_marksheets)
                self._put_artifact(job, "marksheets_zip", zip_marksheets)

            summary_info = {
                "job_id": job.job_id,
                "portal_url": job.portal_url,
                "connector_id": job.connector_id,
                "total_records": job.total,
                "successful": job.successful,
                "failed": job.failed,
                "skipped": job.skipped,
                "duration_seconds": job.get_elapsed_seconds(),
                "export_timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }
            zip_complete = os.path.join(work_dir, "complete_result_package.zip")
            ResultExporter.create_complete_package_zip(
                consolidated_excel=cons_path,
                subject_excel=subj_path,
                pdf_files=pdf_files,
                summary_data=summary_info,
                zip_filepath=zip_complete
            )
            self._put_artifact(job, "complete_zip", zip_complete)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _collect_pdf_files(self, job: ProcessingJob, results_list: List[StudentResult],
                           work_dir: str) -> List[str]:
        """Local marksheet paths for the ZIPs.

        A batch resumed on another instance has no local PDF files; those are
        pulled back out of the job store so the archives are still complete.
        """
        files: List[str] = []
        for res in results_list:
            if res.pdf_path and os.path.exists(res.pdf_path) and not str(res.pdf_path).startswith("pdf-"):
                files.append(res.pdf_path)
                continue
            if not res.pdf_artifact:
                continue
            data = self.store.get_artifact(job.job_id, res.pdf_artifact)
            if not data:
                continue
            target = os.path.join(work_dir, res.pdf_artifact)
            with open(target, "wb") as handle:
                handle.write(data)
            files.append(target)
        return files

    def _put_artifact(self, job: ProcessingJob, key: str, path: str) -> None:
        with open(path, "rb") as handle:
            data = handle.read()
        self.store.put_artifact(job.job_id, key, data, self._ttl_seconds())
        job.generated_files[key] = key

    # -- cleanup -----------------------------------------------------------
    def cleanup_job(self, job_id: str) -> bool:
        """Delete this session's stored state and files immediately."""
        try:
            clean_id = sanitize_job_id(job_id)
        except Exception:
            return False
        job = None
        try:
            state = self.store.load_state(clean_id)
            job = ProcessingJob.from_state(state) if state else None
        except StoreUnavailable:
            raise
        self.store.delete_job(clean_id)
        shutil.rmtree(self._job_dir(clean_id), ignore_errors=True)
        if job and job.client_key:
            try:
                self.store.remove_client_job(self._client_index_key(job.client_key), clean_id)
            except Exception:
                pass
        if job and job.status in ("queued", "running"):
            with self._lock:
                self._active = max(0, self._active - 1)
        return True


_processor_instance: Optional[BatchProcessor] = None


def get_batch_processor(storage_dir: Optional[str] = None,
                        store: Optional[BaseJobStore] = None) -> BatchProcessor:
    global _processor_instance
    if _processor_instance is None:
        _processor_instance = BatchProcessor(storage_dir) if storage_dir else BatchProcessor()
    return _processor_instance


def reset_batch_processor() -> None:
    """Drop the singleton (tests swap the store between cases)."""
    global _processor_instance
    _processor_instance = None
