"""Context persistence directory selection and validation."""
import re
import stat

import pytest

from agentrig import AgentContext, Answer, Compaction, EnvConfigBuilder, Json, Prompt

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
    assert stat.S_IMODE(explicit.stat().st_mode) == 0o700
    assert stat.S_IMODE((explicit / f"{other.id}.json").stat().st_mode) == 0o600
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
    with pytest.raises(ValueError):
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


def test_failed_context_write_does_not_advance_revision(tmp_path, monkeypatch):
    context = AgentContext(turns=[Prompt("saved")])
    context.save(tmp_path)
    context.turns.append(Prompt("pending"))

    def fail(path, document):
        raise OSError("write failed")

    with monkeypatch.context() as patch:
        patch.setattr(Json, "writeFile", staticmethod(fail))
        with pytest.raises(OSError):
            context.save(tmp_path)
    assert context.revision == 1
    assert [turn.content for turn in AgentContext.load(context.id, tmp_path).turns] == ["saved"]
    context.save(tmp_path)
    assert context.revision == 2


def test_compaction_history_survives_save_load_and_fork(tmp_path):
    target = Prompt("start")
    tail = Answer("keep this reply")
    first = Compaction("first summary", target.id, "continue")
    second = Compaction("next summary", first.id)
    context = AgentContext(turns=[target, tail, first, second])
    context.save(tmp_path)

    loaded = AgentContext.load(context.id, tmp_path)
    assert loaded.toJson() == context.toJson()
    forked = loaded.fork()
    assert forked.id != loaded.id
    assert [turn.id for turn in forked.turns] == [target.id, tail.id, first.id, second.id]
    forked_first, forked_second = forked.turns[2:]
    assert isinstance(forked_first, Compaction) and isinstance(forked_second, Compaction)
    assert (forked_first.replaces_through, forked_first.continuation) == (target.id, "continue")
    assert forked_second.replaces_through == first.id

    forked_first.content = "branch summary"
    forked.save(tmp_path)
    assert AgentContext.load(forked.id, tmp_path).turns[2].content == "branch summary"
    loaded.turns.remove(loaded.turns[0])
    with pytest.raises(ValueError):
        loaded.save(tmp_path)
    assert AgentContext.load(context.id, tmp_path).toJson() == context.toJson()
