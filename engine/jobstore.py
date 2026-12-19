"""
Durable job state and artifact storage.

A batch job is no longer only a Python object in one process. Its state is
written to a *job store* after every step, and every generated file is written
to the same store, so a status poll or a download that lands on a different
server instance can still read the batch.

Backends
--------
``memory``  Process-local dictionaries. Fastest, used by the test suite and by
            ``JOBS_STORE=memory``. Nothing survives a restart.
``file``    JSON state plus files under the runtime storage root. Correct on a
            single long-running instance (a container, VM, Render, Railway) and
            the default when no other backend is configured.
``redis``   Upstash Redis over its HTTPS REST API. This is the backend for
            multi-instance serverless (Vercel), where consecutive requests may
            be served by different instances. It is used **only** when both
            ``UPSTASH_REDIS_REST_URL`` and ``UPSTASH_REDIS_REST_TOKEN`` are
            set; no other code path changes. No Python client library is
            needed: the REST API is called with ``requests``.

Every key written by the redis backend carries a TTL, so an abandoned job
expires on its own even on a host where no background thread ever runs.
"""
import base64
import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("resultsetu.jobstore")

STATE_PREFIX = "resultsetu:job:"
ARTIFACT_PREFIX = "resultsetu:artifact:"
UPLOAD_PREFIX = "resultsetu:upload:"
LEASE_PREFIX = "resultsetu:lease:"
CLIENT_PREFIX = "resultsetu:client:"
CLIENTKEY_PREFIX = "resultsetu:clientkey:"
INDEX_KEY = "resultsetu:jobs:index"


class StoreUnavailable(RuntimeError):
    """The configured job store could not be reached."""


def _now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Base interface
# ---------------------------------------------------------------------------

class BaseJobStore:
    backend = "base"
    #: True when the store is shared between separate server instances.
    shared = False

    # -- job state ---------------------------------------------------------
    def save_state(self, job_id: str, state: Dict[str, Any], ttl_seconds: int) -> None:
        raise NotImplementedError

    def load_state(self, job_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def delete_state(self, job_id: str) -> None:
        raise NotImplementedError

    def list_job_ids(self) -> List[str]:
        return []

    # -- generated files ---------------------------------------------------
    def put_artifact(self, job_id: str, name: str, data: bytes, ttl_seconds: int) -> None:
        raise NotImplementedError

    def get_artifact(self, job_id: str, name: str) -> Optional[bytes]:
        raise NotImplementedError

    def delete_artifacts(self, job_id: str) -> None:
        raise NotImplementedError

    # -- transient uploads (server-side fallback path) ---------------------
    def put_upload(self, upload_id: str, filename: str, data: bytes, ttl_seconds: int) -> None:
        raise NotImplementedError

    def get_upload(self, upload_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def delete_upload(self, upload_id: str) -> None:
        raise NotImplementedError

    # -- coordination ------------------------------------------------------
    def acquire_lease(self, key: str, ttl_seconds: int) -> Optional[str]:
        """Return a lease token when the caller may act on ``key``, else None."""
        raise NotImplementedError

    def renew_lease(self, key: str, token: str, ttl_seconds: int) -> bool:
        """Extend a lease the caller already holds."""
        raise NotImplementedError

    def release_lease(self, key: str, token: str) -> None:
        """Drop a lease the caller holds."""
        raise NotImplementedError

    def add_client_job(self, client_key: str, job_id: str, ttl_seconds: int) -> None:
        raise NotImplementedError

    def remove_client_job(self, client_key: str, job_id: str) -> None:
        raise NotImplementedError

    def client_job_ids(self, client_key: str) -> List[str]:
        return []

    def remember_client_key(self, client_key_value: str, job_id: str, ttl_seconds: int) -> None:
        raise NotImplementedError

    def job_id_for_client_key(self, client_key_value: str) -> Optional[str]:
        raise NotImplementedError

    # -- housekeeping ------------------------------------------------------
    def delete_job(self, job_id: str) -> bool:
        self.delete_state(job_id)
        self.delete_artifacts(job_id)
        return True

    def purge_expired(self) -> int:
        """Best-effort sweep for backends that cannot rely on a TTL."""
        return 0

    def health(self) -> Dict[str, Any]:
        return {"backend": self.backend, "shared": self.shared}


# ---------------------------------------------------------------------------
# Memory backend
# ---------------------------------------------------------------------------

class MemoryJobStore(BaseJobStore):
    backend = "memory"
    shared = False

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: Dict[str, Tuple[Dict[str, Any], float]] = {}
        self._artifacts: Dict[Tuple[str, str], Tuple[bytes, float]] = {}
        self._uploads: Dict[str, Tuple[Dict[str, Any], float]] = {}
        self._leases: Dict[str, Tuple[str, float]] = {}
        self._clients: Dict[str, Dict[str, float]] = {}
        self._clientkeys: Dict[str, Tuple[str, float]] = {}

    @staticmethod
    def _live(entry: Optional[Tuple[Any, float]]) -> bool:
        return bool(entry) and entry[1] > _now()

    def save_state(self, job_id, state, ttl_seconds):
        with self._lock:
            self._state[job_id] = (json.loads(json.dumps(state)), _now() + ttl_seconds)

    def load_state(self, job_id):
        with self._lock:
            entry = self._state.get(job_id)
            if not self._live(entry):
                self._state.pop(job_id, None)
                return None
            return json.loads(json.dumps(entry[0]))

    def delete_state(self, job_id):
        with self._lock:
            self._state.pop(job_id, None)

    def list_job_ids(self):
        with self._lock:
            return [k for k, v in self._state.items() if v[1] > _now()]

    def put_artifact(self, job_id, name, data, ttl_seconds):
        with self._lock:
            self._artifacts[(job_id, name)] = (data, _now() + ttl_seconds)

    def get_artifact(self, job_id, name):
        with self._lock:
            entry = self._artifacts.get((job_id, name))
            if not self._live(entry):
                self._artifacts.pop((job_id, name), None)
                return None
            return entry[0]

    def delete_artifacts(self, job_id):
        with self._lock:
            for key in [k for k in self._artifacts if k[0] == job_id]:
                self._artifacts.pop(key, None)

    def put_upload(self, upload_id, filename, data, ttl_seconds):
        with self._lock:
            self._uploads[upload_id] = ({"filename": filename, "data": data}, _now() + ttl_seconds)

    def get_upload(self, upload_id):
        with self._lock:
            entry = self._uploads.get(upload_id)
            if not self._live(entry):
                self._uploads.pop(upload_id, None)
                return None
            return dict(entry[0])

    def delete_upload(self, upload_id):
        with self._lock:
            self._uploads.pop(upload_id, None)

    def acquire_lease(self, key, ttl_seconds):
        with self._lock:
            entry = self._leases.get(key)
            if self._live(entry):
                return None
            token = uuid.uuid4().hex
            self._leases[key] = (token, _now() + ttl_seconds)
            return token

    def renew_lease(self, key, token, ttl_seconds):
        with self._lock:
            entry = self._leases.get(key)
            if entry and entry[0] == token:
                self._leases[key] = (token, _now() + ttl_seconds)
                return True
        return False

    def release_lease(self, key, token):
        with self._lock:
            entry = self._leases.get(key)
            if entry and entry[0] == token:
                self._leases.pop(key, None)

    def add_client_job(self, client_key, job_id, ttl_seconds):
        with self._lock:
            bucket = self._clients.setdefault(client_key, {})
            bucket[job_id] = _now() + ttl_seconds

    def remove_client_job(self, client_key, job_id):
        with self._lock:
            self._clients.get(client_key, {}).pop(job_id, None)

    def client_job_ids(self, client_key):
        with self._lock:
            bucket = self._clients.get(client_key, {})
            live = [jid for jid, exp in bucket.items() if exp > _now()]
            self._clients[client_key] = {jid: bucket[jid] for jid in live}
            return live

    def remember_client_key(self, client_key_value, job_id, ttl_seconds):
        with self._lock:
            self._clientkeys[client_key_value] = (job_id, _now() + ttl_seconds)

    def job_id_for_client_key(self, client_key_value):
        with self._lock:
            entry = self._clientkeys.get(client_key_value)
            if not self._live(entry):
                self._clientkeys.pop(client_key_value, None)
                return None
            return entry[0]

    def purge_expired(self):
        now = _now()
        removed = 0
        with self._lock:
            for jid, (_state, exp) in list(self._state.items()):
                if exp <= now:
                    self._state.pop(jid, None)
                    removed += 1
            for key, (_data, exp) in list(self._artifacts.items()):
                if exp <= now:
                    self._artifacts.pop(key, None)
            for key, (_v, exp) in list(self._uploads.items()):
                if exp <= now:
                    self._uploads.pop(key, None)
        return removed


# ---------------------------------------------------------------------------
# File backend
# ---------------------------------------------------------------------------

class FileJobStore(BaseJobStore):
    """JSON state plus files under the runtime storage root.

    Correct on one long-running instance: every request reaches the same disk.
    Writes are atomic (temp file + rename) so a crash mid-write cannot leave a
    half-written state file behind.
    """

    backend = "file"
    shared = False

    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)
        self.jobs_dir = os.path.join(self.root, "jobs")
        self.artifacts_dir = os.path.join(self.root, "artifacts")
        self.uploads_dir = os.path.join(self.root, "uploads")
        self.leases_dir = os.path.join(self.root, "leases")
        for path in (self.jobs_dir, self.artifacts_dir, self.uploads_dir, self.leases_dir):
            os.makedirs(path, exist_ok=True)

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _safe(name: str) -> str:
        return "".join(ch for ch in str(name) if ch.isalnum() or ch in ("-", "_", "."))[:120] or "item"

    def _state_path(self, job_id: str) -> str:
        return os.path.join(self.jobs_dir, self._safe(job_id) + ".json")

    def _write_atomic(self, path: str, data: bytes) -> None:
        tmp = f"{path}.{uuid.uuid4().hex}.tmp"
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    # -- job state ---------------------------------------------------------
    def save_state(self, job_id, state, ttl_seconds):
        payload = dict(state)
        payload["_store_expires_at"] = _now() + ttl_seconds
        self._write_atomic(self._state_path(job_id), json.dumps(payload).encode("utf-8"))

    def load_state(self, job_id):
        path = self._state_path(job_id)
        try:
            with open(path, "rb") as handle:
                state = json.loads(handle.read().decode("utf-8"))
        except (OSError, ValueError):
            return None
        if float(state.get("_store_expires_at", 0)) <= _now():
            try:
                os.remove(path)
            except OSError:
                pass
            return None
        state.pop("_store_expires_at", None)
        return state

    def delete_state(self, job_id):
        try:
            os.remove(self._state_path(job_id))
        except OSError:
            pass

    def list_job_ids(self):
        ids = []
        for name in os.listdir(self.jobs_dir):
            if name.endswith(".json"):
                ids.append(name[:-5])
        return ids

    # -- artifacts ---------------------------------------------------------
    def _artifact_dir(self, job_id: str) -> str:
        return os.path.join(self.artifacts_dir, self._safe(job_id))

    def put_artifact(self, job_id, name, data, ttl_seconds):
        directory = self._artifact_dir(job_id)
        os.makedirs(directory, exist_ok=True)
        self._write_atomic(os.path.join(directory, self._safe(name)), data)

    def get_artifact(self, job_id, name):
        path = os.path.join(self._artifact_dir(job_id), self._safe(name))
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except OSError:
            return None

    def delete_artifacts(self, job_id):
        import shutil
        shutil.rmtree(self._artifact_dir(job_id), ignore_errors=True)

    # -- uploads -----------------------------------------------------------
    def put_upload(self, upload_id, filename, data, ttl_seconds):
        base = os.path.join(self.uploads_dir, self._safe(upload_id))
        self._write_atomic(base + ".bin", data)
        meta = {"filename": filename, "expires_at": _now() + ttl_seconds}
        self._write_atomic(base + ".json", json.dumps(meta).encode("utf-8"))

    def get_upload(self, upload_id):
        base = os.path.join(self.uploads_dir, self._safe(upload_id))
        try:
            with open(base + ".json", "rb") as handle:
                meta = json.loads(handle.read().decode("utf-8"))
            if float(meta.get("expires_at", 0)) <= _now():
                self.delete_upload(upload_id)
                return None
            with open(base + ".bin", "rb") as handle:
                data = handle.read()
        except (OSError, ValueError):
            return None
        return {"filename": meta.get("filename", "upload.xlsx"), "data": data}

    def delete_upload(self, upload_id):
        base = os.path.join(self.uploads_dir, self._safe(upload_id))
        for suffix in (".bin", ".json"):
            try:
                os.remove(base + suffix)
            except OSError:
                pass

    # -- coordination ------------------------------------------------------
    def _lease_path(self, key: str) -> str:
        return os.path.join(self.leases_dir, self._safe(key) + ".lease")

    def acquire_lease(self, key, ttl_seconds):
        path = self._lease_path(key)
        token = uuid.uuid4().hex
        payload = json.dumps({"token": token, "expires_at": _now() + ttl_seconds})
        for _attempt in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        current = json.loads(handle.read())
                except (OSError, ValueError):
                    current = {}
                if float(current.get("expires_at", 0)) > _now():
                    return None
                try:
                    os.remove(path)
                except OSError:
                    return None
                continue
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                return token
        return None

    def renew_lease(self, key, token, ttl_seconds):
        path = self._lease_path(key)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                current = json.loads(handle.read())
            if current.get("token") != token:
                return False
            self._write_atomic(path, json.dumps(
                {"token": token, "expires_at": _now() + ttl_seconds}).encode("utf-8"))
            return True
        except (OSError, ValueError):
            return False

    def release_lease(self, key, token):
        path = self._lease_path(key)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                current = json.loads(handle.read())
            if current.get("token") == token:
                os.remove(path)
        except (OSError, ValueError):
            pass

    # Client index is kept in one small JSON file per client, so the file
    # backend never needs a database to enforce the per-client job cap.
    def _client_path(self, client_key: str) -> str:
        digest = self._safe(client_key)[:60] or "anon"
        return os.path.join(self.leases_dir, f"client-{digest}.json")

    def add_client_job(self, client_key, job_id, ttl_seconds):
        path = self._client_path(client_key)
        data = self._read_json(path) or {}
        data[job_id] = _now() + ttl_seconds
        self._write_atomic(path, json.dumps(data).encode("utf-8"))

    def remove_client_job(self, client_key, job_id):
        path = self._client_path(client_key)
        data = self._read_json(path) or {}
        data.pop(job_id, None)
        self._write_atomic(path, json.dumps(data).encode("utf-8"))

    def client_job_ids(self, client_key):
        path = self._client_path(client_key)
        data = self._read_json(path) or {}
        return [jid for jid, exp in data.items() if float(exp) > _now()]

    def remember_client_key(self, client_key_value, job_id, ttl_seconds):
        path = self._client_path("key-" + client_key_value)
        self._write_atomic(path, json.dumps({"job_id": job_id, "expires_at": _now() + ttl_seconds}).encode("utf-8"))

    def job_id_for_client_key(self, client_key_value):
        path = self._client_path("key-" + client_key_value)
        data = self._read_json(path) or {}
        if float(data.get("expires_at", 0)) <= _now():
            return None
        return data.get("job_id")

    @staticmethod
    def _read_json(path: str) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.loads(handle.read())
        except (OSError, ValueError):
            return None

    def purge_expired(self):
        removed = 0
        for job_id in self.list_job_ids():
            if self.load_state(job_id) is None:
                removed += 1
        return removed


# ---------------------------------------------------------------------------
# Upstash Redis backend (HTTPS REST API)
# ---------------------------------------------------------------------------

class RedisJobStore(BaseJobStore):
    """Upstash Redis over the REST API.

    Enabled only when ``UPSTASH_REDIS_REST_URL`` and
    ``UPSTASH_REDIS_REST_TOKEN`` are both present. Values are JSON strings or
    base64 blobs; every key carries a TTL so nothing is left behind.
    """

    backend = "redis"
    shared = True

    def __init__(self, url: str, token: str, timeout: float = 8.0) -> None:
        import requests  # imported lazily so the memory/file backends never need it

        self._requests = requests
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {token}"})

    # -- transport ---------------------------------------------------------
    def _command(self, *args: Any) -> Any:
        try:
            response = self._session.post(self.url, json=[str(a) for a in args], timeout=self.timeout)
        except Exception as exc:  # network, DNS, TLS
            raise StoreUnavailable(f"Job store unreachable: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise StoreUnavailable(f"Job store answered HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise StoreUnavailable("Job store returned a non-JSON response") from exc
        if isinstance(body, dict) and body.get("error"):
            raise StoreUnavailable(str(body["error"])[:200])
        return body.get("result") if isinstance(body, dict) else body

    # -- job state ---------------------------------------------------------
    def save_state(self, job_id, state, ttl_seconds):
        payload = json.dumps(state)
        self._command("SET", STATE_PREFIX + job_id, payload, "EX", max(60, int(ttl_seconds)))
        self._command("ZADD", INDEX_KEY, str(int(_now())), job_id)

    def load_state(self, job_id):
        raw = self._command("GET", STATE_PREFIX + job_id)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def delete_state(self, job_id):
        self._command("DEL", STATE_PREFIX + job_id)
        self._command("ZREM", INDEX_KEY, job_id)

    def list_job_ids(self):
        raw = self._command("ZRANGE", INDEX_KEY, "0", "499") or []
        return [str(item) for item in raw]

    # -- artifacts ---------------------------------------------------------
    def put_artifact(self, job_id, name, data, ttl_seconds):
        key = f"{ARTIFACT_PREFIX}{job_id}:{name}"
        self._command("SET", key, base64.b64encode(data).decode("ascii"), "EX", max(60, int(ttl_seconds)))

    def get_artifact(self, job_id, name):
        raw = self._command("GET", f"{ARTIFACT_PREFIX}{job_id}:{name}")
        if not raw:
            return None
        try:
            return base64.b64decode(raw)
        except Exception:
            return None

    def delete_artifacts(self, job_id):
        keys = self._command("KEYS", f"{ARTIFACT_PREFIX}{job_id}:*") or []
        if keys:
            self._command("DEL", *keys)

    # -- uploads -----------------------------------------------------------
    def put_upload(self, upload_id, filename, data, ttl_seconds):
        ttl = max(60, int(ttl_seconds))
        self._command("SET", f"{UPLOAD_PREFIX}{upload_id}:meta", json.dumps({"filename": filename}), "EX", ttl)
        self._command("SET", f"{UPLOAD_PREFIX}{upload_id}:data", base64.b64encode(data).decode("ascii"), "EX", ttl)

    def get_upload(self, upload_id):
        meta_raw = self._command("GET", f"{UPLOAD_PREFIX}{upload_id}:meta")
        data_raw = self._command("GET", f"{UPLOAD_PREFIX}{upload_id}:data")
        if not meta_raw or not data_raw:
            return None
        try:
            meta = json.loads(meta_raw)
            data = base64.b64decode(data_raw)
        except Exception:
            return None
        return {"filename": meta.get("filename", "upload.xlsx"), "data": data}

    def delete_upload(self, upload_id):
        self._command("DEL", f"{UPLOAD_PREFIX}{upload_id}:meta", f"{UPLOAD_PREFIX}{upload_id}:data")

    # -- coordination ------------------------------------------------------
    def acquire_lease(self, key, ttl_seconds):
        token = uuid.uuid4().hex
        result = self._command("SET", LEASE_PREFIX + key, token, "EX", max(5, int(ttl_seconds)), "NX")
        return token if result else None

    def renew_lease(self, key, token, ttl_seconds):
        current = self._command("GET", LEASE_PREFIX + key)
        if current and str(current) == token:
            self._command("EXPIRE", LEASE_PREFIX + key, max(5, int(ttl_seconds)))
            return True
        return False

    def release_lease(self, key, token):
        current = self._command("GET", LEASE_PREFIX + key)
        if current and str(current) == token:
            self._command("DEL", LEASE_PREFIX + key)

    def add_client_job(self, client_key, job_id, ttl_seconds):
        key = CLIENT_PREFIX + client_key
        self._command("SADD", key, job_id)
        self._command("EXPIRE", key, max(60, int(ttl_seconds)))

    def remove_client_job(self, client_key, job_id):
        self._command("SREM", CLIENT_PREFIX + client_key, job_id)

    def client_job_ids(self, client_key):
        raw = self._command("SMEMBERS", CLIENT_PREFIX + client_key) or []
        return [str(item) for item in raw]

    def remember_client_key(self, client_key_value, job_id, ttl_seconds):
        self._command("SET", CLIENTKEY_PREFIX + client_key_value, job_id, "EX", max(60, int(ttl_seconds)))

    def job_id_for_client_key(self, client_key_value):
        raw = self._command("GET", CLIENTKEY_PREFIX + client_key_value)
        return str(raw) if raw else None

    def purge_expired(self):
        ids = self.list_job_ids()
        removed = 0
        for job_id in ids:
            if self.load_state(job_id) is None:
                self._command("ZREM", INDEX_KEY, job_id)
                removed += 1
        return removed

    def health(self):
        info = super().health()
        try:
            info["ping"] = self._command("PING") == "PONG"
        except StoreUnavailable as exc:
            info["ping"] = False
            info["error"] = str(exc)
        return info


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def build_job_store(storage_root: str) -> BaseJobStore:
    """Pick a backend from the environment.

    Default is the file store: it needs no external service and is correct on
    the single-instance deployment the README recommends. ``JOBS_STORE=memory``
    keeps everything in the process (tests, throwaway runs). The redis backend
    turns on only when both Upstash environment variables are present.
    """
    choice = (os.environ.get("JOBS_STORE") or "").strip().lower()
    redis_url = (os.environ.get("UPSTASH_REDIS_REST_URL") or "").strip()
    redis_token = (os.environ.get("UPSTASH_REDIS_REST_TOKEN") or "").strip()

    if choice in ("memory", "file"):
        return MemoryJobStore() if choice == "memory" else FileJobStore(storage_root)

    if choice == "redis" or (not choice and redis_url and redis_token):
        if not (redis_url and redis_token):
            logger.warning("JOBS_STORE=redis but the Upstash environment variables are missing; using the file store.")
            return FileJobStore(storage_root)
        logger.info("Job store: Upstash Redis (shared, multi-instance)")
        return RedisJobStore(redis_url, redis_token)

    if choice and choice not in ("memory", "file", "redis"):
        logger.warning("Unknown JOBS_STORE=%s; using the file store.", choice)
    return FileJobStore(storage_root)


_store_instance: Optional[BaseJobStore] = None


def get_job_store(storage_root: Optional[str] = None) -> BaseJobStore:
    global _store_instance
    if _store_instance is None:
        if storage_root is None:
            storage_root = os.environ.get("STORAGE_ROOT") or os.path.join(os.getcwd(), "temp_storage")
        _store_instance = build_job_store(storage_root)
    return _store_instance


def set_job_store(store: Optional[BaseJobStore]) -> None:
    """Replace the process-wide store (used by tests)."""
    global _store_instance
    _store_instance = store
