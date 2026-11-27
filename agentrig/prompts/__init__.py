"""Generic prompt resources owned by the agent package.

Only content that is independent of a downstream application belongs here.
Consumers may provide their own resource callbacks for business templates.
"""

from __future__ import annotations

from importlib.resources import files


class PromptError(RuntimeError):
    """A required package prompt resource or argument is invalid."""


def _read(relative: str) -> str:
    try:
        content = files(__name__).joinpath(relative).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise PromptError(f"Required prompt resource is unavailable: {relative}") from error
    if not content.strip():
        raise PromptError(f"Required prompt resource is empty: {relative}")
    return content


def referenceLocation(sourceReference: str, loadedRange: str = "none") -> str:
    """Render the location notice for a reference-only context source."""
    if not isinstance(sourceReference, str) or not sourceReference:
        raise PromptError("Reference source must be nonempty text")
    if not isinstance(loadedRange, str) or not loadedRange:
        raise PromptError("Reference range must be nonempty text")
    content = _read("reference-location.md")
    content = content.replace("{{sourceReference}}", sourceReference)
    content = content.replace("{{loadedRange}}", loadedRange)
    if "{{" in content:
        raise PromptError("Reference location resource has unresolved placeholders")
    return content.strip()
