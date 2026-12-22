"""Harness contracts and upstream dependency boundaries."""

import ast
from importlib.util import resolve_name
from inspect import isabstract
from pathlib import Path
import subprocess
import sys

import pytest

from agentrig.harness.base import Harness, HarnessFactory, HarnessState
from agentrig.harness.serializer import HarnessSerializer


@pytest.mark.unit
def test_configuration_modules_are_split_by_responsibility():
    import importlib

    config = importlib.import_module("agentrig.utils.config")
    builder = importlib.import_module("agentrig.utils.configbuilder")
    assert config.AgentConfig is builder.AgentConfig
    for removed in ("agentrig.configuration", "agentrig.utils.configuration"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(removed)


@pytest.mark.unit
def test_abstract_contracts_and_factory_defaults():
    assert isabstract(Harness)
    assert Harness.__abstractmethods__ == {"run"}
    assert isabstract(HarnessFactory)
    assert HarnessFactory.__abstractmethods__ == {"canCfgBuilderWorks", "setCfgBuilderOptions", "getHarness"}
    assert isabstract(HarnessSerializer)
    assert HarnessSerializer.__abstractmethods__ == {"serialize", "deserialize"}
    assert not hasattr(HarnessFactory, "getPosixRuntimePaths")
    assert HarnessFactory.getProvidedModelList() == ()
    assert HarnessFactory.getRequiredPaths({}, Path("/cache")) == ()
    assert HarnessFactory.getOwnedPaths({}, Path("/cache")) == ()
    assert {state.name for state in HarnessState} == {"READY", "RUNNING", "CLOSING", "CLOSED", "FAULTED"}


@pytest.mark.unit
def test_execution_build_command_mounts_posix_runtime_deps_and_ignores_host_tls(tmp_path, monkeypatch):
    import shutil
    from agentrig.exec import Execution
    from agentrig.utils.config import AgentConfig, EnvConfig, HarnessConfig, ProviderConfig
    from agentrig.utils.configbuilder import AgentConfigBuilder

    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/bwrap")
    target_dir = tmp_path / "product"
    target_dir.mkdir()
    target = target_dir / "binary"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(target)
    contexts = tmp_path / "contexts"
    contexts.mkdir()
    certificate = contexts / "secret.pem"
    certificate.write_text("secret", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_DIR", str(contexts))
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = EnvConfig(
        workspace=workspace,
        paths=((link, False),),
        mode="sandbox",
        home=tmp_path / "home",
        home_contexts=tmp_path / "home" / "contexts",
        home_cache=tmp_path / "home" / "cache",
    )
    cfg = AgentConfig(
        harness=HarnessConfig("native"),
        provider=ProviderConfig(),
        env=env,
        builder=AgentConfigBuilder(),
    )
    execution = Execution(cfg)
    try:
        command = execution.buildCommand([str(link)], workspace, env.paths)
        ro_binds = [Path(command[i + 1]) for i, tok in enumerate(command) if tok == "--ro-bind"]
        rw_binds = [Path(command[i + 1]) for i, tok in enumerate(command) if tok == "--bind"]
        assert {link, target} <= set(ro_binds)
        assert target_dir not in ro_binds
        assert contexts not in ro_binds
        assert certificate not in ro_binds
        assert len(ro_binds) == len(set(ro_binds))
        assert Path("/") not in ro_binds
        assert workspace in rw_binds
        assert workspace not in ro_binds
        for name in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf"):
            if Path(name).exists():
                assert Path(name) in ro_binds
        system_ca = Path("/etc/ssl/certs")
        if system_ca.exists():
            assert system_ca in ro_binds
    finally:
        execution.close()
        cfg.close()


@pytest.mark.unit
def test_removed_configuration_entry_points_are_absent():
    import agentrig
    import agentrig.harness as harness
    import agentrig.utils as utils

    assert "RequiredPath" not in harness.__all__
    assert not hasattr(harness, "RequiredPath")
    for removed in ("AgentConfigRequestError", "AgentConfigConflict"):
        assert removed not in agentrig.__all__
        assert not hasattr(agentrig, removed)
        assert removed not in utils.__all__
        assert not hasattr(utils, removed)


def module_imports(path, root):
    relative = path.relative_to(root).with_suffix("")
    package = ".".join(("agentrig", *relative.parts[:-1]))
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = "." * node.level + (node.module or "")
            yield resolve_name(name, package) if node.level else name


@pytest.mark.unit
def test_upstream_dependencies_and_construction_boundary():
    root = Path(__file__).resolve().parents[2] / "agentrig"
    for file in root.rglob("*.py"):
        dependencies = set(module_imports(file, root))
        assert not any(name == "kplibr" or name.startswith("kplibr.") for name in dependencies), file
        assert not any(name == "libview" or name.startswith("libview.") for name in dependencies), file
        if file.is_relative_to(root / "harness"):
            assert not any(name == "agentrig" or name == "agentrig.agent" or name.startswith("agentrig.agent.") for name in dependencies), file
        if file.is_relative_to(root / "exec"):
            assert not any(name == "agentrig" or name == "agentrig.harness" or name.startswith("agentrig.harness.") for name in dependencies), file
    dependencies = set(module_imports(root / "agent.py", root))
    assert any(name == "agentrig.utils.configbuilder" or name.startswith("agentrig.utils.configbuilder.") for name in dependencies)
    assert not any(name.startswith("agentrig.harness.entry") for name in dependencies)


@pytest.mark.integration
def test_public_import_is_independent_of_downstream_and_products(tmp_path):
    root = Path(__file__).resolve().parents[2]
    code = '''
import importlib.abc
import sys
class NoApplication(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "kplibr" or fullname.startswith("kplibr."):
            raise ImportError("Upstream must not load the application")
        if fullname == "libview" or fullname.startswith("libview."):
            raise ImportError("Upstream must not load the application")
sys.meta_path.insert(0, NoApplication())
sys.path.insert(0, sys.argv[1])
import agentrig
for name in agentrig.__all__:
    getattr(agentrig, name)
assert "agentrig.harness.entry" not in sys.modules
assert not any(name == "kplibr" or name.startswith("kplibr.") for name in sys.modules)
assert not any(name == "libview" or name.startswith("libview.") for name in sys.modules)
assert "RunEnvironment" not in agentrig.__all__
'''
    result = subprocess.run([sys.executable, "-I", "-c", code, str(root)], cwd=tmp_path,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
