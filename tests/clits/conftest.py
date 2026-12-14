from contextlib import contextmanager
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import pytest

from agentrig import AgentConfig, AgentConfigBuilder, EnvConfigBuilder
from agentrig.utils import EnvConfig, HarnessConfig, ProviderConfig


@pytest.fixture
def short_socket_dir():
    # pytest's descriptive temporary paths can exceed the AF_UNIX byte limit.
    with TemporaryDirectory(prefix="arig-", dir="/tmp") as directory:
        yield Path(directory)


@pytest.fixture
def cli_home(monkeypatch, short_socket_dir):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", short_socket_dir)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", short_socket_dir / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", short_socket_dir / "cache")
    return short_socket_dir


@pytest.fixture
def block_socket_unlink(monkeypatch):
    @contextmanager
    def block(target):
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path == target:
                raise PermissionError("test-unlink-fault")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", fail)
            yield

    return block


@pytest.fixture
def fail_service_accept(monkeypatch):
    def trigger(target, record):
        accept = socket.socket.accept

        def fail(listener):
            if listener.family == socket.AF_UNIX and listener.getsockname() == str(target):
                raise OSError("test-accept-fault")
            return accept(listener)

        with monkeypatch.context() as fault, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            fault.setattr(socket.socket, "accept", fail)
            client.settimeout(3)
            client.connect(str(target))
            # Wait until the accept fault has been handled before racing it with stop().
            deadline = monotonic() + 3
            while not any("test-accept-fault" in error for error in record.errors):
                assert monotonic() < deadline, record.errors
                sleep(0.01)

    return trigger


@pytest.fixture
def cli_cfg(tmp_path):
    home = tmp_path / "home"
    builder = AgentConfigBuilder().env.workspace(tmp_path).harness.name("native")
    with AgentConfig(
        harness=HarnessConfig("native"),
        provider=ProviderConfig(),
        env=EnvConfig(workspace=tmp_path, home=home, home_contexts=home / "contexts", home_cache=home / "cache"),
        builder=builder,
    ) as cfg:
        yield cfg
