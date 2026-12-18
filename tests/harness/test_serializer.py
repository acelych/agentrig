"""Shared file and skill projections used by product serializers."""

from base64 import b64decode
from pathlib import Path

import pytest

from agentrig import File
from agentrig.harness.serializer import HarnessSerializer


pytestmark = pytest.mark.unit


def test_read_file_returns_workspace_text_and_rejects_non_text(tmp_path):
    text = tmp_path / "source.txt"
    text.write_text("文本\n", encoding="utf-8")
    assert HarnessSerializer._readFile(Path("source.txt"), tmp_path) == "文本\n"
    assert HarnessSerializer._readFile(text, tmp_path / "unused") == "文本\n"
    (tmp_path / "binary").write_bytes(b"\xff")
    for filename, error in (("missing", "regular file"), ("binary", "Unknown context file format")):
        with pytest.raises(ValueError, match=error):
            HarnessSerializer._readFile(Path(filename), tmp_path)


def test_file_projection_uses_current_content_and_preserves_text(tmp_path):
    path = tmp_path / "material.png"
    text = "data:text/plain;base64,SGVsbG8=\r\n"
    path.write_bytes(text.encode())
    assert HarnessSerializer._readFile(path, tmp_path / "unused") == text
    with pytest.raises(TypeError, match="must be a Path"):
        HarnessSerializer._readFile(File(path), tmp_path)

    pdf = b"%PDF-1.4\nstartxref\n0\n%%EOF\n"
    path.write_bytes(pdf)
    url = HarnessSerializer._readFile(Path(path.name), tmp_path)
    header, encoded = url.split(",", 1)
    assert header == "data:application/pdf;base64"
    assert b64decode(encoded, validate=True) == pdf

    path.write_text(url, encoding="utf-8")
    with pytest.raises(ValueError, match="reserved media data URL header"):
        HarnessSerializer._readFile(path, tmp_path)


def test_resolve_skills_sorts_sets_and_preserves_explicit_order(tmp_path):
    (tmp_path / "guide").mkdir()
    skills = {"z": ("location", Path("guide")), "a": ("inline", "body")}
    expected = [{"name": "a", "cue": "inline", "content": "body"},
                {"name": "z", "cue": "location", "path": str(tmp_path / "guide")}]
    assert HarnessSerializer._resolveSkills(skills, tmp_path, {"z", "a"}) == expected
    assert HarnessSerializer._resolveSkills(skills, tmp_path, ["z", "a"]) == expected[::-1]
    with pytest.raises(ValueError, match="Unregistered skill"):
        HarnessSerializer._resolveSkills(skills, tmp_path, {"missing"})
