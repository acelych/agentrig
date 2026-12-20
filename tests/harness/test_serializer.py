"""Shared file and skill projections used by product serializers."""

from base64 import b64decode
from pathlib import Path

import pytest

from agentrig import File
from agentrig.harness.serializer import HarnessSerializer


pytestmark = pytest.mark.unit


def test_file_reads_text_and_rejects_non_text(tmp_path):
    text = tmp_path / "source.txt"
    text.write_text("文本\n", encoding="utf-8")
    file = File(text)
    assert file.read() == ("文本\n", "text/plain")
    (tmp_path / "binary").write_bytes(b"\xff")
    for filename, error in (("binary", "Unknown context file format"),):
        with pytest.raises(ValueError, match=error):
            File(tmp_path / filename).read()


def test_file_projection_uses_current_content_and_preserves_text(tmp_path):
    path = tmp_path / "material.png"
    text = "data:text/plain;base64,SGVsbG8=\r\n"
    path.write_bytes(text.encode())
    assert File(path).read() == (text, "text/plain")

    pdf = b"%PDF-1.4\nstartxref\n0\n%%EOF\n"
    path.write_bytes(pdf)
    url = File(path).toDataUrl()
    header, encoded = url.split(",", 1)
    assert header == "data:application/pdf;base64"
    assert b64decode(encoded, validate=True) == pdf

    path.write_text(url, encoding="utf-8")
    with pytest.raises(ValueError, match="reserved media data URL header"):
        File(path).read()


def test_file_base64_and_data_url_follow_current_contents(tmp_path):
    path = tmp_path / "image.png"
    data = b"\x89PNG\r\n\x1a\n"
    path.write_bytes(data)
    file = File(path)
    assert file.toBase64() == "iVBORw0KGgo="
    with pytest.raises(ValueError, match="Damaged image/png"):
        file.toDataUrl()
    path.unlink()
    with pytest.raises(ValueError, match="missing or not a regular file"):
        file.toBase64()


def test_file_data_url_reads_one_byte_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "document.pdf"
    path.write_bytes(b"%PDF-1.4\nstartxref\n0\n%%EOF\n")
    reads = []
    original = Path.read_bytes

    def read_bytes(current):
        reads.append(current)
        return original(current)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert File(path).toDataUrl().startswith("data:application/pdf;base64,")
    assert reads == [path]


def test_resolve_skills_sorts_sets_and_preserves_explicit_order(tmp_path):
    (tmp_path / "guide").mkdir()
    skills = {"z": ("location", Path("guide")), "a": ("inline", "body")}
    expected = [{"name": "a", "cue": "inline", "content": "body"},
                {"name": "z", "cue": "location", "path": str(tmp_path / "guide")}]
    assert HarnessSerializer._resolveSkills(skills, tmp_path, {"z", "a"}) == expected
    assert HarnessSerializer._resolveSkills(skills, tmp_path, ["z", "a"]) == expected[::-1]
    with pytest.raises(ValueError, match="Unregistered skill"):
        HarnessSerializer._resolveSkills(skills, tmp_path, {"missing"})
