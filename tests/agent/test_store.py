"""Static configuration publication integration."""
import json
import stat

import pytest

from agentrig import AgentConfigBuilder, AgentConfigConflict

pytestmark = pytest.mark.integration


def test_create_load_update_and_revision_conflict(tmp_path):
    sections = {"provider_config": {}}
    created = AgentConfigBuilder.createFrom(tmp_path, sections)
    path = tmp_path / "config.json"
    assert created.revision == 0
    assert json.loads(path.read_text()) == {**sections, "revision": 0}
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert AgentConfigBuilder.loadFrom(tmp_path).revision == 0
    updated = AgentConfigBuilder.updateFrom(tmp_path, sections, expectedRevision=0)
    assert updated.revision == 1
    with pytest.raises(AgentConfigConflict):
        AgentConfigBuilder.updateFrom(tmp_path, sections, expectedRevision=0)
