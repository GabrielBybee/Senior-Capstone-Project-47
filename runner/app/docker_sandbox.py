"""Basic C execution for steps 4-5; analysis/grading is added separately.

Run this orchestrator on the trusted WSL host for now. Student code runs only
inside named, short-lived gVisor containers, without host mounts or secrets.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import BinaryIO

from app.sandbox import RunResult, Sandbox, TestCase, TestResult

LABEL = "securecode.sandbox=steps4-5"
# These paths are in a private container tmpfs, never the host's shared /tmp.
CONTAINER_TMP = "/tmp"  # noqa: S108
SOURCE_PATH = f"{CONTAINER_TMP}/main.c"
PROGRAM_PATH = f"{CONTAINER_TMP}/program"
OUTPUT_LIMIT = 65_536
SOURCE_LIMIT = 65_536
STDIN_LIMIT = 65_536
TEST_LIMIT = 10
REQUEST_SECONDS = 120.0
COMPILE_SECONDS = 20.0
TEST_SECONDS = 3.0
CONTROL_SECONDS = 15.0


class SandboxError(RuntimeError):
    """Docker/infrastructure failure, separate from a student's code failure."""


@dataclass(frozen=True)
class _Output:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    output_limited: bool = False


def _capture(command: list[str], data: bytes = b"", *, seconds: float) -> _Output:
    """Drain both pipes while retaining at most OUTPUT_LIMIT bytes in total."""
    if seconds <= 0:
        return _Output(-1, "", "Request deadline reached.", timed_out=True)
    buffers = [bytearray(), bytearray()]
    overflow = threading.Event()
    lock = threading.Lock()
    total = 0

    def read_pipe(pipe: BinaryIO, destination: bytearray) -> None:
        nonlocal total
        try:
            while chunk := pipe.read(4096):
                with lock:
                    remaining = max(0, OUTPUT_LIMIT - total)
                    destination.extend(chunk[:remaining])
                    total += min(remaining, len(chunk))
                    if len(chunk) > remaining:
                        overflow.set()
        finally:
            pipe.close()

    # A temporary stdin file prevents a program that never reads stdin from
    # blocking the controlling thread. It is never mounted into the container.
    with tempfile.TemporaryFile() as incoming:
        incoming.write(data)
        incoming.seek(0)
        # Only trusted command lists reach here; never use a host shell.
        with subprocess.Popen(  # noqa: S603
            command,
            stdin=incoming,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            if process.stdout is None or process.stderr is None:
                raise SandboxError("Could not open Docker output pipes.")
            readers = [
                threading.Thread(target=read_pipe, args=(process.stdout, buffers[0])),
                threading.Thread(target=read_pipe, args=(process.stderr, buffers[1])),
            ]
            for reader in readers:
                reader.start()
            deadline = time.monotonic() + seconds
            timed_out = False
            try:
                while process.poll() is None:
                    if overflow.is_set():
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        process.wait(timeout=min(0.05, remaining))
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                for reader in readers:
                    reader.join()
            return _Output(
                returncode=process.returncode,
                stdout=buffers[0].decode("utf-8", errors="replace"),
                stderr=buffers[1].decode("utf-8", errors="replace"),
                timed_out=timed_out,
                output_limited=overflow.is_set(),
            )


def _diagnostics(output: _Output) -> str:
    text = output.stdout + output.stderr
    if output.timed_out:
        text += "\nExecution stopped: time limit exceeded."
    if output.output_limited:
        text += "\nExecution stopped: output limit exceeded (64 KiB)."
    return text


class DockerSandbox(Sandbox):
    """Fresh container per test, including compilation, to isolate test cases.

    Recompiling is deliberately simple for this first version. It also prevents
    one test from changing the executable or leaving processes for the next.
    Empty tests means compile only. 'passed' compares exit codes, not stdout.
    """

    def __init__(self, image: str = "securecode-sandbox:dev", runtime: str = "runsc") -> None:
        docker = shutil.which("docker")
        if docker is None:
            raise SandboxError("Docker CLI not found. Run this from your Ubuntu/WSL terminal.")
        self._docker = docker
        self._image = image
        self._runtime = runtime

    @staticmethod
    def _validate(source: str, tests: list[TestCase]) -> bytes:
        encoded = source.encode("utf-8")
        if not encoded or len(encoded) > SOURCE_LIMIT:
            raise ValueError("Source must contain between 1 and 65536 UTF-8 bytes.")
        if len(tests) > TEST_LIMIT:
            raise ValueError("At most 10 test cases are allowed per request.")
        for test in tests:
            if len(test.name) > 256:
                raise ValueError("Test names must be at most 256 characters.")
            if len(test.stdin.encode("utf-8")) > STDIN_LIMIT:
                raise ValueError("Test stdin must be at most 65536 UTF-8 bytes.")
            if len(test.args) > 32 or any(
                "\x00" in arg or len(arg.encode("utf-8")) > 1024 for arg in test.args
            ):
                raise ValueError("Use at most 32 arguments, each at most 1024 bytes, without NUL.")
            if not 0 <= test.expected_exit_code <= 255:
                raise ValueError("Expected exit codes must be between 0 and 255.")
        return encoded

    def _command(self, arguments: list[str], *, seconds: float, data: bytes = b"") -> _Output:
        try:
            return _capture([self._docker, *arguments], data, seconds=seconds)
        except OSError as exc:
            raise SandboxError(f"Could not invoke Docker: {exc}") from exc

    def _remove(self, name: str) -> None:
        result = self._command(["rm", "--force", name], seconds=CONTROL_SECONDS)
        if result.returncode == 0 and not result.timed_out and not result.output_limited:
            return
        if "no such container" in result.stderr.lower() and not result.timed_out:
            return  # --rm may already have removed it.
        raise SandboxError(f"Container cleanup failed for {name}: {_diagnostics(result)}")

    def _one_case(
        self, source: bytes, test: TestCase | None, deadline: float
    ) -> tuple[_Output, _Output | None]:
        name = f"securecode-run-{uuid.uuid4().hex}"

        def budget(maximum: float) -> float:
            return min(maximum, deadline - time.monotonic())

        try:
            started = self._command(
                [
                    "run",
                    "--detach",
                    "--rm",
                    "--pull=never",
                    "--name",
                    name,
                    "--label",
                    LABEL,
                    "--runtime",
                    self._runtime,
                    "--network",
                    "none",
                    "--read-only",
                    "--tmpfs",
                    f"{CONTAINER_TMP}:rw,exec,nosuid,nodev,size=64m",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--pids-limit",
                    "64",
                    "--memory",
                    "512m",
                    "--memory-swap",
                    "512m",
                    "--cpus",
                    "1",
                    "--ulimit",
                    "nofile=128:128",
                    "--ulimit",
                    "core=0:0",
                    "--user",
                    "10001:10001",
                    "--log-driver",
                    "none",
                    "--workdir",
                    CONTAINER_TMP,
                    "--entrypoint",
                    "/bin/sleep",
                    self._image,
                    "90",
                ],
                seconds=budget(CONTROL_SECONDS),
            )
            if started.timed_out:
                return started, None
            if started.returncode != 0 or started.output_limited:
                raise SandboxError(f"Could not start gVisor sandbox: {_diagnostics(started)}")

            copied = self._command(
                ["exec", "--interactive", name, "/bin/sh", "-c", f"umask 077; cat > {SOURCE_PATH}"],
                data=source,
                seconds=budget(CONTROL_SECONDS),
            )
            if copied.timed_out:
                return copied, None
            if copied.returncode != 0 or copied.output_limited:
                raise SandboxError(f"Could not send source to sandbox: {_diagnostics(copied)}")

            compiled = self._command(
                [
                    "exec",
                    name,
                    "gcc",
                    "-std=c11",
                    "-O0",
                    "-g",
                    "-Wall",
                    "-Wextra",
                    "-fmax-errors=10",
                    SOURCE_PATH,
                    "-o",
                    PROGRAM_PATH,
                ],
                seconds=budget(COMPILE_SECONDS),
            )
            if compiled.returncode != 0 or compiled.timed_out or compiled.output_limited:
                return compiled, None
            if test is None:
                return compiled, None
            executed = self._command(
                ["exec", "--interactive", name, PROGRAM_PATH, *test.args],
                data=test.stdin.encode("utf-8"),
                seconds=budget(TEST_SECONDS),
            )
            return compiled, executed
        finally:
            # Killing a Docker CLI process alone does not stop container code.
            # Force-removal kills all processes in this container before returning.
            self._remove(name)

    def run_code(self, source: str, tests: list[TestCase]) -> RunResult:
        encoded = self._validate(source, tests)
        deadline = time.monotonic() + REQUEST_SECONDS
        result = RunResult(compiled=False)
        cases: list[TestCase | None] = list(tests) if tests else [None]
        for case in cases:
            compiled, executed = self._one_case(encoded, case, deadline)
            result.compiler_output = _diagnostics(compiled)
            if compiled.returncode != 0 or compiled.timed_out or compiled.output_limited:
                result.compiled = False
                result.timed_out = result.timed_out or compiled.timed_out
                break
            result.compiled = True
            if case is None or executed is None:
                continue
            result.timed_out = result.timed_out or executed.timed_out
            diagnostics = executed.stderr
            if executed.timed_out:
                diagnostics += "\nExecution stopped: time limit exceeded."
            if executed.output_limited:
                diagnostics += "\nExecution stopped: output limit exceeded (64 KiB)."
            result.tests.append(
                TestResult(
                    name=case.name,
                    passed=(
                        executed.returncode == case.expected_exit_code
                        and not executed.timed_out
                        and not executed.output_limited
                    ),
                    exit_code=None if executed.timed_out else executed.returncode,
                    stdout=executed.stdout,
                    stderr=diagnostics,
                )
            )
            if time.monotonic() >= deadline:
                result.timed_out = True
                break
        return result
