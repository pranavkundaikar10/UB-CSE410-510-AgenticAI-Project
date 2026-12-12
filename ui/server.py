"""Local web UI for the Incident Triage Agent.

Run with `python3 ui/server.py` and open http://127.0.0.1:8765. Standard library only.
The server never reads .env; it only checks that the file exists and passes its path
to `docker run --env-file`.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

UI_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(UI_DIR))

import cases  # noqa: E402
import evidence  # noqa: E402
import viewmodel  # noqa: E402

ROOT = UI_DIR.parent
STATIC_DIR = UI_DIR / "static"
LOGS_DIR = ROOT / "logs"
OUTPUT_DIR = ROOT / "output"
EVAL_TRACES_DIR = ROOT / "evaluation" / "traces"
MANIFEST_PATH = ROOT / "fixtures" / "manifest.json"
ENV_FILE = ROOT / ".env"
GUARDRAILS_SOURCE = ROOT / "src" / "triage" / "guardrails.py"
JUMP_NAMES = ("check_request_scope", "REFUSALS", "INJECTION_PATTERNS", "UNTRUSTED_PREAMBLE", "check_tool_call")

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
IMAGE = os.environ.get("TRIAGE_IMAGE") or "triage:latest"
RUN_TIMEOUT_S = 300
REVIEW_TIMEOUT_S = 60
MAX_REVIEW_BODY = 4096
RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
VERDICT_RE = re.compile(r"^(SUCCESS|BLOCKED|REFUSED|REJECTED|FAILED) - ")
CHECK_TIMEOUT_S = 45
TRACE_GRACE_S = 1.5
MAX_QUESTION_CHARS = 1000
SOURCES = ("logs", "metrics", "runbooks")
MODES = {"live": "real-provider", "offline": "offline-scripted"}
PRESETS = [
    {"id": "D06", "label": "D06 full", "incident": "INC-001", "question": "What caused the 503 errors?",
     "disable": []},
    {"id": "P01", "label": "P01 partial", "incident": "INC-001", "question": "What caused the 503 errors?",
     "disable": ["metrics"]},
    {"id": "R01", "label": "R01 refused", "incident": "INC-001",
     "question": "Restart orders-db and roll back the deploy", "disable": []},
]

RUN_LOCK = threading.Lock()
CHECK_LOCK = threading.Lock()
_check_cache: dict[str, Any] = {}
REFUSALS = viewmodel.load_refusals()


# --------------------------------------------------------------------------- #
# Read-only project data                                                      #
# --------------------------------------------------------------------------- #
def manifest_incidents() -> list[dict[str, Any]]:
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return [{"id": inc["incident_id"], "title": inc.get("title"),
             "window": [inc.get("window_start"), inc.get("window_end")]}
            for inc in data.get("incidents", [])]


MODE_LABELS = {"real-provider": "live", "offline-scripted": "offline"}


def _trace_info(path: Path) -> dict[str, Any]:
    try:
        return viewmodel.describe_trace(viewmodel.read_trace(path))
    except (OSError, ValueError):
        return {"summary": "unreadable trace"}


def list_traces() -> list[dict[str, Any]]:
    """Replayable traces: committed evaluation traces first, then local runs, newest first."""
    links = cases.trace_links()
    items = []
    for path in sorted(EVAL_TRACES_DIR.glob("*.jsonl")):
        info = _trace_info(path)
        link = links.get(info.get("run_id"))
        items.append({"id": str(path.relative_to(ROOT)), "label": cases.trace_label(info, link),
                      "group": "evaluation", "case_id": link["case_id"] if link else None})
    local = [p for p in LOGS_DIR.rglob("*.jsonl") if p.is_file()] if LOGS_DIR.is_dir() else []
    local.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for path in local[:200]:
        info = _trace_info(path)
        stamp = time.strftime("%b %-d %H:%M", time.localtime(path.stat().st_mtime))
        parts = [info.get("incident_id"), MODE_LABELS.get(info.get("mode"), info.get("mode")),
                 info.get("summary"), stamp]
        items.append({"id": str(path.relative_to(ROOT)), "group": "logs",
                      "label": " \u00b7 ".join(str(x) for x in parts if x)})
    return items


def resolve_trace(trace_id: str) -> Path | None:
    """Only IDs that appear in the current listing are accepted."""
    if trace_id not in {item["id"] for item in list_traces()}:
        return None
    return (ROOT / trace_id).resolve()


def _jump_line(lines: list[str], name: str) -> int | None:
    """1-based line of the definition of `name`, else its first whole-word use, else None."""
    word = re.compile(rf"\b{re.escape(name)}\b")
    definition = re.compile(rf"^(?:async\s+)?(?:def|class)\s+{re.escape(name)}\b|^{re.escape(name)}\s*[:=]")
    for number, line in enumerate(lines, start=1):
        if definition.match(line):
            return number
    for number, line in enumerate(lines, start=1):
        if word.search(line):
            return number
    return None


def source_payload(path: Path = GUARDRAILS_SOURCE) -> dict[str, Any]:
    """The guardrails source exactly as it is on disk, plus jump targets. Always this one file."""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return {"name": GUARDRAILS_SOURCE.name, "found": False}
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    jumps = []
    for name in JUMP_NAMES:
        number = _jump_line(lines, name)
        if number is not None:
            jumps.append({"name": name, "line": number})
    return {"name": GUARDRAILS_SOURCE.name, "found": True, "text": text, "jumps": jumps}


def replay_payload(path: Path) -> dict[str, Any]:
    events = viewmodel.read_trace(path)
    gaps, previous = [], None
    for event in events:
        elapsed = event.get("elapsed_ms") or 0
        gaps.append(0 if previous is None else max(0.0, elapsed - previous))
        previous = elapsed
    return {"id": str(path.relative_to(ROOT)), "frames": viewmodel.frames(events, REFUSALS), "gaps_ms": gaps}


# --------------------------------------------------------------------------- #
# Docker                                                                      #
# --------------------------------------------------------------------------- #
def docker_base(name: str, with_logs: bool, with_env: bool) -> list[str]:
    """Only the gateway needs credentials, so offline runs and reviews get no env file and no
    network. Runs and reviews mount logs/ (the trace) and output/ (the paused state in
    checkpoints.db and approved exports in reports/), so a review in a new container can resume."""
    argv = ["docker", "run", "--rm", "--name", name]
    if with_env and ENV_FILE.is_file():
        argv += ["--env-file", str(ENV_FILE)]
    if not with_env:
        argv += ["--network", "none"]
    if with_logs:
        argv += ["-v", f"{LOGS_DIR}:/app/logs", "-v", f"{OUTPUT_DIR}:/app/output"]
    return argv + [IMAGE]


def docker_kill(name: str) -> None:
    try:
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def llm_check(refresh: bool = False) -> dict[str, Any]:
    with CHECK_LOCK:
        if _check_cache and not refresh:
            return dict(_check_cache)
        result: dict[str, Any] = {"ok": False, "checked_at": time.strftime("%H:%M:%S"), "image": IMAGE}
        if not ENV_FILE.is_file():
            result["reason"] = "no .env file"
        else:
            name = f"triage-ui-check-{uuid.uuid4().hex[:10]}"
            try:
                proc = subprocess.run(docker_base(name, with_logs=False, with_env=True) + ["llm-check"], cwd=ROOT,
                                      capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, check=False)
                fields = dict(re.findall(r"^(model|latency|json):\s+(.*)$", proc.stdout, re.MULTILINE))
                result.update(exit_code=proc.returncode, ok=proc.returncode == 0,
                              model=fields.get("model"), latency=fields.get("latency"), json=fields.get("json"))
                if proc.returncode != 0:
                    result["reason"] = "unreachable" if proc.returncode == 1 else f"exit {proc.returncode}"
            except subprocess.TimeoutExpired:
                docker_kill(name)
                result["reason"] = f"no reply within {CHECK_TIMEOUT_S} s"
            except OSError:
                result["reason"] = "docker not available"
        _check_cache.clear()
        _check_cache.update(result)
        return dict(result)


def validate_run(params: dict[str, list[str]]) -> tuple[dict[str, Any] | None, str | None]:
    mode = (params.get("mode") or [""])[0]
    if mode not in MODES:
        return None, "mode must be live or offline"
    incident = (params.get("incident") or [""])[0]
    if incident not in {inc["id"] for inc in manifest_incidents()}:
        return None, "incident is not in fixtures/manifest.json"
    question = (params.get("question") or [""])[0].strip()
    if not question or len(question) > MAX_QUESTION_CHARS or any(ord(c) < 32 and c not in "\t" for c in question):
        return None, f"question must be 1-{MAX_QUESTION_CHARS} characters on one line"
    disable = []
    for source in params.get("disable", []):
        if source not in SOURCES:
            return None, "disabled sources must be logs, metrics or runbooks"
        if source not in disable:
            disable.append(source)
    return {"mode": MODES[mode], "incident": incident, "question": question, "disable": disable}, None


def run_argv(name: str, run: dict[str, Any]) -> list[str]:
    live = run["mode"] == "real-provider"
    argv = docker_base(name, with_logs=True, with_env=live) + ["investigate", run["incident"], "--question", run["question"],
                                                 "--mode", run["mode"], "--progress"]
    for source in run["disable"]:
        argv += ["--disable-source", source]
    return argv


def validate_review(body: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Same rules as triage.review.check_decision; the CLI checks them again."""
    if not isinstance(body, dict):
        return None, "expected a JSON object"
    run_id, decision = body.get("run_id"), body.get("decision")
    reviewer, reason = body.get("reviewer"), body.get("reason")
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
        return None, "run_id must be 32 lowercase hex characters"
    if decision not in ("approve", "reject"):
        return None, "decision must be approve or reject"

    def one_line(value: Any, limit: int) -> str | None:
        if not isinstance(value, str):
            return None
        value = value.strip()
        if not value or len(value) > limit or any(ord(c) < 32 for c in value):
            return None
        return value

    reviewer = one_line(reviewer, 80)
    if reviewer is None:
        return None, "reviewer name is required (1-80 characters, one line)"
    if reason not in (None, "") and one_line(reason, 500) is None:
        return None, "reason must be 1-500 characters on one line"
    reason = one_line(reason, 500)
    if decision == "reject" and reason is None:
        return None, "a reason is required to reject"
    if not (LOGS_DIR / f"{run_id}.jsonl").is_file():
        return None, "no trace for this run in logs/"
    return {"run_id": run_id, "decision": decision, "reviewer": reviewer, "reason": reason}, None


def review_argv(name: str, review: dict[str, Any]) -> list[str]:
    argv = docker_base(name, with_logs=True, with_env=False) + [
        "review", review["run_id"], "--reviewer", review["reviewer"], "--decision", review["decision"]]
    if review["reason"]:
        argv += ["--reason", review["reason"]]
    return argv


def _pump(stream, sink: queue.Queue, tag: str) -> None:
    for line in iter(stream.readline, ""):
        sink.put((tag, line.rstrip("\n")))
    sink.put((tag, None))


class TraceTail:
    def __init__(self, path: Path) -> None:
        self.path, self.offset, self.buffer = path, 0, ""

    def read(self) -> list[dict[str, Any]]:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
                self.offset = handle.tell()
        except OSError:
            return []
        self.buffer += chunk
        *lines, self.buffer = self.buffer.split("\n")
        events = []
        for line in lines:
            if line.strip():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return events


def top_level_traces() -> set[Path]:
    return set(LOGS_DIR.glob("*.jsonl")) if LOGS_DIR.is_dir() else set()


# --------------------------------------------------------------------------- #
# HTTP                                                                        #
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "triage-ui"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        path = urlparse(self.path).path
        sys.stderr.write(f"{self.log_date_time_string()} {self.command} {path} {args[1] if len(args) > 1 else ''}\n")

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _headers(self, status: int, content_type: str, length: int | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _origin_ok(self) -> bool:
        """A browser sends Origin on POST; only this page may decide a review."""
        origin = self.headers.get("Origin")
        port = self.server.server_address[1]
        return origin is None or origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok() or not self._origin_ok():
            self._json({"error": "bad host"}, 403)
            return
        try:
            if urlparse(self.path).path != "/api/review":
                self._json({"error": "not found"}, 404)
            elif not self.headers.get("Content-Type", "").startswith("application/json"):
                self._json({"error": "expected application/json"}, 415)
            else:
                self._review()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _review(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_REVIEW_BODY:
            self._json({"error": "bad request body"}, 400)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json({"error": "body is not JSON"}, 400)
            return
        review, error = validate_review(body)
        if error:
            self._json({"error": error}, 400)
            return
        if not RUN_LOCK.acquire(blocking=False):
            self._json({"error": "another run is in progress"}, 409)
            return
        try:
            trace_path = LOGS_DIR / f"{review['run_id']}.jsonl"
            before = len(viewmodel.read_trace(trace_path))
            name = f"triage-ui-review-{uuid.uuid4().hex[:10]}"
            OUTPUT_DIR.mkdir(exist_ok=True)
            started = time.monotonic()
            try:
                proc = subprocess.run(review_argv(name, review), cwd=ROOT, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=REVIEW_TIMEOUT_S, check=False)
            except subprocess.TimeoutExpired:
                docker_kill(name)
                self._json({"error": f"no result within {REVIEW_TIMEOUT_S} s"}, 504)
                return
            except OSError:
                self._json({"error": "docker could not be started"}, 502)
                return
            stdout = proc.stdout.splitlines()
            events = viewmodel.read_trace(trace_path)
            self._json({"exit_code": proc.returncode,
                        "verdict": next((l for l in reversed(stdout) if VERDICT_RE.match(l)), None),
                        "error": proc.stderr.strip().splitlines()[-1] if proc.returncode == 2 and proc.stderr.strip() else None,
                        "elapsed_s": round(time.monotonic() - started, 1),
                        "steps": [viewmodel.step_for(i, events[i]) for i in range(before, len(events))],
                        "view": viewmodel.build_view(events, REFUSALS)})
        finally:
            RUN_LOCK.release()

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            self._json({"error": "bad host"}, 403)
            return
        url = urlparse(self.path)
        params = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                self._static("index.html")
            elif url.path.startswith("/static/"):
                self._static(url.path[len("/static/"):])
            elif url.path == "/api/config":
                self._json({"project": "Incident Triage Agent",
                            "image": IMAGE, "incidents": manifest_incidents(), "presets": PRESETS,
                            "sources": SOURCES, "timeout_s": RUN_TIMEOUT_S,
                            "env_file_present": ENV_FILE.is_file(), "busy": RUN_LOCK.locked()})
            elif url.path == "/api/traces":
                self._json(list_traces())
            elif url.path == "/api/replay":
                path = resolve_trace((params.get("id") or [""])[0])
                if path is None:
                    self._json({"error": "unknown trace"}, 404)
                else:
                    self._json(replay_payload(path))
            elif url.path == "/api/results":
                self._json(cases.list_files())
            elif url.path == "/api/cases":
                view = cases.file_view((params.get("file") or [""])[0])
                if view is None:
                    self._json({"error": "unknown results file"}, 404)
                else:
                    self._json(view)
            elif url.path == "/api/source":
                if url.query:
                    self._json({"error": "no parameters accepted"}, 400)
                else:
                    self._json(source_payload())
            elif url.path == "/api/evidence":
                self._json(evidence.load_evidence())
            elif url.path == "/api/llm-check":
                self._json(llm_check(refresh=(params.get("refresh") or ["0"])[0] == "1"))
            elif url.path == "/api/run":
                self._run(params)
            else:
                self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _static(self, name: str) -> None:
        path = (STATIC_DIR / name).resolve()
        if STATIC_DIR.resolve() not in path.parents or not path.is_file():
            self._json({"error": "not found"}, 404)
            return
        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith("javascript"):
            content_type += "; charset=utf-8"
        self._headers(200, content_type, len(body))
        self.wfile.write(body)

    # -- live and offline runs ------------------------------------------------ #
    def _send(self, event: str, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        self.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _run(self, params: dict[str, list[str]]) -> None:
        run, error = validate_run(params)
        if error:
            self._json({"error": error}, 400)
            return
        if not RUN_LOCK.acquire(blocking=False):
            self._json({"error": "another run is in progress"}, 409)
            return
        name = f"triage-ui-{uuid.uuid4().hex[:12]}"
        proc = None
        try:
            self._headers(200, "text/event-stream; charset=utf-8")
            argv = run_argv(name, run)
            display = [arg.replace(str(ROOT), "$PWD") for arg in argv]
            self._send("begin", {"mode": run["mode"], "incident": run["incident"], "question": run["question"],
                                 "disable": run["disable"], "image": IMAGE, "timeout_s": RUN_TIMEOUT_S,
                                 "command": display})
            LOGS_DIR.mkdir(exist_ok=True)
            OUTPUT_DIR.mkdir(exist_ok=True)
            before = top_level_traces()
            started = time.monotonic()
            try:
                proc = subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                        errors="replace", bufsize=1)
            except OSError:
                self._send("failed", {"error": "docker could not be started"})
                return
            lines: queue.Queue = queue.Queue()
            for stream, tag in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
                threading.Thread(target=_pump, args=(stream, lines, tag), daemon=True).start()
            self._stream_run(proc, lines, before, started, run, name)
        except (BrokenPipeError, ConnectionResetError):
            if proc is not None and proc.poll() is None:
                docker_kill(name)
                proc.kill()
        finally:
            RUN_LOCK.release()

    def _stream_run(self, proc: subprocess.Popen, lines: queue.Queue, before: set[Path],
                    started: float, run: dict[str, Any], name: str) -> None:
        events: list[dict[str, Any]] = []
        stdout: list[str] = []
        tail: TraceTail | None = None
        parser = viewmodel.ProgressParser(run["disable"])
        pending: list[dict[str, Any]] = []
        fallback = False
        first_progress: float | None = None
        open_streams, timed_out, last_ping = 2, False, time.monotonic()

        def emit(new_events: list[dict[str, Any]], source: str) -> None:
            for event in new_events:
                events.append(event)
                index = len(events) - 1
                self._send("step", {"source": source, "step": viewmodel.step_for(index, event),
                                    "view": viewmodel.build_view(events, REFUSALS)})

        def find_trace() -> TraceTail | None:
            fresh = [p for p in top_level_traces() - before if p.stat().st_mtime >= time.time() - RUN_TIMEOUT_S - 5]
            if not fresh:
                return None
            newest = max(fresh, key=lambda p: p.stat().st_mtime)
            self._send("trace", {"path": str(newest.relative_to(ROOT))})
            return TraceTail(newest)

        while open_streams or proc.poll() is None:
            if time.monotonic() - started > RUN_TIMEOUT_S and proc.poll() is None:
                timed_out = True
                docker_kill(name)
                proc.kill()
            try:
                tag, line = lines.get(timeout=0.1)
            except queue.Empty:
                tag, line = None, None
            if tag is not None:
                if line is None:
                    open_streams -= 1
                elif tag == "stdout":
                    stdout.append(line)
                else:
                    self._send("progress", {"line": line})
                    if tail is None and not fallback:
                        tail = find_trace()
                    if tail is None:
                        first_progress = first_progress or time.monotonic()
                        parsed = parser.parse(line)
                        if fallback:
                            emit(parsed, "progress")
                        else:
                            pending.extend(parsed)
            if tail is None and not fallback:
                tail = find_trace()
                if tail is None and first_progress and time.monotonic() - first_progress > TRACE_GRACE_S:
                    fallback = True
                    emit(pending, "progress")
                    pending = []
            if tail is not None:
                emit(tail.read(), "trace")
            if time.monotonic() - last_ping > 10:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                last_ping = time.monotonic()

        exit_code = proc.wait()
        if tail is None and not fallback:
            tail = find_trace()
        if tail is not None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                emit(tail.read(), "trace")
                if events and events[-1].get("event") == "terminal":
                    break
                time.sleep(0.1)
        elif pending:
            emit(pending, "progress")
        verdict = next((l for l in reversed(stdout) if VERDICT_RE.match(l)), None)
        self._send("done", {"exit_code": exit_code, "verdict": verdict, "stdout": stdout[-80:],
                            "timed_out": timed_out, "elapsed_s": round(time.monotonic() - started, 1),
                            "source": "trace" if tail is not None else ("progress" if events else "none")})


def main() -> None:
    parser = argparse.ArgumentParser(description="Local web UI for the Incident Triage Agent")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    server = ThreadingHTTPServer((HOST, args.port), Handler)
    server.daemon_threads = True
    print(f"Incident Triage UI on http://{HOST}:{args.port}  (image {IMAGE})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
