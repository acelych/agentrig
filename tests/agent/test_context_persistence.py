"""Context persistence directory selection and validation."""
import pytest

from agentrig import AgentContext, EnvConfigBuilder, Prompt

pytestmark = pytest.mark.integration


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
