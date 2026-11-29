"""Compile and run programs in disposable Linux containers."""

import json
import os
import selectors
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass

from enum import StrEnum


class Status(StrEnum):
    COMPLETED = "completed"
    COMPILATION_ERROR = "compilation_error"
    RUNTIME_ERROR = "runtime_error"
    TIME_LIMIT = "time_limit"
    OUTPUT_LIMIT = "output_limit"
    JUDGE_ERROR = "judge_error"


MAX_OUTPUT_BYTES = 32 * 1024
MAX_BINARY_BYTES = 4 * 1024 * 1024
RUNTIME_SECONDS = 5
CONTAINER_RUNTIME = os.environ.get("JUDGE_CONTAINER_RUNTIME", "runc")
IMAGES = {
    "python": "python:3.13-slim",
    "cpp": "gcc:14-trixie",
    "javascript": "node:22-bookworm-slim",
}
PYTHON_ENTRYPOINT = """
import sys
import traceback

source = sys.argv.pop(1)
try:
    program = compile(source, "solution.py", "exec")
except SyntaxError:
    traceback.print_exc()
    sys.exit(42)
exec(program, {"__name__": "__main__"})
"""
JAVASCRIPT_ENTRYPOINT = """
printf '%s' "$1" > /tmp/solution.cjs || exit 125
node --check /tmp/solution.cjs || exit 42
exec node --max-old-space-size=96 /tmp/solution.cjs
"""
CPP_COMPILE = """
g++ -std=c++20 -O2 -pipe -x c++ - -o /tmp/solution || exit 42
exec cat /tmp/solution
"""
CPP_RUN = """
head -c "$1" > /tmp/solution || exit 125
chmod 700 /tmp/solution || exit 125
exec /tmp/solution
"""


@dataclass
class Result:
    status: str
    stdout: str = ""
    stderr: str = ""


class OutputLimit(Exception):
    pass


def ensure_runtime_image(image):
    found = subprocess.run(
        ["docker", "image", "inspect", image], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=10, check=False,
    )
    if found.returncode != 0:
        subprocess.run(["docker", "pull", image], check=True, timeout=300)


def verify_container_runtime():
    info = subprocess.check_output(
        ["docker", "info", "--format", "{{json .Runtimes}}"],
        timeout=10,
    )
    if CONTAINER_RUNTIME not in json.loads(info):
        raise RuntimeError(f"Configured Docker runtime is unavailable: {CONTAINER_RUNTIME}")


def collect_output(process, deadline, stdout_limit):
    output = {"stdout": bytearray(), "stderr": bytearray()}
    limits = {"stdout": stdout_limit, "stderr": MAX_OUTPUT_BYTES}
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, RUNTIME_SECONDS)
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output[key.data].extend(chunk)
                too_much_total = stdout_limit == MAX_OUTPUT_BYTES and (
                    len(output["stdout"]) + len(output["stderr"]) > MAX_OUTPUT_BYTES
                )
                if len(output[key.data]) > limits[key.data] or too_much_total:
                    raise OutputLimit()

    code = process.wait(timeout=max(0, deadline - time.monotonic()))
    return code, bytes(output["stdout"]), bytes(output["stderr"])


def sandbox(language, command, stdin, *, timeout, memory, executable_tmp=False, stdout_limit=MAX_OUTPUT_BYTES):
    name = f"sytycc-job-{uuid.uuid4().hex}"
    tmp_mode = "exec" if executable_tmp else "noexec"
    args = [
        "docker", "run", "--rm", "--name", name, "--pull=never", "-i",
        f"--runtime={CONTAINER_RUNTIME}", "--init",
        "--network=none", "--read-only", "--cap-drop=ALL", "--pids-limit=24",
        "--security-opt=no-new-privileges", "--user=65534:65534",
        f"--memory={memory}", f"--memory-swap={memory}", "--cpus=0.5",
        "--ulimit=core=0:0", "--ulimit=nofile=64:64", "--log-driver=none",
        f"--tmpfs=/tmp:rw,{tmp_mode},nosuid,nodev,size=16m,mode=1777",
        IMAGES[language], "timeout", "--kill-after=1s", f"{timeout:.3f}s",
        *command,
    ]
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as input_file:
        input_file.write(stdin)
        input_file.seek(0)
        try:
            with subprocess.Popen(
                args, stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            ) as process:
                try:
                    code, stdout, stderr = collect_output(process, deadline, stdout_limit)
                except (OutputLimit, subprocess.TimeoutExpired) as exc:
                    process.kill()
                    subprocess.run(
                        ["docker", "rm", "-f", name],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=5, check=False,
                    )
                    return Result(Status.OUTPUT_LIMIT if isinstance(exc, OutputLimit) else Status.TIME_LIMIT)
        except (OSError, subprocess.TimeoutExpired):
            return Result(Status.JUDGE_ERROR)
    if code in (125, 126, 127):
        return Result(Status.JUDGE_ERROR)
    if code == 124:
        return Result(Status.TIME_LIMIT)
    return code, stdout, stderr


def decode(output):
    return output.decode("utf-8", errors="replace").replace("\0", "\ufffd")


def prepare(language, source):
    if language != "cpp":
        return source

    result = sandbox(
        language, ["sh", "-c", CPP_COMPILE], source.encode("utf-8"),
        timeout=18, memory="512m", stdout_limit=MAX_BINARY_BYTES,
    )
    if isinstance(result, Result):
        return result
    code, binary, stderr = result
    if code or not binary:
        return Result(Status.COMPILATION_ERROR, stderr=decode(stderr))
    return binary


def run(language, program, stdin, *, timeout=RUNTIME_SECONDS):
    input_bytes = stdin.encode("utf-8")
    memory = "128m"
    if language == "python":
        command = ["python", "-I", "-B", "-u", "-c", PYTHON_ENTRYPOINT, program]
    elif language == "javascript":
        command = ["sh", "-c", JAVASCRIPT_ENTRYPOINT, "node-runner", program]
        memory = "256m"
    else:
        command = ["sh", "-c", CPP_RUN, "cpp-runner", str(len(program))]
        input_bytes = program + input_bytes

    result = sandbox(
        language, command, input_bytes, timeout=timeout, memory=memory,
        executable_tmp=language == "cpp",
    )
    if isinstance(result, Result):
        return result
    code, stdout, stderr = result
    if not code:
        status = Status.COMPLETED
    elif code == 42 and language != "cpp":
        status = Status.COMPILATION_ERROR
    else:
        status = Status.RUNTIME_ERROR
    return Result(status, decode(stdout), decode(stderr))
