import os
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from evaluator.docker import (
    ExecutionLimitsUpdate,
    NetworkMode,
    mib,
)
from evaluator.evaluation import WorkflowConfig, WorkflowValidationError
from evaluator.jobs.gcc import (
    WITH_COMPILER_WRAPPER,
    BuildFailed,
    GccJob,
    find_single_executable,
    find_sources,
)


def parse_gcc_job(config: str) -> GccJob:
    jobs = WorkflowConfig.parse(config).config.jobs
    assert len(jobs) == 1
    job = jobs[0].job
    assert isinstance(job, GccJob)
    return job


def test_parse_gcc_defaults():
    job = parse_gcc_job("""
pipeline:
    - type: gcc
""")
    assert job.flags == []
    assert job.ldflags == []
    assert job.cmakeflags == []
    assert job.makeflags == []
    assert job.output == "main"
    assert job.before == []
    assert job.limits == ExecutionLimitsUpdate()


def test_parse_gcc_flags_string_and_list():
    job = parse_gcc_job("""
pipeline:
    - type: gcc
      flags: -Wall -DMSG="hello world"
      ldflags: [-lm]
      cmakeflags: -DCMAKE_BUILD_TYPE=Debug
      makeflags: [-j4, all]
""")
    assert job.flags == ["-Wall", "-DMSG=hello world"]
    assert job.ldflags == ["-lm"]
    assert job.cmakeflags == ["-DCMAKE_BUILD_TYPE=Debug"]
    assert job.makeflags == ["-j4", "all"]


def test_parse_gcc_options():
    job = parse_gcc_job("""
pipeline:
    - type: gcc
      output: prog
      timeout: 30s
      before:
        - apt-get install -y libfoo
      limits:
        memory: 1G
        fsize: 16M
        network: bridge
""")
    assert job.output == "prog"
    assert job.timeout == timedelta(seconds=30)
    assert job.before == ["apt-get install -y libfoo"]
    assert job.limits == ExecutionLimitsUpdate(
        memory=mib(1024), fsize=mib(16), network=NetworkMode.Bridge
    )


@pytest.mark.parametrize(
    "option",
    [
        "output: ../main",
        "output: build/main",
        "output: .",
        "output: -main",
        "output: ''",
        "flags: {a: b}",
        'flags: "-DX=\'unterminated"',
        'flags: ["-Wall", ""]',
        'flags: ["-DA\\nB"]',
        "makeflags: [[-j4]]",
        "before: apt-get install foo",
        "limits: {network: host}",
    ],
)
def test_parse_gcc_invalid(option: str):
    with pytest.raises(WorkflowValidationError):
        WorkflowConfig.parse(f"""
pipeline:
    - type: gcc
      {option}
""")


def test_find_sources(tmp_path: Path):
    (tmp_path / "sub").mkdir()
    for name in ["b.c", "a.cpp", "-fplugin=x.c", "sub/c.c", "notes.txt", "header.h"]:
        (tmp_path / name).write_text("")
    os.symlink(tmp_path / "sub", tmp_path / "linked")

    assert find_sources(tmp_path) == ["./-fplugin=x.c", "./a.cpp", "./b.c", "./sub/c.c"]


def test_find_executable_ignores_symlinks_and_directories(tmp_path: Path):
    (tmp_path / "dir").mkdir(mode=0o755)
    (tmp_path / "source.c").write_text("")
    os.symlink("/bin/sh", tmp_path / "shell")
    program = tmp_path / "program"
    program.write_text("")
    program.chmod(0o755)

    assert find_single_executable(tmp_path) == "program"


def test_find_executable_lists_at_most_ten_names(tmp_path: Path):
    for i in range(12):
        program = tmp_path / f"program{i:02}"
        program.write_text("")
        program.chmod(0o755)

    with pytest.raises(BuildFailed, match=r"program09 and 2 more$"):
        find_single_executable(tmp_path)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_compiler_wrapper_prefix_keeps_path_and_arguments():
    output = subprocess.run(
        [
            *WITH_COMPILER_WRAPPER,
            "sh",
            "-c",
            'echo "$PATH"; printf "%s\\n" "$@"',
            "x",
            "$HOME",
            "a b",
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # PATH of the image is kept, the arguments are not interpreted by the shell
    assert output == "/wrapper:/usr/bin:/bin\n$HOME\na b\n"


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_compiler_wrapper_appends_flags(tmp_path: Path):
    # The wrapper executes /usr/bin/<its name>, so we install it as `echo`
    wrapper = Path(__file__).parents[1] / "images" / "gcc" / "wrapper"
    echo = tmp_path / "echo"
    shutil.copy(wrapper, echo)
    (tmp_path / "a.c").write_text("")
    output = subprocess.run(
        ["sh", echo, "-c", "main.c"],
        env={"KELVIN_COMPILER_FLAGS": "-Wall\n-DMSG=a b\n*.c"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # The flags are not split or expanded by the shell
    assert output == "-fdiagnostics-color=always -c main.c -Wall -DMSG=a b *.c\n"
