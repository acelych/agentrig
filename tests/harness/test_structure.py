"""Harness contracts and upstream dependency boundaries."""

import ast
from importlib.util import resolve_name
from inspect import isabstract
from pathlib import Path
import subprocess
import sys

import pytest

from agentrig.harness.base import Harness, HarnessFactory, HarnessState, RequiredPath
from agentrig.harness.serializer import HarnessContext, HarnessSerializer


@pytest.mark.unit
def test_configuration_modules_are_split_by_responsibility():
    import importlib

    config = importlib.import_module("agentrig.utils.config")
    builder = importlib.import_module("agentrig.utils.configbuilder")
    assert config.AgentConfig is builder.AgentConfig
    assert builder.AgentConfigBuilder is not None
    for removed in ("agentrig.configuration", "agentrig.utils.configuration"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(removed)


@pytest.mark.unit
def test_abstract_contracts_and_factory_defaults():
    assert isabstract(Harness)
    assert Harness.__abstractmethods__ == {"_run"}
    assert isabstract(HarnessFactory)
    assert HarnessFactory.__abstractmethods__ == {"validate", "default", "createHarness"}
    assert isabstract(HarnessSerializer)
    assert HarnessSerializer.__abstractmethods__ == {"serialize", "deserialize", "tokenUsage"}
    assert issubclass(HarnessContext, object)
    assert HarnessFactory.getProvidedModelList() == ()
    assert HarnessFactory.getRequiredPaths({}, Path("/cache")) == ()
    assert HarnessFactory.getHarnessOptions() is None
    assert {state.name for state in HarnessState} == {"READY", "RUNNING", "CLOSING", "CLOSED", "FAULTED"}
    for name in ("prepare", "default", "listModels", "complete", "fail", "cancel", "runner", "context", "status", "text", "error", "artifacts"):
        assert not hasattr(Harness, name)
@pytest.mark.unit
def test_shared_posix_paths_resolve_links_and_include_system_dependencies(tmp_path):
    target_dir = tmp_path / "product"
    target_dir.mkdir()
    target = target_dir / "binary"
    target.touch()
    link = tmp_path / "link"
    link.symlink_to(target)
    paths = HarnessFactory.getPosixRuntimePaths(link)
    assert all(not item.writable and not item.owned for item in paths)
    assert {RequiredPath(link), RequiredPath(target)} <= set(paths)
    assert RequiredPath(target_dir) not in paths
    assert len(paths) == len(set(paths))
    assert RequiredPath(Path("/")) not in paths
    for name in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf"):
        if Path(name).exists():
            assert RequiredPath(Path(name)) in paths
    system_ca = Path("/etc/ssl/certs")
    if system_ca.exists():
        assert RequiredPath(system_ca) in paths


@pytest.mark.unit
def test_shared_posix_paths_ignore_host_tls_environment(tmp_path, monkeypatch):
    executable = tmp_path / "binary"
    executable.touch()
    contexts = tmp_path / "contexts"
    contexts.mkdir()
    certificate = contexts / "secret.pem"
    certificate.write_text("secret", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_DIR", str(contexts))
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    paths = HarnessFactory.getPosixRuntimePaths(executable)
    assert RequiredPath(contexts) not in paths
    assert RequiredPath(certificate) not in paths


@pytest.mark.unit
def test_native_uses_shared_posix_paths_and_python_resources(tmp_path):
    from agentrig.harness.native.runtime import NativeHarnessFactory
    paths = NativeHarnessFactory.getRequiredPaths({}, tmp_path)
    assert set(HarnessFactory.getPosixRuntimePaths(Path(sys.executable))) <= set(paths)
    assert any(item.path.name == "transport.py" and not item.writable for item in paths)
    assert len(paths) == len(set(paths))


@pytest.mark.unit
def test_required_path_validates_explicit_ownership(tmp_path):
    path = (tmp_path / "cache").absolute()
    assert RequiredPath(path, True, True).owned
    with pytest.raises(ValueError, match="writable absolute"):
        RequiredPath(Path("relative"), True, True)
    with pytest.raises(ValueError, match="writable absolute"):
        RequiredPath(path, False, True)


@pytest.mark.unit
def test_removed_configuration_entry_points_are_absent():
    import agentrig
    import agentrig.utils as utils
    from agentrig.utils.configbuilder import AgentConfigBuilder, HarnessConfigBuilder

    for removed in ("AgentConfigRequestError", "AgentConfigConflict"):
        assert removed not in agentrig.__all__
        assert not hasattr(agentrig, removed)
        assert removed not in utils.__all__
        assert not hasattr(utils, removed)
    assert not hasattr(HarnessConfigBuilder, "factory")
    assert not hasattr(AgentConfigBuilder, "revision")
    for name in ("loadContext", "saveContext", "listContexts"):
        assert not hasattr(agentrig.Agent, name)
    for name in ("save", "load", "listContexts"):
        assert hasattr(agentrig.AgentContext, name)
    for name in ("adapterDirectory", "directory", "contextDirectory", "publishedDocument",
                 "loadFrom", "createFrom", "updateFrom", "saveTo"):
        assert not hasattr(AgentConfigBuilder, name)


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


@pytest.mark.unit
def test_execution_facilities_do_not_import_entries_or_harness():
    package = Path(__file__).resolve().parents[2] / "agentrig"
    assert (package / "harness" / "entry" / "opencode" / "__init__.py").is_file()
    for file in (package / "exec").glob("*.py"):
        dependencies = set(module_imports(file, package))
        assert not any(name == "agentrig" or name == "agentrig.harness" or name.startswith("agentrig.harness.") for name in dependencies), file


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
