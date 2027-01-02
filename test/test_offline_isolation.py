"""The offline test entry point's protection, exercised from inside it.

``scripts/offline-test`` is the one local and CI entry point: a Linux bubblewrap
sandbox with its own network namespace, temporary HOME and cleared environment.
These tests prove that isolation is real: an external address, a DNS lookup, a
listener on the host's loopback, a child process connection and the real home all
fail. The tool-missing case runs anywhere and must exit non-zero.

The isolation assertions are skipped only when the file is run outside the entry
point (a bare pytest run); CI runs this file through ``scripts/offline-test`` in
the Static Ratchet Gate job.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "offline-test"

_ISOLATED = (
    os.environ.get("KIROCREW_OFFLINE_ISOLATED") == "1" or os.environ.get("OFFLINE_TEST") == "1"
)
requires_isolation = pytest.mark.skipif(
    not _ISOLATED, reason="run through scripts/offline-test to exercise isolation"
)

#: A documentation-only external address (RFC 5737); never a production host.
_EXTERNAL_ADDRESS = ("192.0.2.1", 80)


def _connect(address: tuple[str, int]) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(5)
        sock.connect(address)
    finally:
        sock.close()


@requires_isolation
def test_entrypoint_sets_strict_mode_and_a_clean_environment() -> None:
    assert os.environ["KIROCREW_NET_STRICT"] == "1"
    assert os.environ["OFFLINE_TEST"] == "1"


def test_provider_and_slack_tokens_are_cleared_at_test_start() -> None:
    for key in os.environ:
        assert not key.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_")), key
        assert not (key.startswith("SLACK_") and key.endswith("_TOKEN")), key


@requires_isolation
@pytest.mark.real_network
def test_external_ip_connection_fails() -> None:
    with pytest.raises(OSError):
        _connect(_EXTERNAL_ADDRESS)


@requires_isolation
@pytest.mark.real_network
def test_dns_lookup_fails() -> None:
    with pytest.raises(OSError):
        socket.getaddrinfo("example.com", 443)


@requires_isolation
def test_a_listener_on_the_hosts_loopback_is_unreachable() -> None:
    port = os.environ.get("KIROCREW_OFFLINE_HOST_PORT")
    if not port:
        pytest.skip("host probe port is supplied by a top-level scripts/offline-test run")
    with pytest.raises(OSError):
        _connect(("127.0.0.1", int(port)))


@requires_isolation
def test_a_subprocess_cannot_reach_an_external_address() -> None:
    probe = (
        "import socket, sys\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.settimeout(5)\n"
        "try:\n"
        f"    sock.connect({_EXTERNAL_ADDRESS!r})\n"
        "except OSError:\n"
        "    sys.exit(17)\n"
        "sys.exit(0)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 17, proc.stdout + proc.stderr


@requires_isolation
def test_the_real_home_and_host_sockets_are_hidden() -> None:
    home = Path.home()
    marker = os.environ.get("KIROCREW_OFFLINE_HIDDEN_HOME_FILE")
    if marker:
        assert not (home / marker).exists(), "the real home is visible inside the sandbox"
    for leaf in (".kiro", ".claude", ".codex", ".kompany", ".config/gh"):
        assert not (home / leaf).exists(), leaf
    assert not Path("/run/docker.sock").exists()
    assert not Path("/dev/docker.sock").exists()


def test_missing_bwrap_exits_non_zero(tmp_path) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    proc = subprocess.run(
        ["/bin/bash", str(_SCRIPT), "--", "/bin/true"],
        env={"PATH": str(empty_bin), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0
    assert "bwrap" in proc.stderr


def test_the_entrypoint_script_is_executable() -> None:
    assert _SCRIPT.is_file()
    assert os.access(_SCRIPT, os.X_OK)
