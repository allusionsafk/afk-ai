"""Bind embedded chat streams to the owned Docker container and its boot."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from localai.afk_ownership import (
    CONFIG_FILES_LABEL,
    PROJECT_LABEL,
    CommandRunner,
    docker_executable,
    is_owned_container,
    owned_compose_file,
)
from localai.ops import run_command
from localai.readiness import discover

PINNED_WEBUI = (
    "ghcr.io/open-webui/open-webui@sha256:"
    "6a773e5c3a246b65cbe74ce942b294292c0e5f81c138f703d111bc162f7d7c3d"
)
_ID = re.compile(r"[0-9a-f]{64}")
_EPOCH = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[0-9]{1,20}")
_INSPECT = "\n".join(
    "{{json " + field + "}}"
    for field in (
        ".Id",
        ".State.Running",
        ".State.Restarting",
        ".Config.Image",
        ".Config.Labels",
    )
)

# The pinned image execs a single Uvicorn server as PID 1. The OS generation
# comes from procfs and is independent of any response served by Open WebUI.
_READ_GENERATION = """from pathlib import Path
def generation():
    args = Path('/proc/1/cmdline').read_bytes().split(bytes([0]))
    if b'uvicorn' not in args or b'open_webui.main:app' not in args:
        raise SystemExit(2)
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    ticks = Path('/proc/1/stat').read_text().rsplit(') ', 1)[1].split()[19]
    return boot + ':' + ticks
"""
_BRIDGE = (
    _READ_GENERATION
    + """import os
import select
import socket
import sys

if generation() != sys.argv[1]:
    raise SystemExit(2)

with socket.create_connection(('127.0.0.1', 8080), timeout=4) as backend:
    sys.stdout.buffer.write(b'AFK-BOUND\\n')
    sys.stdout.buffer.flush()
    inputs = [0, backend]
    while True:
        readable, _, _ = select.select(inputs, [], [], 600)
        if not readable:
            break
        for source in readable:
            if source == 0:
                data = os.read(0, 65536)
                if data:
                    backend.sendall(data)
                else:
                    inputs.remove(0)
                    backend.shutdown(socket.SHUT_WR)
            else:
                data = backend.recv(65536)
                if not data:
                    raise SystemExit(0)
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
"""
)


@dataclass(frozen=True)
class ChatBinding:
    container: str
    epoch: str


def _is_owned_server(compose: Path, container: str, runner: CommandRunner) -> bool:
    if not _ID.fullmatch(container):
        return False
    result = runner(
        [
            docker_executable(),
            "inspect",
            "--type=container",
            "--format",
            _INSPECT,
            container,
        ],
        timeout_sec=4,
    )
    if result.code:
        return False
    try:
        actual, running, restarting, image, labels = map(
            json.loads, result.stdout.splitlines()
        )
    except ValueError:
        return False
    return (
        actual == container
        and running is True
        and restarting is False
        and image == PINNED_WEBUI
        and isinstance(labels, dict)
        and labels.get("com.docker.compose.service") == "open-webui"
        and isinstance(config := labels.get(CONFIG_FILES_LABEL), str)
        and isinstance(project := labels.get(PROJECT_LABEL), str)
        and is_owned_container(config, project, compose)
    )


def inspect_binding(
    compose: Path, container: str, *, runner: CommandRunner = run_command
) -> ChatBinding | None:
    if not _is_owned_server(compose, container, runner):
        return None
    result = runner(
        [
            docker_executable(),
            "exec",
            container,
            "python",
            "-I",
            "-c",
            _READ_GENERATION + "print(generation())",
        ],
        timeout_sec=4,
    )
    epoch = result.stdout.strip()
    return (
        ChatBinding(container, epoch)
        if result.code == 0 and _EPOCH.fullmatch(epoch)
        else None
    )


def discover_binding(program_root: Path) -> ChatBinding | None:
    compose = owned_compose_file(program_root)
    if compose is None:
        return None
    found = discover(compose, timeout_sec=4)
    servers = [
        container for container in found.owned if container.service == "open-webui"
    ]
    if (
        found.problem
        or found.foreign_same_project
        or len(servers) != 1
        or servers[0].state != "running"
    ):
        return None
    return inspect_binding(compose, servers[0].container_id)


def run_bound_stream(program_root: Path, binding: ChatBinding) -> int:
    compose = owned_compose_file(program_root)
    if (
        compose is None
        or not _EPOCH.fullmatch(binding.epoch)
        or not _is_owned_server(compose, binding.container, run_command)
    ):
        return 3
    # The fixed internal helper compares the generation again before it accepts
    # input. A restart between inspect and exec cannot pass this comparison.
    # Keep stdout binary and inherit only these process pipes.
    return subprocess.call(
        [
            docker_executable(),
            "exec",
            "-i",
            binding.container,
            "python",
            "-I",
            "-u",
            "-c",
            _BRIDGE,
            binding.epoch,
        ],
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
