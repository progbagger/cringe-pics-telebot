import os
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
SHA = "a" * 40


@pytest.mark.parametrize(
    "command",
    ["", "bash", "deploy abc", f"deploy\t{SHA}", f"deploy {SHA} other-project", f"deploy {SHA}\n"],
)
def test_forced_ssh_command_rejects_everything_except_deploy_with_a_full_sha(command: str) -> None:
    # arrange
    environment = os.environ | {"SSH_ORIGINAL_COMMAND": command}

    # act
    result = subprocess.run(
        [sys.executable, "-I", DEPLOY / "cringe-pics-deploy.py", "request"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=5,
    )

    # assert
    assert result.returncode == 1
    assert result.stderr.strip() == "This key accepts only deploy <full SHA>."


def test_actions_ssh_client_sends_only_sha_and_requires_pinned_host_key(tmp_path: Path) -> None:
    # arrange
    ssh = tmp_path / "ssh"
    ssh.write_text(
        '#!/bin/sh\nset -eu\ntest -z "${DEPLOY_SSH_KEY:-}${DEPLOY_SSH_KNOWN_HOSTS:-}"\nprintf "%s\\n" "$@"\n'
    )
    ssh.chmod(0o755)
    environment = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DEPLOY_SHA": SHA,
        "DEPLOY_HOST": "server.example.test",
        "DEPLOY_PORT": "2022",
        "DEPLOY_USER": "deploy-cringe-pics",
        "DEPLOY_SSH_KEY": "test-key",
        "DEPLOY_SSH_KNOWN_HOSTS": "test-known-hosts",
    }

    # act
    result = subprocess.run(
        ["bash", DEPLOY / "ssh-deploy.sh"], env=environment, capture_output=True, text=True, timeout=5
    )

    # assert
    assert result.returncode == 0, result.stderr
    arguments = result.stdout.splitlines()
    assert arguments[-5:] == ["-p", "2022", "deploy-cringe-pics@server.example.test", "deploy", SHA]
    assert "StrictHostKeyChecking=yes" in arguments
    assert "GlobalKnownHostsFile=/dev/null" in arguments
    pinned_file = next(
        argument.removeprefix("UserKnownHostsFile=")
        for argument in arguments
        if argument.startswith("UserKnownHostsFile=")
    )
    assert not Path(pinned_file).exists()
