"""Restricted SSH client and socket-activated deployment service for cringe-pics-telebot."""

import fcntl
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

SHA = re.compile(rb"[0-9a-f]{40}")
REQUEST = re.compile(rb"deploy ([0-9a-f]{40})")
SOCKET = Path("/run/cringe-pics-deploy.sock")
SUCCESS = b"OK\n"
FAILURE = b"ERROR\n"
QUIESCENT = {"created", "exited", "dead"}


class DeployError(Exception):
    pass


def request(address: Path, original_command: bytes) -> int:
    if not (command := REQUEST.fullmatch(original_command)):
        print("This key accepts only deploy <full SHA>.", file=sys.stderr)
        return 1

    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(1500)
            connection.connect(str(address))
            connection.sendall(command[1] + b"\n")
            connection.shutdown(socket.SHUT_WR)
            with connection.makefile("rb") as response:
                while line := response.readline(1024):
                    if line in (SUCCESS, FAILURE):
                        return 0 if line == SUCCESS else 1
                    print(line.decode("utf-8", errors="replace").rstrip("\n"), flush=True)
    except OSError:
        pass
    print("The deployment service did not return a result.", file=sys.stderr)
    return 1


@dataclass(frozen=True, slots=True)
class ReleaseState:
    sha: str
    healthy_container: str | None


@dataclass(frozen=True, slots=True)
class Container:
    id: str
    name: str
    status: str
    health: str


@dataclass(frozen=True, slots=True)
class Deployment:
    directory: Path
    state_directory: Path
    project: str

    def run(
        self, *command: str, step: str, timeout: int = 30, allowed: tuple[int, ...] = (0,)
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                command,
                cwd=self.directory,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise DeployError(f"{step}: timed out.") from None
        if result.returncode not in allowed:
            raise DeployError(f"{step}: exit code {result.returncode}.")
        return result

    def compose(self, *args: str, step: str, timeout: int = 30) -> str:
        return self.run("docker", "compose", "--project-name", self.project, *args, step=step, timeout=timeout).stdout

    def ancestor(self, older: str, newer: str) -> bool:
        result = self.run(
            "git", "merge-base", "--is-ancestor", older, newer, step="Check commit history", allowed=(0, 1)
        )
        return result.returncode == 0

    def containers(self) -> list[Container]:
        ids = self.run(
            "docker",
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label=com.docker.compose.project={self.project}",
            "--filter",
            "label=com.docker.compose.service=bot",
            step="List bot containers",
        ).stdout.splitlines()
        if not ids:
            return []
        result = self.run(
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            "{{.Id}} {{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
            *ids,
            step="Inspect bot containers",
        )
        return [Container(*line.split()) for line in result.stdout.splitlines()]

    def save_state(self, sha: str, container: str | None = None) -> None:
        temporary = self.state_directory / "release.tmp"
        temporary.write_text(json.dumps({"sha": sha, "healthy_container": container}), encoding="utf-8")
        temporary.replace(self.state_directory / "release.json")

    def deploy(self, sha: str, report: Callable[[str], None]) -> None:
        with (self.state_directory / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeployError("Another deployment is in progress.") from None
            self.deploy_locked(sha, report)

    def deploy_locked(self, sha: str, report: Callable[[str], None]) -> None:
        if self.run("git", "status", "--porcelain", step="Check checkout").stdout:
            raise DeployError("The deployment checkout has local changes.")
        report(f"Checking {sha} against origin/main.")
        self.run("git", "fetch", "--no-tags", "origin", "refs/heads/main", step="Fetch origin/main", timeout=90)
        kind = self.run("git", "cat-file", "-t", sha, step="Check commit type", allowed=(0, 128)).stdout.strip()
        if kind != "commit" or not self.ancestor(sha, "FETCH_HEAD"):
            raise DeployError("The requested SHA is not a commit in origin/main.")

        release_file = self.state_directory / "release.json"
        release = (
            ReleaseState(**json.loads(release_file.read_text(encoding="utf-8"))) if release_file.exists() else None
        )
        if release is not None and release.sha != sha:
            if self.ancestor(sha, release.sha):
                report(f"Skipping stale revision {sha}; a newer deployment has already started.")
                return
            if not self.ancestor(release.sha, sha):
                raise DeployError("The requested commit and the last deployment have diverged.")

        migration_name = f"{self.project}-deploy-migrate"
        previous = self.containers()
        if any(container.name == f"/{migration_name}" for container in previous):
            raise DeployError("A previous migration container still exists; check it before retrying.")
        active = [container for container in previous if container.status not in QUIESCENT]
        if len(active) > 1:
            raise DeployError("More than one bot container is already active.")
        head = self.run("git", "rev-parse", "HEAD", step="Read checkout SHA").stdout.strip()
        if (
            head == sha
            and len(active) == 1
            and release == ReleaseState(sha, active[0].id)
            and (active[0].status, active[0].health) == ("running", "healthy")
        ):
            report(f"Revision {sha} is already healthy.")
            return

        # The bot bind-mounts the checkout. Stop it before changing the files it reads.
        self.save_state(sha)
        report("Stopping the previous bot.")
        for container in previous:
            self.run("docker", "update", "--restart", "no", container.id, step="Disable old bot restart")
            if container.status not in QUIESCENT:
                self.run("docker", "stop", "--time", "20", container.id, step="Stop previous bot", timeout=45)
        if any(container.status not in QUIESCENT for container in self.containers()):
            raise DeployError("The previous bot did not stop.")
        self.run("git", "switch", "--detach", "--no-overwrite-ignore", sha, step="Switch to checked SHA")

        report("Preparing PostgreSQL and Redis.")
        self.compose("build", "redis", step="Build Redis image", timeout=360)
        self.compose(
            "up",
            "--detach",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "200",
            "postgres",
            "redis",
            step="Wait for PostgreSQL and Redis",
            timeout=260,
        )
        report("Applying PostgreSQL migrations.")
        self.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--name",
            migration_name,
            "bot",
            "uv",
            "run",
            "--isolated",
            "--no-dev",
            "--group",
            "migration",
            "alembic",
            "upgrade",
            "head",
            step="Apply Alembic migrations",
            timeout=420,
        )
        report("Starting the bot.")
        self.compose(
            "up",
            "--detach",
            "--no-deps",
            "--no-build",
            "--force-recreate",
            "--wait",
            "--wait-timeout",
            "150",
            "bot",
            step="Wait for the bot",
            timeout=180,
        )
        running = [container for container in self.containers() if container.status not in QUIESCENT]
        if len(running) != 1 or (running[0].status, running[0].health) != ("running", "healthy"):
            raise DeployError("Expected one healthy bot container. Check the production healthcheck.")
        self.save_state(sha, running[0].id)
        report(f"Revision {sha} deployed and healthy.")


def serve(connection: socket.socket, deployment: Deployment) -> int:
    def send(payload: bytes) -> None:
        # Losing the SSH session must not interrupt a deployment in progress.
        with suppress(OSError):
            connection.sendall(payload)

    def report(message: str) -> None:
        print(message, flush=True)
        send(message.encode() + b"\n")

    connection.settimeout(5)
    try:
        with connection.makefile("rb") as incoming:
            payload = incoming.read(42)
        if not payload.endswith(b"\n") or not SHA.fullmatch(payload[:-1]):
            raise DeployError("Expected one full commit SHA.")
        deployment.deploy(payload[:-1].decode("ascii"), report)
    except DeployError as error:
        report(f"Deployment failed: {error}")
    except (OSError, ValueError, TypeError) as error:
        report(f"Deployment service error: {type(error).__name__}.")
    else:
        send(SUCCESS)
        return 0
    send(FAILURE)
    return 1


def main() -> int:
    match sys.argv[1:]:
        case ["request"]:
            return request(SOCKET, os.environb.get(b"SSH_ORIGINAL_COMMAND", b""))
        case ["serve"]:
            os.environ.clear()
            os.environ.update(
                {
                    "HOME": "/root",
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_TERMINAL_PROMPT": "0",
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                }
            )
            with socket.socket(fileno=0) as connection:
                return serve(
                    connection,
                    Deployment(
                        Path("/srv/cringe-pics-telebot"), Path("/var/lib/cringe-pics-deploy"), "cringe-pics-telebot"
                    ),
                )
        case _:
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
