"""Require production Python classes and Mermaid class models to match strictly and bidirectionally."""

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
CLASS_BLOCK_START = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{")
METHOD_LINE = re.compile(r"^([+#-])\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")
FIELD_LINE = re.compile(r"^([+#-])?\s*([A-Za-z_][A-Za-z0-9_]*)\b")
ENUM_VALUE_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([+-]?\d+)\s*$")
CONSTRUCTOR_DUNDERS = frozenset({"__init__", "__post_init__"})


class ClassModelInventory:
    @staticmethod
    def _collectAttrAssignments(fn: ast.FunctionDef | ast.AsyncFunctionDef, receiver_names: set[str]) -> set[str]:
        attrs: set[str] = set()

        def visitTarget(target: ast.AST) -> None:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id in receiver_names
            ):
                attrs.add(target.attr)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    visitTarget(element)

        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    visitTarget(target)
            elif isinstance(node, ast.AnnAssign):
                visitTarget(node.target)
        return attrs

    @staticmethod
    def _objectNewReceivers(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        receivers: set[str] = set()
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and isinstance(node.value.func.value, ast.Name)
                and node.value.func.value.id == "object"
                and node.value.func.attr == "__new__"
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        receivers.add(target.id)
        return receivers

    @staticmethod
    def _isProperty(item: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(
            (isinstance(dec, ast.Name) and dec.id == "property")
            or (isinstance(dec, ast.Attribute) and dec.attr == "property")
            for dec in item.decorator_list
        )

    @classmethod
    def sourceInventory(cls, source_root: Path = SOURCE_ROOT) -> tuple[dict[str, dict[str, set[str]]], set[str]]:
        declarations: list[str] = []
        inventory: dict[str, dict[str, set[str]]] = {}
        for path in sorted(source_root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                declarations.append(node.name)
                bases: set[str] = set()
                for base in node.bases:
                    if isinstance(base, ast.Name):
                        bases.add(base.id)
                    elif isinstance(base, ast.Attribute):
                        bases.add(base.attr)
                pub_fields: set[str] = set()
                nonpub_fields: set[str] = set()
                pub_methods: set[str] = set()
                nonpub_methods: set[str] = set()
                enum_values: set[str] = set()
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        name = item.name
                        if name == "__init__":
                            for attr in cls._collectAttrAssignments(item, {"self"}):
                                (nonpub_fields if attr.startswith("_") else pub_fields).add(attr)
                        elif name == "__post_init__":
                            continue
                        elif cls._isProperty(item):
                            (nonpub_fields if name.startswith("_") else pub_fields).add(name)
                        else:
                            new_receivers = cls._objectNewReceivers(item)
                            if new_receivers:
                                for attr in cls._collectAttrAssignments(item, new_receivers):
                                    (nonpub_fields if attr.startswith("_") else pub_fields).add(attr)
                            if name.startswith("__") and name.endswith("__"):
                                if name not in CONSTRUCTOR_DUNDERS:
                                    pub_methods.add(name)
                            elif name.startswith("_"):
                                nonpub_methods.add(name)
                            else:
                                pub_methods.add(name)
                    elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        attr = item.target.id
                        (nonpub_fields if attr.startswith("_") else pub_fields).add(attr)
                    elif isinstance(item, ast.Assign):
                        for target in item.targets:
                            if isinstance(target, ast.Name):
                                attr = target.id
                                (nonpub_fields if attr.startswith("_") else pub_fields).add(attr)
                                if bases & {"Enum", "IntEnum"}:
                                    try:
                                        value = ast.literal_eval(item.value)
                                    except (ValueError, TypeError):
                                        continue
                                    if type(value) is int:
                                        enum_values.add(f"{attr}={value}")
                inventory[node.name] = {
                    "bases": bases,
                    "pub_fields": pub_fields,
                    "nonpub_fields": nonpub_fields,
                    "pub_methods": pub_methods,
                    "nonpub_methods": nonpub_methods,
                    "enum_values": enum_values,
                }
        counts = Counter(declarations)
        duplicates = {name for name, count in counts.items() if count > 1}
        return inventory, duplicates

    @staticmethod
    def modelInventory(model_root: Path = MODEL_ROOT) -> tuple[dict[str, dict[str, set[str]]], set[str]]:
        declarations: list[str] = []
        inventory: dict[str, dict[str, set[str]]] = {}
        for path in sorted(model_root.rglob("*.mmd")):
            text = path.read_text(encoding="utf-8")
            for match in CLASS_DECLARATION.finditer(text):
                name = match.group(1)
                declarations.append(name)
                inventory.setdefault(
                    name,
                    {
                        "pub_fields": set(),
                        "nonpub_fields": set(),
                        "pub_methods": set(),
                        "nonpub_methods": set(),
                        "enum_values": set(),
                    },
                )
            lines = text.splitlines()
            index = 0
            while index < len(lines):
                start = CLASS_BLOCK_START.match(lines[index])
                if start is None:
                    index += 1
                    continue
                class_name = start.group(1)
                entry = inventory[class_name]
                index += 1
                is_enum = False
                while index < len(lines) and not re.match(r"^\s*\}", lines[index]):
                    line = lines[index].strip()
                    index += 1
                    if line == "<<enumeration>>":
                        is_enum = True
                    if not line or line.startswith("<<"):
                        continue
                    if is_enum and (enum_match := ENUM_VALUE_LINE.fullmatch(line)):
                        member, value = enum_match.groups()
                        entry["enum_values"].add(f"{member}={int(value)}")
                    method_match = METHOD_LINE.match(line)
                    if method_match:
                        vis, member = method_match.group(1), method_match.group(2)
                        if member != class_name:
                            (entry["pub_methods"] if vis == "+" else entry["nonpub_methods"]).add(member)
                        continue
                    field_match = FIELD_LINE.match(line)
                    if field_match:
                        vis, member = field_match.group(1), field_match.group(2)
                        (entry["pub_fields"] if vis in ("+", None) else entry["nonpub_fields"]).add(member)
        counts = Counter(declarations)
        duplicates = {name for name, count in counts.items() if count > 1}
        return inventory, duplicates

    @classmethod
    def inheritedMembers(
        cls,
        class_name: str,
        key: str,
        source: dict[str, dict[str, set[str]]],
        target: dict[str, dict[str, set[str]]],
    ) -> set[str]:
        result = set(target.get(class_name, {}).get(key, set()))
        for base in source.get(class_name, {}).get("bases", set()):
            if base in target:
                result |= cls.inheritedMembers(base, key, source, target)
        return result

    @classmethod
    def memberMismatches(
        cls,
        source: dict[str, dict[str, set[str]]],
        modeled: dict[str, dict[str, set[str]]],
    ) -> list[str]:
        mismatches: list[str] = []
        for class_name in sorted(set(source) & set(modeled)):
            src = source[class_name]
            mmd = modeled[class_name]

            inherited_mmd_fields = cls.inheritedMembers(class_name, "pub_fields", source, modeled)
            inherited_mmd_methods = cls.inheritedMembers(class_name, "pub_methods", source, modeled)
            inherited_mmd_nonpub_fields = cls.inheritedMembers(class_name, "nonpub_fields", source, modeled)
            inherited_mmd_nonpub_methods = cls.inheritedMembers(class_name, "nonpub_methods", source, modeled)

            inherited_src_fields = cls.inheritedMembers(class_name, "pub_fields", source, source)
            inherited_src_methods = cls.inheritedMembers(class_name, "pub_methods", source, source)
            inherited_src_nonpub_fields = cls.inheritedMembers(class_name, "nonpub_fields", source, source)
            inherited_src_nonpub_methods = cls.inheritedMembers(class_name, "nonpub_methods", source, source)

            pub_fields_missing_in_model = sorted(src["pub_fields"] - inherited_mmd_fields)
            pub_fields_missing_in_code = sorted(mmd["pub_fields"] - inherited_src_fields)
            pub_methods_missing_in_model = sorted(src["pub_methods"] - inherited_mmd_methods)
            pub_methods_missing_in_code = sorted(mmd["pub_methods"] - inherited_src_methods)
            nonpub_fields_missing_in_model = sorted(src["nonpub_fields"] - inherited_mmd_nonpub_fields)
            nonpub_fields_missing_in_code = sorted(mmd["nonpub_fields"] - inherited_src_nonpub_fields)
            nonpub_methods_missing_in_model = sorted(src["nonpub_methods"] - inherited_mmd_nonpub_methods)
            nonpub_methods_missing_in_code = sorted(mmd["nonpub_methods"] - inherited_src_nonpub_methods)

            parts = []
            for label, values in (
                ("pub_fields_missing_in_model", pub_fields_missing_in_model),
                ("pub_fields_missing_in_code", pub_fields_missing_in_code),
                ("pub_methods_missing_in_model", pub_methods_missing_in_model),
                ("pub_methods_missing_in_code", pub_methods_missing_in_code),
                ("nonpub_fields_missing_in_model", nonpub_fields_missing_in_model),
                ("nonpub_fields_missing_in_code", nonpub_fields_missing_in_code),
                ("nonpub_methods_missing_in_model", nonpub_methods_missing_in_model),
                ("nonpub_methods_missing_in_code", nonpub_methods_missing_in_code),
                ("enum_values_missing_in_model", sorted(src["enum_values"] - mmd["enum_values"])),
                ("enum_values_missing_in_code", sorted(mmd["enum_values"] - src["enum_values"])),
            ):
                if values:
                    parts.append(f"{label}={values}")
            if parts:
                mismatches.append(f"{class_name}: " + ", ".join(parts))
        return mismatches


def test_production_classes_match_class_models() -> None:
    (source, source_duplicates), (modeled, model_duplicates) = (
        ClassModelInventory.sourceInventory(),
        ClassModelInventory.modelInventory(),
    )
    code_only = sorted(set(source) - set(modeled))
    model_only = sorted(set(modeled) - set(source))
    assert not source_duplicates and not model_duplicates and not code_only and not model_only, (
        f"duplicate source classes: {sorted(source_duplicates)}\n"
        f"duplicate model classes: {sorted(model_duplicates)}\n"
        f"code classes missing from models: {code_only}\n"
        f"model classes missing from code: {model_only}"
    )


def test_class_fields_and_methods_match_class_models() -> None:
    (source, _), (modeled, _) = (
        ClassModelInventory.sourceInventory(),
        ClassModelInventory.modelInventory(),
    )
    mismatches = ClassModelInventory.memberMismatches(source, modeled)
    assert not mismatches, "Class member parity mismatches:\n" + "\n".join(mismatches)


def test_all_fields_and_methods_are_bidirectionally_checked(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    mmd_dir = tmp_path / "mmd"
    src_dir.mkdir()
    mmd_dir.mkdir()
    (src_dir / "sample.py").write_text(
        "class Sample:\n"
        "    _CONST = 1\n"
        "    def __init__(self):\n"
        "        self._cfg = None\n"
        "        self._modeled = True\n"
        "    @property\n"
        "    def cfg(self):\n"
        "        return self._cfg\n"
        "    def __eq__(self, other):\n"
        "        return self is other\n"
        "    def _hiddenHelper(self):\n"
        "        return None\n",
        encoding="utf-8",
    )
    (mmd_dir / "model.mmd").write_text(
        "classDiagram\n"
        "    class Sample {\n"
        "        +cfg : Object\n"
        "        -_modeled : bool\n"
        "        -_ghost_field : bool\n"
        "        -_ghostMethod()\n"
        "    }\n",
        encoding="utf-8",
    )
    (source, _), (modeled, _) = (
        ClassModelInventory.sourceInventory(src_dir),
        ClassModelInventory.modelInventory(mmd_dir),
    )
    mismatches = ClassModelInventory.memberMismatches(source, modeled)
    assert len(mismatches) == 1
    report = mismatches[0]
    assert "pub_methods_missing_in_model=['__eq__']" in report
    assert "nonpub_fields_missing_in_model=['_CONST', '_cfg']" in report
    assert "nonpub_fields_missing_in_code=['_ghost_field']" in report
    assert "nonpub_methods_missing_in_model=['_hiddenHelper']" in report
    assert "nonpub_methods_missing_in_code=['_ghostMethod']" in report
