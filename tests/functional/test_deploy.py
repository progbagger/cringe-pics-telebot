import fcntl
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

DEPLOY_SCRIPT = Path(__file__).resolve().parents[2] / "deploy/cringe-pics-deploy.py"
SERVER = """\
import runpy, socket, sys
from pathlib import Path

code = runpy.run_path(sys.argv[1])
with socket.socket(fileno=0) as connection:
    raise SystemExit(code["serve"](connection, code["Deployment"](Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])))
"""
COMPOSE = """\
services:
  postgres:
    image: postgres:18
    environment:
      POSTGRES_PASSWORD: local-test
    healthcheck:
      test: ["CMD", "pg_isready", "-h", "127.0.0.1"]
      interval: 1s
      timeout: 2s
      retries: 20
    volumes:
      - pg-data:/var/lib/postgresql
  redis:
    build: .
    command: ["sh", "-ec", "exec sleep 86400"]
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
      timeout: 2s
  bot:
    image: postgres:18
    depends_on:
      postgres:
        condition: service_healthy
    volumes:
      - .:/app:ro
    environment:
      PGHOST: postgres
      PGUSER: postgres
      PGPASSWORD: local-test
      PATH: /app:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
    command: ["sh", "-ec", "PGAPPNAME=poller exec psql -c 'SELECT pg_advisory_lock(42); SELECT pg_sleep(86400)'"]
    healthcheck:
      test:
        - CMD-SHELL
        - >-
          psql -Atc "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE application_name = 'poller')" | grep -qx t
      interval: 1s
      timeout: 2s
      retries: 20
    restart: unless-stopped
volumes:
  pg-data:
"""
MIGRATION = """\
#!/bin/sh
set -eu
test "$*" = 'run --isolated --no-dev --group migration alembic upgrade head'
psql -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
DO $$
BEGIN
  IF NOT pg_try_advisory_xact_lock(42) THEN
    RAISE EXCEPTION 'Old poller is still active';
  END IF;
END;
$$;
INSERT INTO deployment_test VALUES ('migrated');
COMMIT;
SQL
"""


def command(directory: Path, *args: str) -> str:
    result = subprocess.run(args, cwd=directory, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@dataclass(frozen=True, slots=True)
class Server:
    upstream: Path
    checkout: Path
    state: Path
    project: str
    first_sha: str

    def compose(self, *args: str) -> str:
        return command(self.checkout, "docker", "compose", "--project-name", self.project, *args)

    def containers(self, service: str) -> str:
        return self.compose("ps", "--quiet", service)

    def sql(self, sql: str) -> str:
        return self.compose("exec", "-T", "postgres", "psql", "-U", "postgres", "-Atc", sql)

    def commit(self, migration: str) -> str:
        (self.upstream / "uv").write_text(migration)
        command(self.upstream, "git", "add", "uv")
        command(self.upstream, "git", "commit", "-m", "New revision")
        return command(self.upstream, "git", "rev-parse", "HEAD")

    def deploy(self, payload: str) -> tuple[int, str]:
        client, worker = socket.socketpair()
        with client, worker:
            args = (DEPLOY_SCRIPT, self.checkout, self.state, self.project)
            with subprocess.Popen(
                [sys.executable, "-c", SERVER, *args],
                stdin=worker.fileno(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process:
                # Close the parent's copy so a crashed worker cannot leave the client waiting.
                worker.close()
                try:
                    client.settimeout(180)
                    client.sendall(payload.encode())
                    client.shutdown(socket.SHUT_WR)
                    with client.makefile("rb") as response:
                        result = response.read().decode()
                    _, errors = process.communicate(timeout=10)
                    assert not errors, errors.decode()
                    return process.returncode, result
                finally:
                    if process.poll() is None:
                        process.kill()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True, timeout=15).returncode:
        pytest.skip("A running Docker Engine is required.")
    upstream = tmp_path / "upstream"
    checkout = tmp_path / "checkout"
    legacy = tmp_path / "legacy"
    state = tmp_path / "state"
    upstream.mkdir()
    state.mkdir()
    command(upstream, "git", "init", "--initial-branch=main")
    command(upstream, "git", "config", "user.name", "Test")
    command(upstream, "git", "config", "user.email", "test@example.test")
    (upstream / "compose.yml").write_text(COMPOSE)
    (upstream / "Dockerfile").write_text("FROM postgres:18\n")
    (upstream / "uv").write_text("#!/bin/sh\nexit 0\n")
    (upstream / "uv").chmod(0o755)
    command(upstream, "git", "add", ".")
    command(upstream, "git", "commit", "-m", "Baseline")
    first_sha = command(upstream, "git", "rev-parse", "HEAD")
    command(tmp_path, "git", "clone", str(upstream), str(checkout))
    command(tmp_path, "git", "clone", str(upstream), str(legacy))
    project = f"cringe-deploy-test-{uuid4().hex[:12]}"
    server = Server(upstream, checkout, state, project, first_sha)
    try:
        try:
            command(legacy, "docker", "compose", "--project-name", project, "up", "--detach", "--wait")
        except AssertionError as error:
            raise AssertionError(f"{error}\n{server.compose('logs', 'bot')}") from error
        server.sql("CREATE TABLE deployment_test (value text); INSERT INTO deployment_test VALUES ('existing');")
        yield server
    finally:
        server.compose("down", "--volumes", "--remove-orphans", "--rmi", "local")


def test_deploy_switches_the_legacy_bot_once_after_migration_and_keeps_database(server: Server) -> None:
    # arrange
    old_bot = server.containers("bot")
    postgres = server.containers("postgres")
    sha = server.commit(MIGRATION)

    # act
    deployed = server.deploy(f"{sha}\n")
    bot = server.containers("bot")
    repeated = server.deploy(f"{sha}\n")
    stale = server.deploy(f"{server.first_sha}\n")

    # assert
    assert deployed[0] == 0, deployed[1]
    assert f"Revision {sha} deployed and healthy.\nOK\n" in deployed[1]
    assert bot and bot != old_bot
    assert server.containers("bot") == bot
    assert server.containers("postgres") == postgres
    assert server.sql("SELECT value FROM deployment_test ORDER BY value") == "existing\nmigrated"
    assert repeated[0] == 0 and "already healthy" in repeated[1]
    assert stale[0] == 0 and "Skipping stale revision" in stale[1]


def test_failed_migration_leaves_bot_stopped_and_allows_retrying_same_sha(server: Server) -> None:
    # arrange
    sha = server.commit(
        MIGRATION.replace(
            "INSERT INTO deployment_test VALUES ('migrated');",
            "INSERT INTO deployment_test SELECT value FROM migration_gate;",
        )
    )
    postgres = server.containers("postgres")

    # act
    failed = server.deploy(f"{sha}\n")

    # assert
    assert failed[0] == 1 and "Apply Alembic migrations" in failed[1] and failed[1].endswith("ERROR\n")
    assert server.containers("bot") == ""
    assert server.containers("postgres") == postgres
    assert server.sql("SELECT value FROM deployment_test") == "existing"

    # arrange
    server.sql("CREATE TABLE migration_gate AS SELECT 'migrated'::text AS value")

    # act
    recovered = server.deploy(f"{sha}\n")

    # assert
    assert recovered[0] == 0, recovered[1]
    assert server.containers("bot")
    assert server.sql("SELECT value FROM deployment_test ORDER BY value") == "existing\nmigrated"


def test_deploy_refuses_a_commit_outside_main_without_stopping_bot(server: Server) -> None:
    # arrange
    bot = server.containers("bot")
    command(server.upstream, "git", "switch", "-c", "candidate")
    candidate = server.commit(MIGRATION)
    command(server.checkout, "git", "fetch", "origin", "candidate")

    # act
    code, output = server.deploy(f"{candidate}\n")

    # assert
    assert code == 1
    assert "not a commit in origin/main" in output
    assert server.containers("bot") == bot


def test_parallel_deploy_is_rejected_by_server_lock(server: Server) -> None:
    # arrange
    bot = server.containers("bot")
    sha = server.commit(MIGRATION)

    # act
    with (server.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, output = server.deploy(f"{sha}\n")

    # assert
    assert code == 1
    assert "Another deployment is in progress." in output
    assert server.containers("bot") == bot


def test_server_rejects_more_than_one_line_before_accessing_checkout(tmp_path: Path) -> None:
    # arrange
    missing = tmp_path / "does-not-exist"
    server = Server(missing, missing, missing, "unused", "a" * 40)

    # act
    code, output = server.deploy(f"{server.first_sha}\n{server.first_sha}\n")

    # assert
    assert code == 1
    assert output == "Deployment failed: Expected one full commit SHA.\nERROR\n"
