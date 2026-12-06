import enum
import functools
import hashlib
import json
import logging
import math
import os
import shlex
import signal
import subprocess
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, TYPE_CHECKING, cast

import docker
import docker.errors
import requests
from docker.models.containers import Container
from docker.types import LogConfig, Mount, Ulimit

if TYPE_CHECKING:
    from .evaluation import EvaluationPaths

logger = logging.getLogger(__name__)


@dataclass
class DockerImage:
    name: str
    version: str

    def full_name(self) -> str:
        return f"{self.name}:{self.version}"


def prepare_docker_image(name: str, before: list[str] | None = None) -> DockerImage:
    """
    Prepares a Docker container for execution and returns its name.
    `before` can be a list of commands that will be executed on top of the baseline image with the
    given `name`.
    """
    image = normalize_docker_image(name)

    if not before:
        return image

    name = image.full_name()
    hash = hashlib.md5((name + "\n".join(before)).encode("utf-8")).hexdigest()
    target_image = DockerImage(name=image.name, version=hash)
    target_name = target_image.full_name()

    instructions = [f"FROM {name}"] + [f"RUN {cmd}" for cmd in before]

    logging.warning(f"Building image {target_name}")
    try:
        subprocess.check_output(
            ["docker", "build", "-", "-t", target_name],
            input="\n".join(instructions),
            text=True,
            stderr=subprocess.STDOUT,
        )
    except subprocess.CalledProcessError as e:
        if "pull access denied for" in e.output:
            raise ImageNotFoundException(name)
        raise Exception(e.output)
    return target_image


Bytes = int


class NetworkMode(enum.Enum):
    # No internet access, corresponds to `network=none`
    Isolated = 0
    # Bridged internet access
    Bridge = 1


@dataclass
class ExecutionLimits:
    # How much memory can the container use?
    memory: Bytes
    # How much disk space can the container use?
    # In bytes.
    fsize: Bytes
    # Networking mode
    network: NetworkMode

    @staticmethod
    def default() -> "ExecutionLimits":
        return ExecutionLimits(
            memory=mib(128),
            fsize=mib(128),
            network=NetworkMode.Isolated,
        )

    def update(self, update: "ExecutionLimitsUpdate") -> "ExecutionLimits":
        memory = update.memory if update.memory is not None else self.memory
        fsize = update.fsize if update.fsize is not None else self.fsize
        network = update.network if update.network is not None else self.network
        return ExecutionLimits(memory=memory, fsize=fsize, network=network)


@dataclass
class ExecutionLimitsUpdate:
    memory: Bytes | None = None
    fsize: Bytes | None = None
    network: NetworkMode | None = None


def mib(mib: Bytes) -> Bytes:
    """
    Convert MiBibytes to bytes.
    """
    return mib * (1024 * 1024)


IMAGE_LIMITS = {
    # The same file size limit as the legacy gcc pipe
    "kelvin/gcc": ExecutionLimitsUpdate(fsize=mib(16)),
    "kelvin/dotnet": ExecutionLimitsUpdate(
        network=NetworkMode.Bridge, memory=mib(512), fsize=mib(128)
    ),
    "kelvin/cargo": ExecutionLimitsUpdate(
        network=NetworkMode.Bridge, memory=mib(512), fsize=mib(128)
    ),
    "kelvin/java": ExecutionLimitsUpdate(
        network=NetworkMode.Bridge, memory=mib(512), fsize=mib(128)
    ),
    "kelvin/run": ExecutionLimitsUpdate(network=NetworkMode.Bridge, memory=mib(256), fsize=mib(16)),
    "kelvin/pythonrun": ExecutionLimitsUpdate(
        network=NetworkMode.Bridge, memory=mib(256), fsize=mib(16)
    ),
}


def create_docker_cmd(
    paths: "EvaluationPaths",
    image: DockerImage,
    additional_args: list[str] | None = None,
    cmd: list[Any] | None = None,
    custom_limits: ExecutionLimitsUpdate | None = None,
    env: dict[str, Any] | None = None,
):
    """
    Prepares a `docker run` command for execution of the given `image`.

    - `additional_args` can contain additional arguments for the `docker run` command itself.
    """
    limits = resolve_limits(image, custom_limits)

    if not cmd:
        cmd = []

    cmd = [str(arg) for arg in cmd]

    if not env:
        env = {}

    if not additional_args:
        additional_args = []

    def fmt_value(v):
        if isinstance(v, list):
            return json.dumps(v)
        return v

    env = [f"-ePIPE_{k.upper()}={fmt_value(v)}" for k, v in env.items()]

    template_path = os.path.join("", paths.task_dir, "template")
    if os.path.isdir(template_path):
        additional_args.append("-v")
        additional_args.append(f"{template_path}:/template:ro")

    match limits.network:
        case NetworkMode.Bridge:
            network = "bridge"
        case _:
            network = "none"
    fsize = limits.fsize
    memory = limits.memory

    return [
        "docker",
        "run",
        "--rm",
        "--network",
        network,
        "-w",
        "/work",
        "-v",
        f"{paths.submit_dir}:/work",
        "--ulimit",
        f"fsize={fsize}:{fsize}",
        "-m",
        f"{memory}",
        "--memory-swap",
        f"{memory}",
        "--user",
        f"{os.getuid()}",
        "-i",
        *additional_args,
        *env,
        image.full_name(),
        *cmd,
    ]


def resolve_limits(
    image: DockerImage, custom_limits: ExecutionLimitsUpdate | None = None
) -> ExecutionLimits:
    limits = ExecutionLimits.default()
    limits = limits.update(IMAGE_LIMITS.get(image.name, ExecutionLimitsUpdate()))
    if custom_limits is not None:
        limits = limits.update(custom_limits)
    return limits


@dataclass
class SandboxResult:
    # Exit code of the command, or `None` if it was killed because of a timeout
    exit_code: int | None
    # Combined stdout and stderr, in the order in which the command produced it
    output: str
    # The output was longer than `max_output`, only its end was kept
    truncated: bool
    oom_killed: bool

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None


# Bounds the size of the container log (on the host disk and in memory), which is how we read
# the output. When the log is full, Docker drops its oldest part.
SANDBOX_LOG_CONFIG = LogConfig(
    type=LogConfig.types.JSON, config={"max-size": "2m", "max-file": "2"}
)
# Maximum number of processes (and threads) in a sandbox, protects against fork bombs.
SANDBOX_PIDS_LIMIT = 256
SANDBOX_KILL_TIMEOUT = timedelta(seconds=10)
# The container also ends by itself this long after its timeout, in case the evaluator dies
# (e.g. it is killed during a redeploy) before it could kill and remove the container.
SANDBOX_DEADLINE_GRACE = timedelta(seconds=30)
# Label of all sandbox containers, so that operators can list them
# (`docker ps --filter label=kelvin.sandbox`).
SANDBOX_LABEL = "kelvin.sandbox"


@functools.cache
def docker_client() -> docker.DockerClient:
    # Created lazily (i.e. after rq forks the worker), honours `DOCKER_HOST`
    return docker.from_env()


def run_in_sandbox(
    paths: "EvaluationPaths",
    image: DockerImage,
    cmd: list[str],
    limits: ExecutionLimits,
    timeout: timedelta,
    max_output: Bytes,
    env: dict[str, str] | None = None,
) -> SandboxResult:
    """
    Runs `cmd` in a new container of `image`, with `paths.submit_dir` mounted at /work, and waits
    until it finishes. The container is always removed before this function returns, so that no
    process started by `cmd` survives it.
    """
    mounts = [Mount(target="/work", source=str(paths.submit_dir), type="bind")]
    template_dir = paths.task_dir / "template"
    if template_dir.is_dir():
        mounts.append(
            Mount(target="/template", source=str(template_dir), type="bind", read_only=True)
        )

    logger.debug(f"executing in isolation: `{shlex.join(cmd)}`")
    deadline = math.ceil((timeout + SANDBOX_DEADLINE_GRACE).total_seconds())
    client = docker_client()
    # Named up front, so that the container can be removed even if `create` fails halfway
    name = f"kelvin-sandbox-{uuid.uuid4().hex}"
    # rq enforces the job timeout with SIGALRM. If it interrupted `create`, the daemon would still
    # create the container after we tried to remove it, so the signal is delayed until it exists.
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    try:
        # Note: `create` does not pull missing images, unlike `run`
        container = cast(
            Container,
            client.containers.create(
                image.full_name(),
                command=[
                    "timeout",
                    "-s",
                    "KILL",
                    str(deadline),
                    "sh",
                    "-c",
                    'exec "$@" 2>&1',
                    "sh",
                    *cmd,
                ],
                name=name,
                working_dir="/work",
                user=f"{os.getuid()}:{os.getgid()}",
                environment={"HOME": "/tmp", **(env or {})},
                mounts=mounts,
                # Has to be always explicit, the SDK default is a bridged network
                network_mode="bridge" if limits.network == NetworkMode.Bridge else "none",
                mem_limit=limits.memory,
                memswap_limit=limits.memory,
                ulimits=[
                    Ulimit(name="fsize", soft=limits.fsize, hard=limits.fsize),
                    # Crashes would otherwise store core dumps on the host (e.g. systemd-coredump)
                    Ulimit(name="core", soft=0, hard=0),
                ],
                pids_limit=SANDBOX_PIDS_LIMIT,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                log_config=SANDBOX_LOG_CONFIG,
                labels={SANDBOX_LABEL: "1"},
            ),
        )
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        container.start()
        exit_code: int | None
        try:
            exit_code = container.wait(timeout=timeout.total_seconds())["StatusCode"]
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
            exit_code = None
            try:
                container.kill()
            except docker.errors.APIError:
                # The container has exited in the meantime
                pass
            # Make sure that the container has really stopped before we read its output
            container.wait(timeout=SANDBOX_KILL_TIMEOUT.total_seconds())

        output = container.logs(stdout=True, stderr=True)
        container.reload()
        attrs = cast(dict[str, Any], container.attrs)
        oom_killed = bool(attrs["State"]["OOMKilled"])
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        try:
            client.api.remove_container(name, force=True, v=True)
        except docker.errors.NotFound:
            pass
        except (docker.errors.APIError, requests.exceptions.RequestException) as e:
            # Do not replace the result (or the original exception) with a cleanup error
            logger.warning(f"could not remove sandbox container {name}: {e}")

    truncated = len(output) > max_output
    return SandboxResult(
        exit_code=exit_code,
        output=output[-max_output:].decode("utf-8", errors="replace"),
        truncated=truncated,
        oom_killed=oom_killed,
    )


class ImageNotFoundException(BaseException):
    pass


def normalize_docker_image(name: str) -> DockerImage:
    """
    Normalizes a string containing a Docker image.
    It can be just the name (e.g. `kelvin/run`) or it can also contain the tag (`kelvin/run:foo`).
    If the tag is missing, latest will be used.
    """
    parts = name.split(":")
    basename = parts[0]
    version = "latest" if len(parts) == 1 else parts[1]
    return DockerImage(name=basename, version=version)
