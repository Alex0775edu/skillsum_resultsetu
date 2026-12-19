"""
Bulk Result Processor Orchestrator.
Manages background job queues, privacy-conscious logging, automated TTL retention,
and export generation.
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
from .exporter import ResultExporter


def _browser_hint(message: str) -> str:
    """Explain the common serverless failure mode in plain words."""
    lowered = message.lower()
    if "driver" in lowered or "chrome" in lowered or "browser" in lowered:
        return ("This server has no browser installed, so live portal scraping cannot run here. "
                "Use the demo portal, or run the app locally / on a host with Chrome available.")
    return "The portal connector could not start. Check the portal URL and try again."


class ProcessingJob:
    """Represents a bulk processing session."""

    def __init__(
        self,
        job_id: str,
        portal_url: str,
        connector_id: str,
        students: List[Dict[str, Any]],
        options: Dict[str, Any],
        storage_dir: str,
        client_key: str = ""
    ):
        self.job_id = sanitize_job_id(job_id)
        # Capability token: whoever holds it may read this job. It never appears
        # in logs, URLs printed by the server, or another user's responses.
        self.access_token = secrets.token_urlsafe(32)
        self.client_key = client_key
        self.lock = threading.Lock()
        self.portal_url = portal_url
        self.connector_id = connector_id
        self.students = students
        self.options = options
        self.storage_dir = storage_dir

        self.pdf_dir = os.path.join(storage_dir, "marksheets")
        self.exports_dir = os.path.join(storage_dir, "exports")
        os.makedirs(self.pdf_dir, exist_ok=True)
        os.makedirs(self.exports_dir, exist_ok=True)

        self.status = "queued"  # queued, running, completed, cancelled, expired, failed
        self.next_index = 0  # next student index to process (resumable on serverless)
        self.last_progress_at = time.time()
        self.deadline = time.time() + MAX_JOB_RUNTIME_SECONDS
        self.inflight = None  # (index, started_at) of the record being processed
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

        # Store results keyed by enrollment
        self.results: Dict[str, StudentResult] = {}
        for s in students:
            enr = s.get("enrollment", "")
            self.results[enr] = StudentResult(
                enrollment=enr,
                student_name=s.get("name", ""),
                status="Pending"
            )

        self.generated_files = {
            "consolidated_excel": None,
            "subject_excel": None,
            "marksheets_zip": None,
            "complete_zip": None
        }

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
        expires = datetime.now() + timedelta(minutes=JOB_RETENTION_MINUTES)
        return expires.strftime("%Y-%m-%dT%H:%M:%S")

    def to_dict(self) -> Dict[str, Any]:
        results = []
        for r in self.results.values():
            item = r.to_dict()
            # Never expose server filesystem paths or connector raw payloads
            item.pop("pdf_path", None)
            item.pop("raw_data", None)
            item["has_pdf"] = bool(r.pdf_path)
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
            "files": {
                k: bool(v and os.path.exists(v)) for k, v in self.generated_files.items()
            }
        }


MAX_JOB_RUNTIME_SECONDS = 15 * 60
MAX_JOBS_IN_MEMORY = 250
# Jobs that may be queued or running at once. Work above MAX_WORKER_THREADS
# waits in the queue instead of failing, so a burst of users slows down rather
# than getting errors.
MAX_ACTIVE_JOBS = 100
MAX_WORKER_THREADS = 32
MAX_ACTIVE_JOBS_PER_CLIENT = 5


class BatchProcessor:
    """Manages bulk processing jobs, worker threads, and automatic temporary file cleanup."""

    def __init__(self, base_storage_dir: str = "temp_storage"):
        self.base_storage_dir = base_storage_dir
        os.makedirs(self.base_storage_dir, exist_ok=True)
        self.jobs: Dict[str, ProcessingJob] = {}
        self._lock = threading.Lock()
        self._running_workers = 0

        # Start background automatic TTL cleaner
        self._cleaner_thread = threading.Thread(target=self._retention_cleaner_loop, daemon=True)
        self._cleaner_thread.start()

    def _retention_cleaner_loop(self) -> None:
        """Periodically purge temporary job files older than JOB_RETENTION_MINUTES."""
        retention_seconds = JOB_RETENTION_MINUTES * 60
        while True:
            time.sleep(60)  # Check every minute
            now = time.time()
            expired_ids = []
            with self._lock:
                for jid, job in self.jobs.items():
                    if (now - job.created_at) > retention_seconds:
                        expired_ids.append(jid)

            for jid in expired_ids:
                self.cleanup_job(jid)

    def job_count(self) -> int:
        with self._lock:
            return len(self.jobs)

    def active_job_count(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs.values() if j.status in ("queued", "running"))

    def can_accept_job(self, client_key: str = "") -> bool:
        """Back-pressure: refuse new work when the process is saturated."""
        with self._lock:
            if len(self.jobs) >= MAX_JOBS_IN_MEMORY:
                return False
            active = [j for j in self.jobs.values() if j.status in ("queued", "running")]
            if len(active) >= MAX_ACTIVE_JOBS:
                return False
            if client_key:
                mine = [j for j in active if j.client_key == client_key]
                if len(mine) >= MAX_ACTIVE_JOBS_PER_CLIENT:
                    return False
        return True

    def create_job(
        self,
        portal_url: str,
        connector_id: str,
        students: List[Dict[str, Any]],
        options: Dict[str, Any],
        client_key: str = ""
    ) -> ProcessingJob:
        # 24 random bytes -> 32 url-safe characters. Guessing a live job id is
        # not feasible, and the access token is a second, independent secret.
        job_id = sanitize_job_id(secrets.token_urlsafe(24))
        job_dir = os.path.join(self.base_storage_dir, job_id)
        job = ProcessingJob(job_id, portal_url, connector_id, students, options, job_dir, client_key)

        with self._lock:
            self.jobs[job_id] = job

        return job

    def get_job(self, job_id: str) -> Optional[ProcessingJob]:
        try:
            clean_id = sanitize_job_id(job_id)
        except Exception:
            return None
        with self._lock:
            job = self.jobs.get(clean_id)
        if job is None:
            return None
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
                candidate = None
                for job in sorted(self.jobs.values(), key=lambda item: item.created_at):
                    if job.status == "queued":
                        candidate = job
                        break
                if candidate is None:
                    return
                candidate.status = "running"
                self._running_workers += 1
            threading.Thread(target=self._worker_entry, args=(candidate,), daemon=True).start()

    def _worker_entry(self, job: ProcessingJob) -> None:
        try:
            self._run_job_worker(job)
        except Exception as exc:
            job.add_log(f"Worker error: {str(exc)[:120]}")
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
        job.add_log("Processing cancelled by user request.")
        return True

    @staticmethod
    def _mask_id(identifier: str) -> str:
        """Privacy mask for student enrollment numbers in activity logs."""
        clean = str(identifier).strip()
        if len(clean) <= 4:
            return f"***{clean}"
        return f"...{clean[-4:]}"

    def retry_single(self, job_id: str, enrollment: str) -> bool:
        """Retry processing for a single failed student."""
        job = self.get_job(job_id)
        if not job or job.status == "running":
            return False

        student_data = next((s for s in job.students if s.get("enrollment") == enrollment), None)
        if not student_data:
            return False

        def _retry_worker():
            _retry_body()

        def _retry_body():
            job.status = "running"
            masked = self._mask_id(enrollment)
            job.add_log(f"Retrying single student record ({masked})")
            registry = get_registry()
            connector = registry.get_by_id(job.connector_id)
            if not connector:
                job.add_log(f"Connector '{job.connector_id}' not found.")
                job.status = "completed"
                return

            try:
                connector.initialize()
                retry_options = dict(job.options)
                retry_options["force_download"] = True

                res = connector.fetch_result(
                    job.portal_url, student_data, retry_options, job.pdf_dir
                )

                old_res = job.results.get(enrollment)
                if old_res and old_res.status == "Failed":
                    job.failed = max(0, job.failed - 1)

                job.results[enrollment] = res
                if res.status in ("Success", "Cached"):
                    job.successful += 1
                    job.add_log(f"Retry succeeded for record ({masked})")
                else:
                    job.failed += 1
                    job.add_log(f"Retry failed for record ({masked}): {res.error_message}")

                self._generate_exports(job)
            except Exception as e:
                job.add_log(f"Error during retry: {str(e)}")
            finally:
                connector.cleanup()
                job.status = "completed"

        threading.Thread(target=_retry_worker, daemon=True).start()
        return True

    def retry_all_failed(self, job_id: str) -> bool:
        """Retry all failed records in the job."""
        job = self.get_job(job_id)
        if not job or job.status == "running":
            return False

        failed_enrollments = [
            enr for enr, r in job.results.items() if r.status == "Failed"
        ]
        if not failed_enrollments:
            return False

        failed_students = [
            s for s in job.students if s.get("enrollment") in failed_enrollments
        ]

        def _retry_all_worker():
            _retry_all_body()

        def _retry_all_body():
            job.status = "running"
            job.add_log(f"Retrying all {len(failed_students)} failed records...")
            registry = get_registry()
            connector = registry.get_by_id(job.connector_id)
            if not connector:
                job.status = "completed"
                return

            try:
                connector.initialize()
                retry_options = dict(job.options)
                retry_options["force_download"] = True

                for idx, s in enumerate(failed_students, 1):
                    enr = s.get("enrollment", "")
                    masked = self._mask_id(enr)
                    job.current_display = f"Retry [{idx}/{len(failed_students)}] ({masked})"
                    job.add_log(f"Retrying record [{idx}/{len(failed_students)}] ({masked})...")

                    res = connector.fetch_result(
                        job.portal_url, s, retry_options, job.pdf_dir
                    )

                    old_res = job.results.get(enr)
                    if old_res and old_res.status == "Failed":
                        job.failed = max(0, job.failed - 1)

                    job.results[enr] = res
                    if res.status in ("Success", "Cached"):
                        job.successful += 1
                        job.add_log(f"Retry success for record ({masked})")
                    else:
                        job.failed += 1
                        job.add_log(f"Retry unsuccessful for record ({masked}): {res.error_message}")

                    time.sleep(0.3)

                self._generate_exports(job)
            except Exception as e:
                job.add_log(f"Exception during bulk retry: {str(e)}")
            finally:
                connector.cleanup()
                job.current_display = ""
                job.status = "completed"
                job.add_log("Bulk retry operation completed.")

        threading.Thread(target=_retry_all_worker, daemon=True).start()
        return True

    def _run_job_worker(self, job: ProcessingJob) -> None:
        """Main bulk processing loop with privacy-safe activity logging.

        Work is claimed record by record under a short lock instead of holding
        the lock for the whole job: on serverless hosts the worker thread can be
        frozen mid-run, and a poll must still be able to take the job forward.
        """
        job.status = "running"
        job.start_time = time.time()
        job.add_log(f"Bulk processing started. Total student records: {job.total}")

        registry = get_registry()
        connector = registry.get_by_id(job.connector_id)
        if not connector:
            job.status = "failed"
            job.add_log(f"ERROR: Connector '{job.connector_id}' not found in registry.")
            return

        try:
            connector.initialize()
        except Exception as e:
            job.status = "failed"
            job.add_log(f"Could not start the portal connector: {str(e)[:140]}")
            job.add_log(_browser_hint(str(e)))
            job.end_time = time.time()
            job.current_display = ""
            try:
                connector.cleanup()
            except Exception:
                pass
            return

        try:
            job.add_log(f"Connected to portal handler: {connector.name}")
            self._advance(job, connector)
        except Exception as e:
            job.add_log(f"Fatal job error: {str(e)}")
        finally:
            self._finish(job, connector)

    def _process_one(self, job: ProcessingJob, index: int, student: Dict[str, Any], connector: BaseConnector) -> None:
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
                output_dir=job.pdf_dir
            )

            # Result verification & boundary check
            from engine.analytics import ResultVerifier
            res.verification_flags = ResultVerifier.verify(res)
            if res.verification_flags:
                res.is_verified = False

            # Ensure PDF exists if requested
            if job.options.get("download_pdf", True) and not res.pdf_path and res.status in ("Success", "Cached"):
                base_name = "".join(ch for ch in enrollment if ch.isalnum() or ch in ("_", "-"))
                gen_pdf = os.path.join(job.pdf_dir, f"{base_name}.pdf")
                ResultExporter.generate_individual_student_pdf(res, gen_pdf)
                if os.path.exists(gen_pdf):
                    res.pdf_path = gen_pdf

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

    def _advance(self, job: ProcessingJob, connector: BaseConnector,
                 max_records: Optional[int] = None, time_budget: Optional[float] = None) -> None:
        """Process students from job.next_index onwards, optionally in bounded slices."""
        started = time.time()
        handled = 0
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
            # Polite delay between requests to respect university servers
            time.sleep(0.2)

    def _finish(self, job: ProcessingJob, connector: BaseConnector) -> None:
        """Close a job out: cleanup, exports and final status."""
        try:
            connector.cleanup()
        except Exception:
            pass
        job.end_time = time.time()
        job.current_display = ""

        # Generate export files automatically before completing status
        try:
            self._generate_exports(job)
            job.add_log("Export packages generated successfully.")
        except Exception as exp_err:
            job.add_log(f"Export generation notice: {str(exp_err)}")

        if not job.is_cancelled and job.status != "failed":
            job.status = "completed"
        job.add_log(
            f"Job finished in {job.get_elapsed_seconds()}s. "
            f"Success: {job.successful}, Failed: {job.failed}, Skipped: {job.skipped}"
        )

    def pump(self, job_id: str, max_records: int = 2, time_budget: float = 6.0) -> Optional[ProcessingJob]:
        """Advance a running job inside the current request.

        Serverless hosts freeze background threads as soon as the response is
        sent, so the status endpoint drives the work forward a couple of records
        at a time. When a real worker thread is making progress this is a no-op.
        """
        job = self.get_job(job_id)
        if not job or job.status not in ("queued", "running"):
            return job
        if job.status == "queued":
            # No worker is attached to this job on this instance; the poll
            # becomes the worker (serverless hosts freeze background threads).
            job.status = "running"
            job.last_progress_at = 0
        if (time.time() - job.last_progress_at) < 3.0:
            return job
        return self._pump_locked(job, max_records=max_records, time_budget=time_budget)

    def _pump_locked(self, job: ProcessingJob, max_records: int = 2,
                     time_budget: float = 6.0) -> Optional[ProcessingJob]:
        if job.status != "running" or (time.time() - job.last_progress_at) < 3.0:
            return job
        connector = get_registry().get_by_id(job.connector_id)
        if not connector:
            job.status = "failed"
            job.add_log(f"ERROR: Connector '{job.connector_id}' not found in registry.")
            return job
        try:
            connector.initialize()
        except Exception as e:
            job.status = "failed"
            job.add_log(f"Could not start the portal connector: {str(e)[:140]}")
            job.add_log(_browser_hint(str(e)))
            return job

        try:
            self._advance(job, connector, max_records=max_records, time_budget=time_budget)
        except Exception as e:
            job.add_log(f"Processing step error: {str(e)[:120]}")
        if job.status == "running" and job.next_index >= len(job.students) and not job.inflight:
            self._finish(job, connector)
        else:
            try:
                connector.cleanup()
            except Exception:
                pass
        return job

    def _generate_exports(self, job: ProcessingJob) -> None:
        """Create Excel sheets, PDF marksheets ZIP, and Complete Package ZIP."""
        results_list = list(job.results.values())
        if not results_list:
            return

        # 1. Consolidated Excel
        cons_path = os.path.join(job.exports_dir, "consolidated_results.xlsx")
        ResultExporter.generate_consolidated_excel(results_list, job.options, cons_path)
        job.generated_files["consolidated_excel"] = cons_path

        # 2. Subject-wise Excel
        subj_path = os.path.join(job.exports_dir, "subject_wise_results.xlsx")
        ResultExporter.generate_subject_wise_excel(results_list, job.options, subj_path)
        job.generated_files["subject_excel"] = subj_path

        # Gather PDF marksheets
        pdf_files = [r.pdf_path for r in results_list if r.pdf_path and os.path.exists(r.pdf_path)]

        # 3. Marksheets ZIP
        if pdf_files:
            zip_marksheets = os.path.join(job.exports_dir, "marksheets_archive.zip")
            ResultExporter.create_marksheets_zip(pdf_files, zip_marksheets)
            job.generated_files["marksheets_zip"] = zip_marksheets

        # 4. Complete Package ZIP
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
        zip_complete = os.path.join(job.exports_dir, "complete_result_package.zip")
        ResultExporter.create_complete_package_zip(
            consolidated_excel=cons_path,
            subject_excel=subj_path,
            pdf_files=pdf_files,
            summary_data=summary_info,
            zip_filepath=zip_complete
        )
        job.generated_files["complete_zip"] = zip_complete

    def cleanup_job(self, job_id: str) -> bool:
        """Delete temporary files for a completed or expired job."""
        try:
            clean_id = sanitize_job_id(job_id)
        except Exception:
            return False
        with self._lock:
            job = self.jobs.pop(clean_id, None)
        storage_dir = job.storage_dir if job else os.path.join(self.base_storage_dir, clean_id)
        if os.path.exists(storage_dir):
            shutil.rmtree(storage_dir, ignore_errors=True)
            return True
        return False


_processor_instance: Optional[BatchProcessor] = None


def get_batch_processor(storage_dir: Optional[str] = None) -> BatchProcessor:
    global _processor_instance
    if _processor_instance is None:
        _processor_instance = BatchProcessor(storage_dir) if storage_dir else BatchProcessor()
    return _processor_instance
