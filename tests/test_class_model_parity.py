"""Require production Python classes and Mermaid class models to match in classes, fields, and methods."""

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
PROTOCOL_DUNDERS = frozenset({"__enter__", "__exit__", "__copy__", "__deepcopy__"})


class ClassModelInventory:
    @staticmethod
    def _collectSelfAttrs(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        attrs: set[str] = set()

        def visitTarget(target: ast.AST) -> None:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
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
    def _isProperty(item: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(
            (isinstance(dec, ast.Name) and dec.id == "property")
            or (isinstance(dec, ast.Attribute) and dec.attr == "property")
            for dec in item.decorator_list
        )

    @staticmethod
    def _propertyBackingAttr(item: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
        body = list(item.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        if (
            len(body) == 1
            and isinstance(body[0], ast.Return)
            and isinstance(body[0].value, ast.Attribute)
            and isinstance(body[0].value.value, ast.Name)
            and body[0].value.value.id == "self"
            and body[0].value.attr.startswith("_")
        ):
            return body[0].value.attr
        return None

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
                priv_inst_fields: set[str] = set()
                property_backing_slots: set[str] = set()
                pub_methods: set[str] = set()
                nonpub_methods: set[str] = set()
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        name = item.name
                        if name == "__init__":
                            for attr in cls._collectSelfAttrs(item):
                                if attr.startswith("_"):
                                    nonpub_fields.add(attr)
                                    if not (attr.startswith("__") and attr.endswith("__")):
                                        priv_inst_fields.add(attr)
                                else:
                                    pub_fields.add(attr)
                        elif cls._isProperty(item):
                            if name.startswith("_"):
                                nonpub_fields.add(name)
                            else:
                                pub_fields.add(name)
                                property_backing_slots.add(f"_{name}")
                                backing = cls._propertyBackingAttr(item)
                                if backing is not None:
                                    property_backing_slots.add(backing)
                        elif name.startswith("__") and name.endswith("__"):
                            if name in PROTOCOL_DUNDERS:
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
                inventory[node.name] = {
                    "bases": bases,
                    "pub_fields": pub_fields,
                    "nonpub_fields": nonpub_fields,
                    "priv_inst_fields": priv_inst_fields,
                    "property_backing_slots": property_backing_slots,
                    "pub_methods": pub_methods,
                    "nonpub_methods": nonpub_methods,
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
                while index < len(lines) and not re.match(r"^\s*\}", lines[index]):
                    line = lines[index].strip()
                    index += 1
                    if not line or line.startswith("<<"):
                        continue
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
            inherited_src_fields = cls.inheritedMembers(class_name, "pub_fields", source, source)
            inherited_src_methods = cls.inheritedMembers(class_name, "pub_methods", source, source)
            inherited_src_nonpub_fields = cls.inheritedMembers(class_name, "nonpub_fields", source, source)
            inherited_src_nonpub_methods = cls.inheritedMembers(class_name, "nonpub_methods", source, source)
            inherited_backing_slots = cls.inheritedMembers(class_name, "property_backing_slots", source, source)

            independent_priv_inst_fields = src["priv_inst_fields"] - inherited_backing_slots

            pub_fields_missing_in_model = sorted(src["pub_fields"] - inherited_mmd_fields)
            pub_fields_missing_in_code = sorted(mmd["pub_fields"] - inherited_src_fields)
            pub_methods_missing_in_model = sorted(src["pub_methods"] - inherited_mmd_methods)
            pub_methods_missing_in_code = sorted(mmd["pub_methods"] - inherited_src_methods)
            priv_inst_fields_missing_in_model = sorted(independent_priv_inst_fields - inherited_mmd_nonpub_fields)
            nonpub_fields_missing_in_code = sorted(mmd["nonpub_fields"] - inherited_src_nonpub_fields)
            nonpub_methods_missing_in_code = sorted(mmd["nonpub_methods"] - inherited_src_nonpub_methods)

            if any((
                pub_fields_missing_in_model,
                pub_fields_missing_in_code,
                pub_methods_missing_in_model,
                pub_methods_missing_in_code,
                priv_inst_fields_missing_in_model,
                nonpub_fields_missing_in_code,
                nonpub_methods_missing_in_code,
            )):
                mismatches.append(
                    f"{class_name}: "
                    f"pub_fields_missing_in_model={pub_fields_missing_in_model}, "
                    f"pub_fields_missing_in_code={pub_fields_missing_in_code}, "
                    f"pub_methods_missing_in_model={pub_methods_missing_in_model}, "
                    f"pub_methods_missing_in_code={pub_methods_missing_in_code}, "
                    f"priv_inst_fields_missing_in_model={priv_inst_fields_missing_in_model}, "
                    f"nonpub_fields_missing_in_code={nonpub_fields_missing_in_code}, "
                    f"nonpub_methods_missing_in_code={nonpub_methods_missing_in_code}"
                )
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


def test_private_instance_state_fields_are_bidirectionally_checked(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    mmd_dir = tmp_path / "mmd"
    src_dir.mkdir()
    mmd_dir.mkdir()
    (src_dir / "sample.py").write_text(
        "class Sample:\n"
        "    _INTERNAL_CONST = 1\n"
        "    def __init__(self):\n"
        "        self._cfg = None\n"
        "        self._execution = None\n"
        "        self._items = []\n"
        "        self._modeled = True\n"
        "        self._unmodeled = False\n"
        "    @property\n"
        "    def cfg(self):\n"
        "        return self._cfg\n"
        "    @property\n"
        "    def exe(self):\n"
        "        return self._execution\n"
        "    @property\n"
        "    def items(self):\n"
        "        return tuple(self._items)\n",
        encoding="utf-8",
    )
    (mmd_dir / "model.mmd").write_text(
        "classDiagram\n"
        "    class Sample {\n"
        "        +cfg : Object\n"
        "        +exe : Object\n"
        "        +items : Tuple\n"
        "        -_modeled : bool\n"
        "        -_ghost : bool\n"
        "    }\n",
        encoding="utf-8",
    )
    (source, _), (modeled, _) = (
        ClassModelInventory.sourceInventory(src_dir),
        ClassModelInventory.modelInventory(mmd_dir),
    )
    mismatches = ClassModelInventory.memberMismatches(source, modeled)
    assert len(mismatches) == 1
    assert "priv_inst_fields_missing_in_model=['_unmodeled']" in mismatches[0]
    assert "nonpub_fields_missing_in_code=['_ghost']" in mismatches[0]
