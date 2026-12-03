"""Context persistence directory selection and validation."""
import re

import pytest

from agentrig import AgentContext, EnvConfigBuilder, Prompt

pytestmark = pytest.mark.integration


def test_context_identity_and_revision_are_generated_fields():
    context = AgentContext()
    assert re.fullmatch(r"\d{13}-[0-9a-f]{6}", context.id)
    assert context.revision == 0
    with pytest.raises(TypeError):
        AgentContext(id="replacement")
    with pytest.raises(TypeError):
        AgentContext(revision=1)
    assert not hasattr(context, "setRevision")


def test_default_and_explicit_context_directories(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    context = AgentContext(turns=[Prompt("hello")])
    assert AgentContext.defaultDirectory() == home / "contexts"
    context.save()
    assert AgentContext.listContexts() == [context.id]
    assert AgentContext.load(context.id).turns[0].content == "hello"
    explicit = tmp_path / "other"
    other = AgentContext()
    other.save(explicit)
    assert AgentContext.listContexts(str(explicit)) == [other.id]
    assert AgentContext.load(other.id, explicit).id == other.id
    with pytest.raises(TypeError):
        AgentContext.listContexts(123)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", 123)
    with pytest.raises(TypeError):
        AgentContext.defaultDirectory()


def test_revision_conflict_preserves_repository(tmp_path):
    directory = tmp_path / "contexts"
    assert AgentContext.listContexts(directory) == []
    context = AgentContext(turns=[Prompt("saved")])
    context.save(directory)
    assert context.revision == 1
    stale = AgentContext.load(context.id, directory)
    assert stale.revision == 1
    context.save(directory)
    assert context.revision == 2
    path = directory / (context.id + ".json")
    previous = path.read_bytes()
    with pytest.raises(ValueError, match="revision"):
        stale.save(directory)
    assert path.read_bytes() == previous
    assert AgentContext.listContexts(directory) == [context.id]
    assert AgentContext.load(context.id, directory).turns[0].content == "saved"
    for invalid in (123,):
        with pytest.raises(TypeError):
            context.save(invalid)
    for invalid in ("", "   ", path):
        with pytest.raises(ValueError):
            context.save(invalid)
        with pytest.raises(ValueError):
            AgentContext.listContexts(invalid)
