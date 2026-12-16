import dataclasses
import datetime
import io
import logging
import os
import re
import shlex
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

import serde
import yaml

from common.utils import parse_time_interval
from kelvin.settings import BASE_DIR
from web.markdown_utils import ProcessedMarkdown, load_readme
from .docker import ExecutionLimitsUpdate, NetworkMode
from .jobs import Job
from .script import Script

logger = logging.getLogger(__name__)


class File:
    def __init__(self, path):
        self.path = path

    def open(self, mode="r"):
        if isinstance(self.path, io.BytesIO):
            if "b" in mode:
                return io.BytesIO(self.path.getvalue())
            return io.StringIO(self.path.getvalue().decode("utf-8"))
        return open(self.path, mode)

    def size(self):
        if isinstance(self.path, io.BytesIO):
            return len(self.path.getvalue())
        return os.stat(self.path).st_size

    def read(self, mode="r"):
        with self.open(mode) as f:
            return f.read()


class Test:
    def __init__(self, name: str):
        self.name = name
        self.args = []
        self.exit_code = 0
        self.pos = 99
        self.files = {}
        self.check = None
        self._title = None
        self.script = None

    @property
    def stdin(self):
        if "stdin" not in self.files:
            return None
        return self.files["stdin"]

    @property
    def stdout(self):
        if "stdout" not in self.files:
            return None
        return self.files["stdout"]

    @property
    def stderr(self):
        if "stderr" not in self.files:
            return None
        return self.files["stderr"]

    @property
    def escaped_args(self):
        return " ".join(map(shlex.quote, self.args))

    @property
    def title(self):
        return self._title if self._title else self.name

    def sorted_files(self):
        def sorter(item):
            name = item[0]
            f = item[1]

            if name == "stdin":
                return 0, "stdin"

            if f.input:
                return 1, name

            if name == "stdout":
                return 2, "stdout"

            return 3, name

        sorted_values = list(self.files.items())
        sorted_values.sort(key=sorter)
        return list(sorted_values)

    @title.setter
    def title(self, value):
        self._title = value

    def add_memory_file(self, name, input=False):
        f = io.BytesIO()
        self.files[name] = TestFile(File(f), input=input)
        return f


class TestFile:
    def __init__(self, file: File, input=False):
        self.file = file
        self.input = input

    def open(self, mode="r"):
        return self.file.open(mode)

    def read(self, mode="r"):
        return self.file.read(mode)

    def size(self):
        if isinstance(self.file.path, io.BytesIO):
            return len(self.file.path.getvalue())
        return os.stat(self.file.path).st_size

    @property
    def path(self):
        return self.file.path


class EvaluationContext:
    """
    Context for evaluating submits of a given task.

    The context is loaded from a task directory, and it may contain:
    - config.yml: defines the individual jobs of the evaluation workflow
    - tests.yml: defines tests which should be executed when running the `tests` job
    - test files: those are automatically detected and added to the test set
    - script.py: custom Python script that can generate custom tests and provide variables for
      readme.md
    - readme.md: task README which can be enhanced by script.py
    """

    def __init__(self, task_path: Path, meta: Optional[Dict[str, Any]] = None):
        """
        - `task_path` is a task directory
        - `meta` contains additional metadata which is passed to script.py when evaluating dynamic
            context data.
        """
        self.task_path = task_path

        # Note: the meta attribute is used a lot by existing `script.py` files
        # It should not be removed or moved.
        self.meta = meta if meta else {}
        self.warnings = []

        config_path = os.path.join(task_path, "config.yml")
        self.config = WorkflowConfig()
        self.tests_dict = {}
        try:
            with open(config_path) as f:
                config_content = f.read()
            config_result = WorkflowConfig.parse(config_content)
            self.config = config_result.config
            for key in config_result.unknown_keys:
                self.add_warning(f"Unknown config.yml key `{key}`")
        except FileNotFoundError:
            pass
        except WorkflowValidationError as e:
            self.add_warning(e)

        try:
            # Load statically known tests
            test_config = TestConfig.parse(os.path.join(task_path, "tests.yml"))
            self.tests_dict = load_tests(self.config, test_config)
        except WorkflowValidationError as e:
            self.add_warning(e)

        self.pipeline: list[WorkflowJob] = self.config.jobs

        self.script = None
        if os.path.exists(os.path.join(self.task_path, "script.py")):
            try:
                self.script = Script(self.task_path, self.meta, self.add_warning)

                # Then enrich tests using a dynamic script, if present
                self.script.call("gen_tests", self)
            except Exception as e:
                self.add_warning(f"script.py: {e}\n{traceback.format_exc()}")

        # And finally discover test files
        record_test_files(self.tests_dict, task_path)

        # And renumber all tests
        for pos, test in enumerate(self.tests_dict.values()):
            test.pos = pos

    @property
    def tests(self) -> list[Test]:
        return sorted(self.tests_dict.values(), key=lambda t: (t.pos, t.name))

    @property
    def queue(self) -> str:
        return self.config.queue

    @property
    def timeout(self) -> datetime.timedelta:
        return self.config.timeout

    def create_test(self, name: str) -> Test:
        """
        Get or create an existing test.
        Note: this function is used a lot in existing `script.py` files.
        Its signature should not be changed.
        """
        name = str(name)
        if name not in self.tests_dict:
            self.tests_dict[name] = Test(name)

        return self.tests_dict[name]

    def add_warning(self, message):
        self.warnings.append(message)

    def load_readme(self) -> ProcessedMarkdown | None:
        try:
            task_relpath = os.path.relpath(self.task_path, os.path.join(BASE_DIR, "tasks"))
            vars = {}
            if self.script:
                vars = self.script.call("readme_vars", self)
            return load_readme(task_relpath, vars)
        except Exception as e:
            self.add_warning(f"script.py: {e}\n{traceback.format_exc()}")


@dataclasses.dataclass
class EvaluationPaths:
    """
    Paths required for executing evaluation jobs.
    """

    task_dir: Path
    submit_dir: Path
    result_dir: Path

    @staticmethod
    def from_dir(dir: Path) -> "EvaluationPaths":
        task_dir = Path(os.path.join(dir, "task"))
        submit_dir = Path(os.path.join(dir, "submit"))
        result_dir = Path(os.path.join(dir, "result"))
        return EvaluationPaths(task_dir=task_dir, submit_dir=submit_dir, result_dir=result_dir)

    def with_result_dir(self, result_dir: Path) -> "EvaluationPaths":
        return dataclasses.replace(self, result_dir=result_dir)


@dataclasses.dataclass()
class TestDefinition:
    name: str
    title: str
    exit_code: int
    args: list[str]


@dataclasses.dataclass()
class WorkflowJob:
    id: str
    title: str
    fail_on_error: bool
    job: Any | Job  # Pipeline or Job class


@dataclasses.dataclass()
class WorkflowConfig:
    """
    Represents config stored in config.yml.
    It configures various options for evaluating a submit.
    """

    tests: list[TestDefinition] = dataclasses.field(default_factory=list)
    jobs: list[WorkflowJob] = dataclasses.field(default_factory=list)
    queue: str = "evaluator"
    timeout: datetime.timedelta = datetime.timedelta(seconds=180)

    @staticmethod
    def parse(config: str) -> "WorkflowConfigParseResult":
        default_config = WorkflowConfig()
        queue = default_config.queue
        timeout = default_config.timeout
        tests = []
        jobs = []
        unknown_keys: list[str] = []
        ignored_keys = {"async"}

        try:
            conf = yaml.load(config, Loader=yaml.SafeLoader)
        except BaseException as e:
            raise InvalidWorkflowYaml(f"Invalid config.yml file: {e}")
        if conf and isinstance(conf, dict):
            for key, value in conf.items():
                if key == "queue":
                    queue = value
                elif key == "timeout":
                    timeout = parse_timeout(value)
                elif key == "tests":
                    tests = parse_config_tests(value)
                elif key == "pipeline":
                    jobs = parse_config_jobs(value)
                elif key not in ignored_keys:
                    unknown_keys.append(key)
        else:
            raise InvalidWorkflowYaml(
                f"Invalid config.yml file. Expected a dictionary, found {type(conf)}"
            )
        return WorkflowConfigParseResult(
            config=WorkflowConfig(queue=queue, timeout=timeout, tests=tests, jobs=jobs),
            unknown_keys=unknown_keys,
        )


@dataclasses.dataclass()
class WorkflowConfigParseResult:
    config: WorkflowConfig
    unknown_keys: list[str] = dataclasses.field(default_factory=list)


def parse_config_tests(value: list[Any]) -> list[TestDefinition]:
    """
    Parse workflow tests, either from `tests:` field in `config.yml` or from a `tests.yml` file.
    """

    @serde.serde(deny_unknown_fields=True)
    class TestDefinitionYaml:
        name: Optional[str | int] = None
        title: Optional[str] = None
        exit_code: int = 0
        args: list[Any] = dataclasses.field(default_factory=list)

    tests = []
    try:
        for test in value:
            test = serde.from_dict(TestDefinitionYaml, test)
            name = test.name if test.name is not None else len(tests)
            title = test.title if test.title is not None else name
            args = [str(arg) for arg in test.args]
            tests.append(
                TestDefinition(
                    name=str(name),
                    title=str(title),
                    exit_code=test.exit_code,
                    args=args,
                )
            )
    except BaseException as e:
        raise WorkflowValidationError(f"Invalid test configuration: {e}")
    return tests


class WorkflowValidationError(BaseException):
    pass


class InvalidWorkflowYaml(WorkflowValidationError):
    pass


def parse_execution_limits(
    memory=None, fsize=None, network=None, **kwargs
) -> ExecutionLimitsUpdate:
    if memory is not None:
        memory = parse_human_size(memory)
    if fsize is not None:
        fsize = parse_human_size(fsize)
    if network is not None:
        match network:
            case "bridge":
                network = NetworkMode.Bridge
            case "none":
                network = NetworkMode.Isolated
            case _:
                raise WorkflowValidationError(f"Invalid network mode {network}")
    return ExecutionLimitsUpdate(memory=memory, fsize=fsize, network=network)


def parse_human_size(txt: Any) -> int:
    m = re.match(r"^([0-9]+(\.[0-9]+)?)\s*(K|M|G|T)?B?$", str(txt).strip())
    if not m:
        raise WorkflowValidationError(f"Invalid size: {txt}")

    num = float(m.group(1))
    multipliers = ["K", "M", "G", "T"]

    mult = 1
    if m.group(3):
        mult = 2 ** (10 * (1 + multipliers.index(m.group(3))))

    return int(num * mult)


def parse_timeout(timeout: Any) -> datetime.timedelta:
    return parse_time_interval(timeout)


def parse_string_list(value: Any, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise WorkflowValidationError(f"`{key}` has to be a list of strings")
    return value


def parse_flags(value: Any, key: str) -> list[str]:
    """
    Parses command-line flags, which can be either a string (`-Wall -g`) or a list of flags.
    """
    if value is None:
        return []
    if isinstance(value, str):
        try:
            flags = shlex.split(value)
        except ValueError as e:
            raise WorkflowValidationError(f"`{key}` cannot be parsed: {e}")
    elif isinstance(value, list) and all(isinstance(item, (str, int, float)) for item in value):
        flags = [str(item) for item in value]
    else:
        raise WorkflowValidationError(f"`{key}` has to be a string or a list of flags")
    # The compiler wrapper receives the flags one per line
    for flag in flags:
        if not flag or any(c in flag for c in "\n\r\0"):
            raise WorkflowValidationError(f"`{key}` cannot contain empty flags or line breaks")
    return flags


def parse_output_filename(value: Any) -> str:
    """
    Parses the name of a built executable. It has to be a plain file name, because the executable
    is renamed outside the sandbox (a directory in the path could be a symlink created by the build).
    """
    # The first character rules out options (`-main`), `.`, `..` and hidden files
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", value):
        raise WorkflowValidationError(
            f"`output` has to be a plain file name (e.g. `main`), not `{value}`"
        )
    return value


def parse_config_jobs(value: list[Any]) -> list[WorkflowJob]:
    if not isinstance(value, list):
        raise WorkflowValidationError("Pipeline has to be a list of jobs")

    from . import pipelines
    from .jobs.tests import TestsJob
    from .jobs.autograder import AutoGraderJob
    from .jobs.gcc import GccJob

    @serde.serde()
    class JobOptionsYaml:
        type: str
        title: Optional[str] = None
        fail_on_error: bool = True
        args: dict[str, Any] = serde.field(flatten=True, default_factory=dict)

    jobs = []

    counter = 1
    for item in value:
        try:
            parsed_job: JobOptionsYaml = serde.from_dict(JobOptionsYaml, item)
            job_type = parsed_job.type

            id = f"{counter:03}_{item['type']}"
            args = parsed_job.args
            if job_type == "tests":
                limits_args = args.pop("limits", {})
                per_test_timeout = args.pop("timeout", None)
                if per_test_timeout is not None:
                    per_test_timeout = parse_timeout(per_test_timeout)
                limits = parse_execution_limits(**limits_args)
                image = args.pop("image", None)
                before = args.pop("before", None)
                executable = args.pop("executable", None)

                # We construct the kwargs manually to keep the default argument values in TestsJob
                kwargs = {}
                if image is not None:
                    kwargs["image_name"] = image
                if before is not None:
                    kwargs["before"] = before
                if executable is not None:
                    kwargs["executable"] = executable
                if per_test_timeout is not None:
                    kwargs["per_test_timeout"] = per_test_timeout

                pipeline = TestsJob(
                    limits=limits,
                    **kwargs,
                )
            elif job_type == "gcc":
                # We construct the kwargs manually to keep the default argument values in GccJob
                kwargs = {}
                for key in ("flags", "ldflags", "cmakeflags", "makeflags"):
                    if key in args:
                        kwargs[key] = parse_flags(args.pop(key), key)
                if "output" in args:
                    kwargs["output"] = parse_output_filename(args.pop("output"))
                if "timeout" in args:
                    kwargs["timeout"] = parse_timeout(args.pop("timeout"))
                if "before" in args:
                    kwargs["before"] = parse_string_list(args.pop("before"), "before")
                limits = parse_execution_limits(**args.pop("limits", {}))
                # Unknown keys are ignored, like in the `tests` job

                pipeline = GccJob(limits=limits, **kwargs)
            elif job_type == "auto_grader":
                pipeline = AutoGraderJob(**args)
            else:
                pipeline = pipelines.DockerPipe(f"kelvin/{job_type}", **args)
                pipeline.id = id  # TODO: get rid of this

            job = WorkflowJob(
                job=pipeline,
                title=parsed_job.title if parsed_job.title is not None else job_type,
                fail_on_error=parsed_job.fail_on_error,
                id=id,
            )
            counter += 1

            jobs.append(job)
        except BaseException as e:
            raise WorkflowValidationError(f"pipe {item['type']}: {e}\n{traceback.format_exc()}")
    return jobs


@dataclasses.dataclass()
class TestConfig:
    """
    Test config stored in tests.yml.
    It configures tests for the `tests` job.
    """

    tests: list[TestDefinition]

    @staticmethod
    def parse(path: str) -> "TestConfig":
        tests = []

        try:
            with open(path) as f:
                conf = yaml.load(f.read(), Loader=yaml.SafeLoader)
                if conf:
                    tests = parse_config_tests(conf)
        except FileNotFoundError:
            pass
        return TestConfig(tests=tests)


def load_tests(config: WorkflowConfig, test_config: TestConfig) -> Dict[str, Test]:
    tests: Dict[str, Test] = {}

    def update_test(test: Test, test_def: TestDefinition):
        test.title = test_def.title
        test.exit_code = test_def.exit_code
        test.args = test_def.args

    # First, add tests loaded from the main config
    for test_def in config.tests:
        test = Test(name=test_def.name)
        update_test(test, test_def)
        tests[test.name] = test

    # Then add tests from the test config
    for test_def in test_config.tests:
        name = test_def.name
        if name in tests:
            test = tests[name]
        else:
            test = Test(name=name)
        update_test(test, test_def)
        tests[name] = test

    return tests


def record_test_files(tests: Dict[str, Test], task_path: Path):
    try:
        files = os.listdir(task_path)
    except FileNotFoundError:
        return

    def get_test(name: str) -> Test:
        if name in tests:
            return tests[name]
        test = Test(name=name)
        tests[name] = test
        return test

    for f in files:
        name = f.split(".")[0]
        path = os.path.join(task_path, f)

        n = f[len(name) + 1 :]
        if n in ["in", "out", "err"]:
            get_test(name).files["std" + n] = TestFile(File(path), n == "in")

        parts = n.split(".", 1)
        if parts[0] == "file_in":
            get_test(name).files[parts[1]] = TestFile(File(os.path.join(task_path, f)), True)
        elif parts[0] == "file_out":
            get_test(name).files[parts[1]] = TestFile(File(os.path.join(task_path, f)), False)
