"""Durability tests: job store backends, resume, retry and expiry.

These run without a network and without Vercel. The serverless path is
simulated by setting VERCEL=1, which is exactly what makes the status poll the
worker instead of a background thread.
"""
import os
import tempfile
import time
import unittest

os.environ.setdefault("JOBS_STORE", "memory")

from engine.jobstore import MemoryJobStore, FileJobStore, StoreUnavailable
from engine.processor import BatchProcessor, ProcessingJob


def demo_payload(prefix="DUR", count=3):
    return {
        "portal_url": "demo://standard-university",
        "connector_id": "demo_university",
        "students": [
            {"enrollment": f"{prefix}{i:04d}", "dob": "01/01/2005", "name": f"Student {i}"}
            for i in range(count)
        ],
        "options": {"download_pdf": True, "include_totals": True},
    }


def pump_until_done(processor, job_id, token="", limit=60):
    job = processor.get_job(job_id)
    for _ in range(limit):
        job = processor.pump(job_id)
        if job is None or job.status in ("completed", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    return job


class TestMemoryStore(unittest.TestCase):
    def test_state_roundtrip_and_expiry(self):
        store = MemoryJobStore()
        store.save_state("job-aaaaaaaa", {"status": "running", "created_at": time.time()}, ttl_seconds=60)
        self.assertEqual(store.load_state("job-aaaaaaaa")["status"], "running")
        store.save_state("job-bbbbbbbb", {"status": "running"}, ttl_seconds=-1)
        self.assertIsNone(store.load_state("job-bbbbbbbb"))
        store.delete_state("job-aaaaaaaa")
        self.assertIsNone(store.load_state("job-aaaaaaaa"))

    def test_lease_is_exclusive(self):
        store = MemoryJobStore()
        first = store.acquire_lease("k", 30)
        self.assertIsNotNone(first)
        self.assertIsNone(store.acquire_lease("k", 30))
        self.assertTrue(store.renew_lease("k", first, 30))
        self.assertFalse(store.renew_lease("k", "wrong", 30))
        store.release_lease("k", first)
        self.assertIsNotNone(store.acquire_lease("k", 30))


class TestFileStore(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="resultsetu-store-")

    def test_state_survives_a_second_store_instance(self):
        """Two store objects on the same disk behave like two processes."""
        writer = FileJobStore(self.root)
        writer.save_state("job-12345678", {"status": "running", "next_index": 4}, ttl_seconds=60)
        reader = FileJobStore(self.root)
        state = reader.load_state("job-12345678")
        self.assertIsNotNone(state)
        self.assertEqual(state["next_index"], 4)

    def test_artifacts_and_uploads(self):
        store = FileJobStore(self.root)
        store.put_artifact("job-12345678", "complete_zip", b"PK\x03\x04payload", ttl_seconds=60)
        self.assertEqual(store.get_artifact("job-12345678", "complete_zip"), b"PK\x03\x04payload")
        store.delete_artifacts("job-12345678")
        self.assertIsNone(store.get_artifact("job-12345678", "complete_zip"))

        store.put_upload("upload01", "students.xlsx", b"xlsx-bytes", ttl_seconds=60)
        upload = store.get_upload("upload01")
        self.assertEqual(upload["filename"], "students.xlsx")
        self.assertEqual(upload["data"], b"xlsx-bytes")
        store.delete_upload("upload01")
        self.assertIsNone(store.get_upload("upload01"))

    def test_expired_state_is_dropped(self):
        store = FileJobStore(self.root)
        store.save_state("job-12345678", {"status": "running"}, ttl_seconds=-5)
        self.assertIsNone(store.load_state("job-12345678"))


class TestProcessorDurability(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="resultsetu-proc-")
        self.store = FileJobStore(self.root)
        self.processor = BatchProcessor(self.root, store=self.store)
        self._old_vercel = os.environ.get("VERCEL")
        os.environ["VERCEL"] = "1"  # poll-driven, like the deployed host

    def tearDown(self):
        if self._old_vercel is None:
            os.environ.pop("VERCEL", None)
        else:
            os.environ["VERCEL"] = self._old_vercel

    def test_poll_driven_job_completes_and_artifacts_are_in_the_store(self):
        payload = demo_payload("POLL")
        job = self.processor.create_job(**payload)
        self.processor.start_job(job.job_id)
        done = pump_until_done(self.processor, job.job_id)
        self.assertEqual(done.status, "completed")
        self.assertEqual(done.processed, 3)
        self.assertEqual(done.successful, 3)
        self.assertTrue(done.generated_files["complete_zip"])
        data = self.store.get_artifact(job.job_id, "complete_zip")
        self.assertIsNotNone(data)
        self.assertGreater(len(data), 500)

    def test_a_second_processor_instance_sees_the_job_and_its_files(self):
        """Simulates the next request landing on a different instance."""
        payload = demo_payload("INST")
        job = self.processor.create_job(**payload)
        self.processor.start_job(job.job_id)
        pump_until_done(self.processor, job.job_id)

        other = BatchProcessor(self.root, store=FileJobStore(self.root))
        reloaded = other.get_job(job.job_id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.status, "completed")
        self.assertEqual(reloaded.access_token, job.access_token)
        self.assertIsNotNone(self.store.get_artifact(job.job_id, "consolidated_excel"))
        pdf = self.store.get_artifact(job.job_id, "pdf-INST0000.pdf")
        self.assertIsNotNone(pdf)
        self.assertGreater(len(pdf), 500)

    def test_client_job_key_resumes_instead_of_reprocessing(self):
        payload = demo_payload("RSM")
        first = self.processor.create_job(client_key="203.0.113.9", client_job_key="abc123abc123", **payload)
        self.processor.start_job(first.job_id)
        pump_until_done(self.processor, first.job_id)

        again = self.processor.create_job(client_key="203.0.113.9", client_job_key="abc123abc123", **payload)
        self.assertEqual(again.job_id, first.job_id)
        self.assertEqual(again.access_token, first.access_token)

        # A different client cannot resume someone else's batch with the same key.
        stranger = self.processor.create_job(client_key="198.51.100.7", client_job_key="abc123abc123", **payload)
        self.assertNotEqual(stranger.job_id, first.job_id)

    def test_retry_queue_is_drained_by_the_poll(self):
        job = self.processor.create_job(
            portal_url="demo://standard-university",
            connector_id="demo_university",
            students=[{"enrollment": "RETRY9999", "dob": "01/01/2005", "name": "Fails"}],
            options={"download_pdf": False},
        )
        self.processor.start_job(job.job_id)
        done = pump_until_done(self.processor, job.job_id)
        self.assertEqual(done.failed, 1)
        self.assertEqual(done.retry_queue, [])

        self.assertTrue(self.processor.retry_all_failed(job.job_id))
        queued = self.processor.get_job(job.job_id)
        self.assertEqual(len(queued.retry_queue), 1)
        after = pump_until_done(self.processor, job.job_id)
        self.assertEqual(after.retry_queue, [])
        self.assertEqual(after.status, "completed")
        # The record failed again, so the failure count is unchanged (no double count).
        self.assertEqual(after.failed, 1)

    def test_expired_job_is_not_served(self):
        job = self.processor.create_job(**demo_payload("EXP"))
        state = self.store.load_state(job.job_id)
        state["created_at"] = time.time() - (31 * 60)
        self.store.save_state(job.job_id, state, ttl_seconds=3600)
        self.assertIsNone(self.processor.get_job(job.job_id))


class TestStoreOutage(unittest.TestCase):
    def test_api_answers_503_when_the_store_is_unreachable(self):
        from fastapi.testclient import TestClient
        import app as app_module

        class BrokenStore(MemoryJobStore):
            def load_state(self, job_id):
                raise StoreUnavailable("boom")

            def save_state(self, job_id, state, ttl_seconds):
                raise StoreUnavailable("boom")

        original = app_module.processor.store
        app_module.processor.store = BrokenStore()
        try:
            client = TestClient(app_module.app)
            resp = client.get("/api/process/status/aaaaaaaaaaaaaaaaaaaaaaaa", params={"token": "x"})
            self.assertEqual(resp.status_code, 503)
            self.assertIn("Retry-After", resp.headers)
        finally:
            app_module.processor.store = original


if __name__ == "__main__":
    unittest.main()
