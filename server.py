import hmac
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from runner import IMAGES, RUNTIME_SECONDS, Result, Status, ensure_runtime_image, prepare, run, verify_container_runtime

MAX_REQUEST = 4 * 1024 * 1024
MAX_CASES = 100
JOB_SECONDS = 60
SLOTS = int(os.environ.get("JUDGE_SLOTS", "1"))
if not 1 <= SLOTS <= 32:
    raise ValueError("JUDGE_SLOTS must be between 1 and 32.")
execution_slot = threading.BoundedSemaphore(SLOTS)
batch_lock = threading.Lock()
batches = {}
logger = logging.getLogger(__name__)


@dataclass
class Batch:
    language: str
    program: str | bytes
    inputs: list[str]
    deadline: float
    index: int = 0
    running: bool = False

    def next_result(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return Result(Status.TIME_LIMIT)
        return run(
            self.language, self.program, self.inputs[self.index],
            timeout=min(remaining, RUNTIME_SECONDS),
        )


def release_batch(batch_id):
    # Caller holds batch_lock.
    del batches[batch_id]
    execution_slot.release()


def reserve_execution():
    with batch_lock:
        now = time.monotonic()
        for batch_id, batch in list(batches.items()):
            if not batch.running and now > batch.deadline + 15:
                release_batch(batch_id)
        return execution_slot.acquire(blocking=False)


def execute(language, source, inputs):
    deadline = time.monotonic() + JOB_SECONDS
    program = prepare(language, source)
    if isinstance(program, Result):
        return [program]

    results = []
    for stdin in inputs:
        remaining = deadline - time.monotonic()
        outcome = (
            run(language, program, stdin, timeout=min(remaining, RUNTIME_SECONDS))
            if remaining > 0 else Result(Status.TIME_LIMIT)
        )
        results.append(outcome)
        if outcome.status != Status.COMPLETED:
            break
    return results


def validate(data):
    if not isinstance(data, dict):
        raise ValueError("Expected an object.")
    language, source, inputs = (data.get(key) for key in ("language", "source", "inputs"))
    if not isinstance(language, str) or language not in IMAGES:
        raise ValueError("Unsupported language.")
    if not isinstance(source, str) or not 0 < len(source) <= 16000 or "\0" in source:
        raise ValueError("Source must contain 1 to 16000 characters without null bytes.")
    if not isinstance(inputs, list) or not 0 < len(inputs) <= MAX_CASES:
        raise ValueError(f"Expected 1 to {MAX_CASES} inputs.")
    for value in [source, *inputs]:
        if not isinstance(value, str):
            raise ValueError("Source and inputs must be text.")
        value.encode("utf-8")
    return language, source, inputs


class JudgeHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def authorized(self):
        header = self.headers.get("Authorization", "").encode("utf-8")
        if hmac.compare_digest(header, self.server.authorization):
            return True
        self.respond(401, {"error": "Authentication required."})
        return False

    def log_request(self, code="-", size="-"):
        if self.path != "/health":
            super().log_request(code, size)

    def respond(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.authorized():
            return
        if self.path == "/health":
            self.respond(200, {"status": "ok"})
        else:
            self.respond(404, {"error": "Unknown endpoint."})

    def do_POST(self):
        if not self.authorized():
            return
        route = self.path.split("/")
        if len(route) == 5 and route[:3] == ["", "v1", "batches"] and route[4] == "next":
            self.next_case(route[3])
            return
        if self.path not in ("/v1/execute", "/v1/batches"):
            self.respond(404, {"error": "Unknown endpoint."})
            return
        if self.headers.get_content_type() != "application/json":
            self.respond(415, {"error": "Expected application/json."})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_REQUEST:
                self.respond(413, {"error": "Invalid request size."})
                return
            args = validate(json.loads(self.rfile.read(size)))
        except (ValueError, TimeoutError):
            self.respond(400, {"error": "Invalid execution request."})
            return

        if not reserve_execution():
            self.respond(503, {"error": "The judge is busy."})
            return
        if self.path == "/v1/batches":
            self.create_batch(*args)
            return
        try:
            results = execute(*args)
        except Exception:
            logger.exception("Execution failed")
            results = [Result(Status.JUDGE_ERROR)]
        finally:
            execution_slot.release()
        self.respond(200, {"results": [asdict(result) for result in results]})

    def create_batch(self, language, source, inputs):
        deadline = time.monotonic() + JOB_SECONDS
        try:
            program = prepare(language, source)
        except Exception:
            logger.exception("Batch preparation failed")
            program = Result(Status.JUDGE_ERROR)
        if isinstance(program, Result):
            execution_slot.release()
            self.respond(200, {"result": asdict(program)})
            return
        batch_id = uuid.uuid4().hex
        with batch_lock:
            batches[batch_id] = Batch(language, program, inputs, deadline)
        try:
            self.respond(201, {"id": batch_id})
        except OSError:
            with batch_lock:
                if batch_id in batches and not batches[batch_id].running:
                    release_batch(batch_id)

    def next_case(self, batch_id):
        with batch_lock:
            batch = batches.get(batch_id)
            status = 404 if batch is None else 409 if batch.running else 200
            if status == 200:
                batch.running = True
        if status != 200:
            self.respond(status, {"error": "Batch is unavailable for execution."})
            return

        try:
            result = batch.next_result()
        except Exception:
            logger.exception("Case execution failed")
            result = Result(Status.JUDGE_ERROR)
        with batch_lock:
            batch.index += 1
            if result.status != Status.COMPLETED or batch.index == len(batch.inputs):
                release_batch(batch_id)
            else:
                batch.running = False
        self.respond(200, {"result": asdict(result)})

    def do_DELETE(self):
        if not self.authorized():
            return
        route = self.path.split("/")
        if len(route) != 4 or route[:3] != ["", "v1", "batches"]:
            self.respond(404, {"error": "Unknown endpoint."})
            return
        with batch_lock:
            batch = batches.get(route[3])
            running = batch is not None and batch.running
            if batch is not None and not running:
                release_batch(route[3])
        if running:
            self.respond(409, {"error": "A case is running."})
        else:
            self.respond(200, {"status": "closed"})


class JudgeServer(ThreadingHTTPServer):
    def __init__(self, address, token):
        if len(token) < 32 or any(not 33 <= ord(character) <= 126 for character in token):
            raise ValueError("JUDGE_TOKEN must contain at least 32 printable ASCII characters without spaces.")
        self.authorization = f"Bearer {token}".encode("ascii")
        self.connections = threading.BoundedSemaphore(SLOTS * 4 + 8)
        super().__init__(address, JudgeHandler)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


def main():
    logging.basicConfig(level=logging.INFO)
    with JudgeServer(("0.0.0.0", 8080), os.environ.get("JUDGE_TOKEN", "")) as server:
        verify_container_runtime()
        for image in IMAGES.values():
            ensure_runtime_image(image)
        server.serve_forever()


if __name__ == "__main__":
    main()
