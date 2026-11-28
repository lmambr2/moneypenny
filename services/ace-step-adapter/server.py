#!/usr/bin/env python3
"""
Minimal ACE-Step HTTP adapter matching docs/ace-step-host.md.

When ACE_STEP_MOCK=1 (default in CI), generates a short silent MP3-ish stub
so the bot's generate path can be exercised without a GPU.

When mock is off, ACE_STEP_WORKER_URL must point at an upstream that accepts
POST /v1/generate (same contract) or a Gradio-style worker. Without a worker,
generate returns 503 — never claims success with a silent stub.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

PORT = int(os.environ.get("PORT", "7865"))
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/music/generated/ace-step"))
MOCK = os.environ.get("ACE_STEP_MOCK", "1").strip() not in ("0", "false", "no")
WORKER_URL = os.environ.get("ACE_STEP_WORKER_URL", "").strip().rstrip("/")
MAX_AUDIO_BYTES = int(os.environ.get("ACE_STEP_MAX_AUDIO_BYTES", str(100 * 1024 * 1024)))
MAX_BODY_BYTES = 1024 * 1024
MAX_JOBS = 200

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_ACTIVE_JOBS = 0


def _json(handler: BaseHTTPRequestHandler, code: int, obj: dict) -> None:
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _evict_jobs_locked() -> None:
    while len(_JOBS) > MAX_JOBS:
        oldest = next(iter(_JOBS))
        _JOBS.pop(oldest, None)


def _sniff_audio(data: bytes) -> tuple[str, str]:
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    if data[:4] == b"fLaC":
        return ".flac", "audio/flac"
    if data[:4] == b"OggS":
        return ".ogg", "audio/ogg"
    return ".mp3", "audio/mpeg"


def _content_type_for_path(path: Path) -> str:
    return {
        ".wav": "audio/wav",
        ".flac": "audio/flac",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
    }.get(path.suffix.lower(), "application/octet-stream")


def _validate_audio_url(url: str) -> str:
    u = urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"refusing non-http(s) audioUrl: {u.scheme!r}")
    if u.username or u.password:
        raise ValueError("refusing audioUrl with embedded credentials")
    if not WORKER_URL:
        raise ValueError("refusing audioUrl without configured ACE_STEP_WORKER_URL")
    w = urlparse(WORKER_URL)
    if (u.scheme, u.hostname.lower(), u.port) != (
        w.scheme,
        (w.hostname or "").lower(),
        w.port,
    ):
        raise ValueError("refusing audioUrl outside configured ACE_STEP_WORKER_URL origin")
    return url.strip()


def _write_stub_file(job_id: str) -> str:
    """CI/mock only — tiny MPEG-ish payload the bot can sniff as mp3."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%Y%m%dT%H%M%S')}-{job_id[:8]}.mp3"
    path = OUTPUT_DIR / name
    path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 256)
    return f"generated/ace-step/{name}"


def _run_mock_job(job_id: str, prompt: str, duration_sec: int, extra: dict) -> None:
    global _ACTIVE_JOBS
    with _LOCK:
        _ACTIVE_JOBS += 1
        _JOBS[job_id]["status"] = "running"
    try:
        rel = _write_stub_file(job_id)
        with _LOCK:
            _JOBS[job_id].update({"status": "done", "path": rel, "error": None})
    except Exception as e:
        with _LOCK:
            _JOBS[job_id].update({"status": "error", "error": str(e)})
    finally:
        with _LOCK:
            _ACTIVE_JOBS = max(0, _ACTIVE_JOBS - 1)


def _proxy_worker_job(job_id: str, prompt: str, duration_sec: int, extra: dict) -> None:
    """Forward generate to ACE_STEP_WORKER_URL and poll until done/error."""
    global _ACTIVE_JOBS
    with _LOCK:
        _ACTIVE_JOBS += 1
        _JOBS[job_id]["status"] = "running"
    try:
        req_payload: dict = {"prompt": prompt, "durationSec": duration_sec, "id": job_id}
        for key in ("seed", "lyrics", "tags"):
            if key in extra and extra[key] is not None:
                req_payload[key] = extra[key]
        body = json.dumps(req_payload).encode()
        req = Request(
            f"{WORKER_URL}/v1/generate",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read(MAX_BODY_BYTES).decode() or "{}")
        upstream_id = payload.get("id") or job_id
        # Poll upstream job
        deadline = time.time() + float(os.environ.get("ACE_STEP_WORKER_TIMEOUT", "600"))
        while time.time() < deadline:
            jreq = Request(f"{WORKER_URL}/v1/jobs/{upstream_id}", method="GET")
            with urlopen(jreq, timeout=30) as resp:
                job = json.loads(resp.read(MAX_BODY_BYTES).decode() or "{}")
            status = job.get("status") or "error"
            if status == "done":
                path = job.get("path")
                # Optional: download audio bytes if no shared path
                if not path and job.get("audioUrl"):
                    path = _fetch_audio_to_output(job_id, str(job["audioUrl"]))
                with _LOCK:
                    _JOBS[job_id].update(
                        {"status": "done", "path": path, "error": None}
                    )
                return
            if status == "error":
                with _LOCK:
                    _JOBS[job_id].update(
                        {
                            "status": "error",
                            "error": job.get("error") or "upstream error",
                        }
                    )
                return
            time.sleep(1.0)
        with _LOCK:
            _JOBS[job_id].update({"status": "error", "error": "upstream timeout"})
    except Exception as e:
        with _LOCK:
            _JOBS[job_id].update({"status": "error", "error": str(e)})
    finally:
        with _LOCK:
            _ACTIVE_JOBS = max(0, _ACTIVE_JOBS - 1)


def _fetch_audio_to_output(job_id: str, url: str) -> str:
    safe_url = _validate_audio_url(url)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with urlopen(safe_url, timeout=120) as resp:
        data = resp.read(MAX_AUDIO_BYTES + 1)
    if len(data) > MAX_AUDIO_BYTES:
        raise ValueError(f"audio payload exceeds limit ({MAX_AUDIO_BYTES} bytes)")
    ext, _ = _sniff_audio(data)
    name = f"{time.strftime('%Y%m%dT%H%M%S')}-{job_id[:8]}{ext}"
    path = OUTPUT_DIR / name
    path.write_bytes(data)
    return f"generated/ace-step/{name}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[ace-step-adapter] {fmt % args}", flush=True)

    def do_GET(self) -> None:
        u = urlparse(self.path)
        if u.path == "/health":
            with _LOCK:
                busy = _ACTIVE_JOBS > 0
            _json(
                self,
                200,
                {
                    "ok": True,
                    "engine": "ace-step",
                    "busy": busy,
                    "mock": MOCK,
                    "workerConfigured": bool(WORKER_URL),
                },
            )
            return
        if u.path.startswith("/v1/jobs/"):
            rest = u.path[len("/v1/jobs/") :]
            if rest.endswith("/audio"):
                jid = rest[: -len("/audio")]
                with _LOCK:
                    job = dict(_JOBS[jid]) if jid in _JOBS else None
                if not job or job.get("status") != "done":
                    _json(self, 404, {"error": "not ready"})
                    return
                p = job.get("path") or ""
                fname = Path(p).name
                fpath = OUTPUT_DIR / fname
                if not fpath.is_file():
                    _json(self, 404, {"error": "file missing"})
                    return
                data = fpath.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", _content_type_for_path(fpath))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            jid = rest
            with _LOCK:
                job = dict(_JOBS[jid]) if jid in _JOBS else None
            if not job:
                _json(self, 404, {"error": "unknown job"})
                return
            _json(self, 200, job)
            return
        _json(self, 404, {"error": "not found"})

    def do_POST(self) -> None:
        u = urlparse(self.path)
        if u.path != "/v1/generate":
            _json(self, 404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            _json(self, 400, {"error": "invalid Content-Length"})
            return
        if n < 0:
            _json(self, 400, {"error": "invalid Content-Length"})
            return
        if n > MAX_BODY_BYTES:
            _json(self, 413, {"error": "payload too large"})
            return
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode() or "{}")
            if not isinstance(body, dict):
                body = {}
        except Exception:
            _json(self, 400, {"error": "invalid json"})
            return
        prompt = str(body.get("prompt") or "track")
        try:
            duration = int(body.get("durationSec") or 120)
        except (TypeError, ValueError):
            _json(self, 400, {"error": "durationSec must be an integer"})
            return
        duration = max(5, min(duration, 600))
        extra = {k: body.get(k) for k in ("seed", "lyrics", "tags") if k in body}
        jid = uuid.uuid4().hex

        if not MOCK and not WORKER_URL:
            _json(
                self,
                503,
                {
                    "error": "ACE_STEP_MOCK=0 requires ACE_STEP_WORKER_URL (upstream generate). "
                    "Refusing silent stub success.",
                    "mock": False,
                    "workerConfigured": False,
                },
            )
            return

        with _LOCK:
            _JOBS[jid] = {"id": jid, "status": "queued", "path": None, "error": None}
            _evict_jobs_locked()
        if MOCK:
            threading.Thread(
                target=_run_mock_job, args=(jid, prompt, duration, extra), daemon=True
            ).start()
        else:
            threading.Thread(
                target=_proxy_worker_job, args=(jid, prompt, duration, extra), daemon=True
            ).start()
        _json(self, 200, {"id": jid, "status": "queued"})


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    print(
        f"[ace-step-adapter] :{PORT} mock={MOCK} worker={bool(WORKER_URL)} out={OUTPUT_DIR}",
        flush=True,
    )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
