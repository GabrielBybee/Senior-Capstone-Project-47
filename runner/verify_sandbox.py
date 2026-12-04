"""Manual integration checks. Run from runner/: uv run python verify_sandbox.py."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable

from app.docker_sandbox import LABEL, DockerSandbox, SandboxError
from app.sandbox import RunResult, TestCase


def container_ids() -> set[str]:
    docker = shutil.which("docker")
    if docker is None:
        raise SandboxError("Docker CLI not found.")
    command = [docker, "ps", "--all", "--quiet", "--filter", f"label={LABEL}"]
    response = subprocess.run(  # noqa: S603
        command, capture_output=True, text=True, check=True, timeout=15
    )
    return set(response.stdout.split())


def all_passed(result: RunResult) -> bool:
    return result.compiled and bool(result.tests) and all(test.passed for test in result.tests)


def main() -> int:
    sandbox = DockerSandbox()
    before = container_ids()
    cases: list[tuple[str, str, list[TestCase], Callable[[RunResult], bool]]] = [
        (
            "hello world",
            '#include <stdio.h>\nint main(void) { puts("Hello from gVisor!"); return 0; }',
            [TestCase(name="hello")],
            lambda result: all_passed(result) and result.tests[0].stdout == "Hello from gVisor!\n",
        ),
        (
            "stdin and literal arguments",
            "#include <stdio.h>\nint main(int argc, char **argv) { char text[32]; "
            "if(argc != 2 || !fgets(text, sizeof text, stdin)) return 1; "
            'printf("%s|%s", argv[1], text); return 0; }',
            [TestCase(name="input", stdin="Ada\n", args=["$(echo literal); hello"])],
            lambda result: (
                all_passed(result) and result.tests[0].stdout == "$(echo literal); hello|Ada\n"
            ),
        ),
        (
            "compiler error reported",
            "int main(void) { this is not valid C; }",
            [TestCase(name="syntax")],
            lambda result: (
                not result.compiled and bool(result.compiler_output) and not result.tests
            ),
        ),
        (
            "infinite loop stopped",
            "int main(void) { for (;;) {} }",
            [TestCase(name="loop")],
            lambda result: result.compiled and result.timed_out and not result.tests[0].passed,
        ),
        (
            "excessive output stopped",
            '#include <stdio.h>\nint main(void) { for (;;) { puts("many bytes"); } }',
            [TestCase(name="output")],
            lambda result: (
                result.compiled
                and not result.tests[0].passed
                and "output limit" in result.tests[0].stderr
            ),
        ),
        (
            "exit code 124 is not a timeout",
            "int main(void) { return 124; }",
            [TestCase(name="exit124", expected_exit_code=124)],
            lambda result: all_passed(result) and not result.timed_out,
        ),
        (
            "non-root and read-only root filesystem",
            "#include <unistd.h>\n#include <stdio.h>\n#include <errno.h>\n"
            "int main(void) { if (getuid() != 10001) return 1; "
            'FILE *f = fopen("/probe", "w"); if(f) { fclose(f); return 2; } '
            "return errno == EROFS || errno == EACCES ? 0 : 3; }",
            [TestCase(name="restrictions")],
            all_passed,
        ),
        (
            "test cases have separate temporary filesystems",
            "#include <stdio.h>\nint main(void) { "
            'FILE *old = fopen("/tmp/previous-test", "r"); if(old) { fclose(old); return 1; } '
            'FILE *f = fopen("/tmp/previous-test", "w"); if(!f) return 2; fclose(f); return 0; }',
            [TestCase(name="first"), TestCase(name="second")],
            all_passed,
        ),
    ]
    failures = 0
    for title, source, tests, check in cases:
        result = sandbox.run_code(source, tests)
        if check(result):
            print(f"PASS  {title}")
        else:
            failures += 1
            print(f"FAIL  {title}")
            print(result.model_dump_json(indent=2))
        leftovers = container_ids() - before
        if leftovers:
            raise SandboxError(f"Containers remain after {title}: {sorted(leftovers)}")
    print("PASS  no new sandbox containers remain")
    print("Runner verification passed." if failures == 0 else f"{failures} check(s) failed.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (SandboxError, subprocess.SubprocessError, OSError) as exc:
        print(f"STOP  {exc}", file=sys.stderr)
        sys.exit(1)
