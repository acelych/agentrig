"""Require production Python classes and Mermaid class models to match exactly."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
import re

import pytest


pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / "agentrig"
MODEL_ROOT = ROOT / "docs" / "mmds"
CLASS_DECLARATION = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.MULTILINE)


class ClassModelInventory:
    @staticmethod
    def sourceClasses() -> tuple[set[str], set[str]]:
        declarations = []
        for path in sorted(SOURCE_ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            declarations.extend(
                node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
            )
        counts = Counter(declarations)
        duplicates = {name for name, count in counts.items() if count > 1}
        return set(declarations), duplicates

    @staticmethod
    def modelClasses() -> tuple[set[str], set[str]]:
        declarations = []
        for path in sorted(MODEL_ROOT.rglob("*.mmd")):
            declarations.extend(
                CLASS_DECLARATION.findall(path.read_text(encoding="utf-8"))
            )
        counts = Counter(declarations)
        duplicates = {name for name, count in counts.items() if count > 1}
        return set(declarations), duplicates


def test_production_classes_match_class_models() -> None:
    (source, source_duplicates), (modeled, model_duplicates) = (
        ClassModelInventory.sourceClasses(),
        ClassModelInventory.modelClasses(),
    )
    code_only = sorted(source - modeled)
    model_only = sorted(modeled - source)
    assert not source_duplicates and not model_duplicates and not code_only and not model_only, (
        f"duplicate source classes: {sorted(source_duplicates)}\n"
        f"duplicate model classes: {sorted(model_duplicates)}\n"
        f"code classes missing from models: {code_only}\n"
        f"model classes missing from code: {model_only}"
    )
