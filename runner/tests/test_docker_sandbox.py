"""Checks that do not require a Docker daemon or a gVisor installation."""

import sys
from unittest.mock import Mock

import pytest

from app.docker_sandbox import (
    OUTPUT_LIMIT,
    PROGRAM_PATH,
    DockerSandbox,
    SandboxError,
    _capture,
    _Output,
)
from app.sandbox import TestCase


def sandbox_with_commands(monkeypatch: pytest.MonkeyPatch) -> tuple[DockerSandbox, Mock]:
    monkeypatch.setattr("app.docker_sandbox.shutil.which", lambda _: "docker")
    sandbox = DockerSandbox()
    commands = Mock()
    monkeypatch.setattr(sandbox, "_command", commands)
    return sandbox, commands


def test_capture_handles_both_output_streams() -> None:
    result = _capture(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"],
        seconds=5,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "out"
    assert result.stderr.strip() == "err"


def test_capture_stops_a_hung_process() -> None:
    result = _capture([sys.executable, "-c", "import time; time.sleep(10)"], seconds=0.2)
    assert result.timed_out


def test_capture_caps_combined_output_without_deadlocking() -> None:
    result = _capture(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('x' * 100000); sys.stderr.write('y' * 100000)",
        ],
        seconds=5,
    )
    assert result.output_limited
    assert len(result.stdout.encode()) + len(result.stderr.encode()) <= OUTPUT_LIMIT


def test_capture_handles_stdin_that_is_not_consumed() -> None:
    result = _capture(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        b"x" * 65536,
        seconds=0.2,
    )
    assert result.timed_out


def test_compiler_failure_still_removes_container(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.side_effect = [
        _Output(0, "container-id", ""),
        _Output(0, "", ""),
        _Output(1, "", "syntax error"),
        _Output(0, "removed", ""),
    ]
    result = sandbox.run_code("not C", [TestCase(name="bad")])
    assert not result.compiled
    assert "syntax error" in result.compiler_output
    assert not result.tests
    assert commands.call_args.args[0][:2] == ["rm", "--force"]


def test_runtime_timeout_cannot_pass_and_removes_container(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.side_effect = [
        _Output(0, "id", ""),
        _Output(0, "", ""),
        _Output(0, "", ""),
        _Output(-9, "partial", "", timed_out=True),
        _Output(0, "removed", ""),
    ]
    result = sandbox.run_code("int main(void){for(;;){}}", [TestCase(name="loop")])
    assert result.compiled
    assert result.timed_out
    assert not result.tests[0].passed
    assert result.tests[0].exit_code is None
    assert "time limit" in result.tests[0].stderr
    assert commands.call_args.args[0][:2] == ["rm", "--force"]


def test_output_limit_is_distinct_from_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.side_effect = [
        _Output(0, "id", ""),
        _Output(0, "", ""),
        _Output(0, "", ""),
        _Output(0, "many bytes", "", output_limited=True),
        _Output(0, "removed", ""),
    ]
    result = sandbox.run_code("int main(void){return 0;}", [TestCase(name="flood")])
    assert not result.tests[0].passed
    assert not result.timed_out
    assert "output limit" in result.tests[0].stderr


def test_exit_124_is_not_misreported_as_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.side_effect = [
        _Output(0, "id", ""),
        _Output(0, "", ""),
        _Output(0, "", ""),
        _Output(124, "", ""),
        _Output(0, "removed", ""),
    ]
    result = sandbox.run_code(
        "int main(void){return 124;}", [TestCase(name="exit124", expected_exit_code=124)]
    )
    assert result.tests[0].passed
    assert not result.timed_out


def test_runtime_failure_has_no_fallback_and_attempts_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.side_effect = [
        _Output(125, "", "unknown runtime runsc"),
        _Output(1, "", "Error: No such container: generated-name"),
    ]
    with pytest.raises(SandboxError, match="unknown runtime"):
        sandbox.run_code("int main(void){return 0;}", [])
    assert commands.call_count == 2


def test_cleanup_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.side_effect = [
        _Output(0, "id", ""),
        _Output(0, "", ""),
        _Output(0, "", ""),
        _Output(1, "", "daemon unavailable"),
    ]
    with pytest.raises(SandboxError, match="cleanup failed"):
        sandbox.run_code("int main(void){return 0;}", [])


def test_each_case_uses_a_distinct_container_and_literal_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    commands.return_value = _Output(0, "", "")
    literal = "$(touch /tmp/unwanted); echo hello"
    result = sandbox.run_code(
        "int main(void){return 0;}",
        [TestCase(name="first", args=[literal]), TestCase(name="second")],
    )
    assert len(result.tests) == 2
    calls = [call.args[0] for call in commands.call_args_list]
    starts = [call for call in calls if call[0] == "run"]
    assert len(starts) == 2
    assert starts[0][starts[0].index("--name") + 1] != starts[1][starts[1].index("--name") + 1]
    execution = next(call for call in calls if PROGRAM_PATH in call and "gcc" not in call)
    assert execution[-1] == literal
    for start in starts:
        assert start[start.index("--runtime") + 1] == "runsc"
        assert start[start.index("--network") + 1] == "none"
        assert "--read-only" in start
        assert "--volume" not in start


@pytest.mark.parametrize(
    ("source", "tests"),
    [
        ("", []),
        ("x" * 65537, []),
        ("int x;", [TestCase(name="a", stdin="x" * 65537)]),
        ("int x;", [TestCase(name="a", args=["bad\x00arg"])]),
        ("int x;", [TestCase(name="a")] * 11),
    ],
)
def test_invalid_requests_never_start_docker(
    monkeypatch: pytest.MonkeyPatch, source: str, tests: list[TestCase]
) -> None:
    sandbox, commands = sandbox_with_commands(monkeypatch)
    with pytest.raises(ValueError):
        sandbox.run_code(source, tests)
    commands.assert_not_called()
