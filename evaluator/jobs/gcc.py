import os
import shlex
import stat
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import Job
from ..docker import (
    ExecutionLimitsUpdate,
    prepare_docker_image,
    resolve_limits,
    run_in_sandbox,
)
from ..evaluation import EvaluationContext, EvaluationPaths
from ..report import MAX_OUTPUT, render_status, render_step
from ..results import EvaluationResult

DEFAULT_BUILD_TIMEOUT = timedelta(seconds=120)
SOURCE_EXTENSIONS = (".c", ".cpp")
# The names come from the sandbox, so their number is not bounded
MAX_LISTED_EXECUTABLES = 10

# Puts the compiler wrappers of the `kelvin/gcc` image in front of PATH.
# The command is passed as positional arguments, so it is never interpreted by the shell.
WITH_COMPILER_WRAPPER = ["sh", "-c", 'export PATH="/wrapper:$PATH"; exec "$@"', "sh"]


class GccJob(Job):
    """
    Builds the submission with CMake, make, or by compiling all C/C++ files with gcc/g++.

    The commands run in a sandbox, which only produces raw output.
    The report is generated here, outside the sandbox.
    """

    def __init__(
        self,
        flags: list[str] | None = None,
        ldflags: list[str] | None = None,
        cmakeflags: list[str] | None = None,
        makeflags: list[str] | None = None,
        output: str = "main",
        timeout: timedelta | None = None,
        before: list[str] | None = None,
        limits: ExecutionLimitsUpdate | None = None,
    ):
        self.flags = [] if flags is None else flags
        self.ldflags = [] if ldflags is None else ldflags
        self.cmakeflags = [] if cmakeflags is None else cmakeflags
        self.makeflags = [] if makeflags is None else makeflags
        self.output = output
        self.timeout = timeout if timeout is not None else DEFAULT_BUILD_TIMEOUT
        self.before = [] if not before else before
        self.limits = limits if limits is not None else ExecutionLimitsUpdate()

    def run(self, paths: EvaluationPaths, ctx: EvaluationContext, result: EvaluationResult) -> Any:
        image = prepare_docker_image("kelvin/gcc", self.before)
        limits = resolve_limits(image, self.limits)
        submit_dir = paths.submit_dir

        timeout = min(self.timeout, ctx.config.timeout)
        deadline = time.monotonic() + timeout.total_seconds()
        report: list[str] = []

        def run_step(cmd: list[str], env: dict[str, str], error: str):
            # Every step gets at least one second, so that an exhausted deadline is reported
            # as a timeout of the step
            remaining = timedelta(seconds=max(1.0, deadline - time.monotonic()))
            res = run_in_sandbox(
                paths,
                image,
                WITH_COMPILER_WRAPPER + cmd,
                limits,
                remaining,
                max_output=MAX_OUTPUT,
                env=env,
            )
            report.append(render_step(cmd, res))
            if res.timed_out:
                raise BuildFailed(
                    f"{error}, the build timed out after {timeout.total_seconds():g}s"
                )
            if res.exit_code != 0:
                if res.oom_killed:
                    raise BuildFailed(f"{error}, the build ran out of memory")
                raise BuildFailed(f"{error}, exit code {res.exit_code}")

        try:
            env = build_env(self.flags, self.ldflags)
            if has_file(submit_dir, "cmakelists.txt"):
                run_step(["cmake", *self.cmakeflags, "."], env, "Could not run CMake")

            # The file list needs to be queried again, CMake generates a Makefile
            if has_file(submit_dir, "makefile"):
                run_step(["make", *self.makeflags], env, "Could not run make")
            else:
                sources = find_sources(submit_dir)
                if not sources:
                    raise BuildFailed("Missing source files! Please upload .c or .cpp files.")
                # The flags are passed directly, no environment is needed
                cmd = gcc_command(sources, self.output, self.flags, self.ldflags)
                run_step(cmd, {}, "Compilation failed")

            # All sandbox containers are removed at this point, so nothing can change
            # the files while we look at them
            if not os.path.lexists(submit_dir / self.output):
                executable = find_single_executable(submit_dir)
                report.append(render_step(["mv", executable, self.output]))
                os.rename(submit_dir / executable, submit_dir / self.output)
        except BuildFailed as e:
            report.append(render_status(str(e), success=False))
            return {"failed": True, "html": "\n".join(report)}

        report.append(render_status("Compilation succeeded", success=True))
        return {"failed": False, "html": "\n".join(report)}


class BuildFailed(Exception):
    """
    The build has failed because of the submission.
    """


def build_env(flags: list[str], ldflags: list[str]) -> dict[str, str]:
    """
    Environment of the CMake and make commands. Their compiler calls are not under our control,
    so the teacher's flags are enforced by the compiler wrapper, which appends
    `KELVIN_COMPILER_FLAGS` to every compiler call. If the build also uses `CFLAGS`/`CXXFLAGS`,
    the flags are passed twice, which is harmless.
    """
    return {
        "CC": "gcc",
        "CXX": "g++",
        "CFLAGS": shlex.join(flags),
        "CXXFLAGS": shlex.join(flags),
        "LDFLAGS": shlex.join(ldflags),
        # Colored output of CMake and of the Makefiles that it generates
        "CLICOLOR_FORCE": "1",
        # Used by the clang-tidy job
        "CMAKE_EXPORT_COMPILE_COMMANDS": "ON",
        "KELVIN_COMPILER_FLAGS": "\n".join(flags),
    }


def has_file(dir: Path, name: str) -> bool:
    """
    Checks if `dir` contains a file called `name`, case-insensitively.
    """
    return name in (entry.lower() for entry in os.listdir(dir))


def find_sources(dir: Path) -> list[str]:
    """
    Finds all C/C++ source files in `dir` (recursively).
    Returns paths relative to `dir`, sorted and prefixed with `./`, so that a file name cannot be
    interpreted as a compiler option (e.g. `-fplugin=x.c`).
    """
    sources = []
    # Note: os.walk does not follow symlinks to directories
    for root, _, files in os.walk(dir):
        for file in files:
            if file.endswith(SOURCE_EXTENSIONS):
                path = os.path.relpath(os.path.join(root, file), dir)
                sources.append(os.path.join(".", path))
    return sorted(sources)


def gcc_command(sources: list[str], output: str, flags: list[str], ldflags: list[str]) -> list[str]:
    compiler = "g++" if any(source.endswith(".cpp") for source in sources) else "gcc"
    return [compiler, *sources, "-o", output, *flags, *ldflags]


def find_single_executable(dir: Path) -> str:
    """
    Finds the single executable file built in `dir` (not recursively).
    Symlinks are ignored, they are never followed outside the sandbox.
    """
    executables = []
    with os.scandir(dir) as entries:
        for entry in entries:
            if entry.is_file(follow_symlinks=False):
                mode = entry.stat(follow_symlinks=False).st_mode
                if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
                    executables.append(entry.name)
    executables.sort()

    if not executables:
        raise BuildFailed("No executable has been built.")
    elif len(executables) > 1:
        names = ", ".join(executables[:MAX_LISTED_EXECUTABLES])
        if len(executables) > MAX_LISTED_EXECUTABLES:
            names += f" and {len(executables) - MAX_LISTED_EXECUTABLES} more"
        raise BuildFailed(f"Multiple executables have been built: {names}")
    return executables[0]
