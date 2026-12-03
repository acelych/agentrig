"""Objective design-rule checks for production Python sources.

This test has no production counterpart on purpose.  It scans the source tree
with ``ast`` and requires the current violations to be empty, so the rules stay
strict.  Failures are plain pytest assertion text listing file, scope, symbol
and rule.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOTS = ("agentrig",)
EXCLUDED_PARTS = frozenset({"__pycache__", "build", "dist", "tests"})
INITIALIZING_METHODS = frozenset({"__init__", "__post_init__"})

# Inherited method names are dictated by standard-library or third-party base
# classes and cannot follow the project's lowerCamel rule.  Keep the allowlist
# explicit and scoped to the owning class so a new internal snake_case method
# is still reported.
EXTERNAL_OVERRIDE_METHODS: dict[str, frozenset[str]] = {}
CONTRACT_METHODS: dict[str, frozenset[str]] = {
    "EnvConfig": frozenset({"runtime_env_vals"}),
}

CLASS_NAME = re.compile(r"^_?[A-Z][A-Za-z0-9]*$")
METHOD_NAME = re.compile(r"^_?[a-z][A-Za-z0-9]*$")
FIELD_NAME = re.compile(r"^_?[a-z][a-z0-9_]*$")
CONSTANT_NAME = re.compile(r"^_?[A-Z][A-Z0-9_]*$")


def is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def source_files(root: Path, source_roots: tuple[str, ...]) -> list[Path]:
    files: set[Path] = set()
    for relative_root in source_roots:
        for path in (root / relative_root).rglob("*.py"):
            if not EXCLUDED_PARTS.intersection(path.relative_to(root).parts):
                files.add(path)
    return sorted(files)


def relative_name(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def has_property_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Name) and decorator.id == "property":
            return True
        if isinstance(decorator, ast.Attribute) and decorator.attr == "property":
            return True
    return False


def enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    function_name = "<module>"
    current = parents.get(node)
    while current is not None:
        if isinstance(current, ast.ClassDef):
            return current.name
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function_name = current.name
        current = parents.get(current)
    return function_name


def field_targets(target: ast.AST) -> list[str]:
    if (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id in {"self", "cls"}
    ):
        return [target.attr]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for element in target.elts:
            names.extend(field_targets(element))
        return names
    if isinstance(target, ast.Starred):
        return field_targets(target.value)
    return []


def class_methods(node: ast.ClassDef) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        child
        for child in node.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def is_dataclass(node: ast.ClassDef) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name) and target.id == "dataclass":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "dataclass":
            return True
    return False


def has_behavior(node: ast.ClassDef) -> bool:
    return bool(class_methods(node))


def enclosing_class(
    node: ast.AST, parents: dict[ast.AST, ast.AST],
) -> ast.ClassDef | None:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, ast.ClassDef):
            return current
        current = parents.get(current)
    return None


def declared_class_constants(node: ast.ClassDef) -> set[str]:
    constants: set[str] = set()
    for child in node.body:
        if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
            if CONSTANT_NAME.match(child.target.id):
                constants.add(child.target.id)
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name) and CONSTANT_NAME.match(target.id):
                    constants.add(target.id)
    return constants


def is_declared_class_constant_target(
    target: ast.AST, parents: dict[ast.AST, ast.AST],
) -> bool:
    if not (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "cls"
    ):
        return False
    owner = enclosing_class(target, parents)
    return owner is not None and target.attr in declared_class_constants(owner)


def enclosing_function(
    node: ast.AST, parents: dict[ast.AST, ast.AST],
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def class_dict_entry(value: ast.AST) -> str | None:
    if (
        isinstance(value, ast.Subscript)
        and isinstance(value.value, ast.Attribute)
        and isinstance(value.value.value, ast.Name)
        and value.value.value.id == "cls"
        and value.value.attr == "__dict__"
        and isinstance(value.slice, ast.Constant)
        and isinstance(value.slice.value, str)
    ):
        return value.slice.value
    return None


def scoped_nodes(scope: ast.AST):
    for child in ast.iter_child_nodes(scope):
        yield child
        if isinstance(
            child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            continue
        yield from scoped_nodes(child)


def local_binding(
    scope: ast.FunctionDef | ast.AsyncFunctionDef, name: str,
) -> ast.AST | None:
    for statement in scoped_nodes(scope):
        if not isinstance(statement, ast.Assign):
            continue
        for target in statement.targets:
            if isinstance(target, ast.Name) and target.id == name:
                return statement.value
    return None


def wrapped_original_name(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    scope: ast.FunctionDef | ast.AsyncFunctionDef,
) -> str | None:
    for decorator in function.decorator_list:
        if not isinstance(decorator, ast.Call) or not decorator.args:
            continue
        target = decorator.func
        if not (
            (isinstance(target, ast.Name) and target.id == "wraps")
            or (isinstance(target, ast.Attribute) and target.attr == "wraps")
        ):
            continue
        argument = decorator.args[0]
        if isinstance(argument, ast.Name):
            argument = local_binding(scope, argument.id)
        return class_dict_entry(argument) if argument is not None else None
    return None


def is_declared_method_replacement(
    node: ast.AST, target: ast.AST, parents: dict[ast.AST, ast.AST],
) -> bool:
    """Recognize ``cls.name = name`` replacing a class-declared method.

    Only the class-definition lifecycle may wrap an existing same-named
    method via ``@wraps(cls.__dict__["name"])``. Ordinary class attributes or
    injected fake methods remain fields and are still reported.
    """
    if not isinstance(node, ast.Assign) or len(node.targets) != 1:
        return False
    if node.targets[0] is not target:
        return False
    if not (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "cls"
    ):
        return False
    name = target.attr
    if not (isinstance(node.value, ast.Name) and node.value.id == name):
        return False
    scope = enclosing_function(node, parents)
    if scope is None or scope.name != "__init_subclass__":
        return False
    replacement = next(
        (
            child
            for child in scoped_nodes(scope)
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name == name
        ),
        None,
    )
    if replacement is None:
        return False
    return wrapped_original_name(replacement, scope) == name


def assigned_field_names(
    method: ast.FunctionDef | ast.AsyncFunctionDef,
    parents: dict[ast.AST, ast.AST],
) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(method):
        if isinstance(child, ast.Assign):
            targets = child.targets
        elif isinstance(child, (ast.AnnAssign, ast.AugAssign)):
            targets = [child.target]
        else:
            continue
        for target in targets:
            if is_declared_method_replacement(child, target, parents):
                continue
            names.update(field_targets(target))
    return names


def temporary_fields(
    node: ast.ClassDef, parents: dict[ast.AST, ast.AST],
) -> set[str]:
    methods = class_methods(node)
    established = {
        child.target.id
        for child in node.body
        if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name)
    }
    for method in methods:
        if method.name in INITIALIZING_METHODS:
            established.update(assigned_field_names(method, parents))

    violations: set[str] = set()
    for method in methods:
        if method.name in INITIALIZING_METHODS:
            continue
        for name in assigned_field_names(method, parents):
            if name not in established:
                violations.add(name)
    return violations


def collect_violations(
    root: Path = ROOT, source_roots: tuple[str, ...] = SOURCE_ROOTS
) -> set[tuple[str, str, str, str]]:
    violations: set[tuple[str, str, str, str]] = set()
    for path in source_files(root, source_roots):
        file_name = relative_name(path, root)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=file_name)
        parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node

        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                if not CLASS_NAME.match(node.name):
                    violations.add(
                        (file_name, enclosing_scope(node, parents), "class-name", node.name)
                    )
                if is_dataclass(node) and not has_behavior(node):
                    violations.add(
                        (file_name, enclosing_scope(node, parents), "bare-dataclass", node.name)
                    )
                for name in temporary_fields(node, parents):
                    violations.add((file_name, node.name, "temp-field", name))
                continue

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner_node = parents.get(node)
                if isinstance(owner_node, ast.Module):
                    violations.add(
                        (file_name, "<module>", "module-function", node.name)
                    )
                elif isinstance(owner_node, ast.ClassDef):
                    owner = owner_node.name
                    if is_dunder(node.name) or has_property_decorator(node):
                        continue
                    if node.name in EXTERNAL_OVERRIDE_METHODS.get(owner, frozenset()):
                        continue
                    if node.name in CONTRACT_METHODS.get(owner, frozenset()):
                        continue
                    if owner.endswith("Builder") and FIELD_NAME.match(node.name):
                        continue
                    if not METHOD_NAME.match(node.name):
                        violations.add((file_name, owner, "method-name", node.name))
                continue

            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if is_declared_method_replacement(node, target, parents):
                        continue
                    if is_declared_class_constant_target(target, parents):
                        continue
                    for name in field_targets(target):
                        if not is_dunder(name) and not FIELD_NAME.match(name):
                            violations.add(
                                (file_name, enclosing_scope(node, parents), "field-name", name)
                            )
    return violations


def format_violations(violations: set[tuple[str, str, str, str]]) -> str:
    return "\n".join(
        f"- file={file_name} scope={scope} symbol={name} rule={rule}"
        for file_name, scope, rule, name in sorted(violations)
    )


def test_no_design_rule_violations() -> None:
    current = collect_violations()
    assert not current, (
        "Design-rule violations were found:\n"
        f"{format_violations(current)}\n\n"
        f"Scanned {len(source_files(ROOT, SOURCE_ROOTS))} files; "
        "no baseline is allowed."
    )


def test_checker_is_deterministic() -> None:
    assert collect_violations() == collect_violations()


def scan_fixture(tmp_path: Path, source: str) -> set[tuple[str, str, str, str]]:
    path = tmp_path / "src" / "package" / "module.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return collect_violations(tmp_path, ("src",))


def test_new_naming_violation_fails(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "class bad_name:\n"
        "    pass\n",
    )
    assert ("src/package/module.py", "<module>", "class-name", "bad_name") in violations


def test_module_function_fails(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "def helper():\n"
        "    pass\n\n"
        "class Worker:\n"
        "    def run(self): pass\n",
    )
    assert violations == {
        ("src/package/module.py", "<module>", "module-function", "helper"),
    }


def test_runtime_env_contract_allowance_is_narrow(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "class EnvConfig:\n"
        "    def runtime_env_vals(self): pass\n"
        "    def other_method(self): pass\n"
        "class Execution:\n"
        "    def env_vals(self): pass\n"
        "    def runtime_env_vals(self): pass\n",
    )
    assert violations == {
        ("src/package/module.py", "EnvConfig", "method-name", "other_method"),
        ("src/package/module.py", "Execution", "method-name", "env_vals"),
        ("src/package/module.py", "Execution", "method-name", "runtime_env_vals"),
    }


def test_new_bare_dataclass_fails(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Record:\n"
        "    value: int\n",
    )
    assert ("src/package/module.py", "<module>", "bare-dataclass", "Record") in violations


def test_dataclass_with_post_init_is_not_bare(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Record:\n"
        "    value: int\n\n"
        "    def __post_init__(self) -> None:\n"
        "        if self.value < 0:\n"
        "            raise ValueError('value must be non-negative')\n",
    )
    assert ("src/package/module.py", "<module>", "bare-dataclass", "Record") not in violations


def test_new_temporary_field_fails(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "class Worker:\n"
        "    def __init__(self):\n"
        "        self.ready = True\n\n"
        "    def activate(self):\n"
        "        self.pending = True\n",
    )
    assert ("src/package/module.py", "Worker", "temp-field", "pending") in violations
    assert ("src/package/module.py", "Worker", "temp-field", "ready") not in violations


def test_fixture_scan_is_deterministic(tmp_path: Path) -> None:
    source = (
        "class Worker:\n"
        "    def __init__(self):\n"
        "        self.ready = True\n\n"
        "    def activate(self):\n"
        "        self.pending = True\n"
    )
    assert scan_fixture(tmp_path, source) == scan_fixture(tmp_path, source)


def test_wraps_declared_method_replacement_is_not_a_field(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "from functools import wraps\n\n"
        "class Base:\n"
        "    def __init_subclass__(cls, **kwargs):\n"
        "        super().__init_subclass__(**kwargs)\n"
        "        if 'listModels' in cls.__dict__:\n"
        "            original = cls.__dict__['listModels']\n\n"
        "            @wraps(original)\n"
        "            def listModels(self, *args, **kwargs):\n"
        "                return original(self, *args, **kwargs)\n\n"
        "            cls.listModels = listModels\n",
    )
    assert violations == set()


def test_wraps_rule_still_reports_ordinary_camel_case_attributes(
    tmp_path: Path,
) -> None:
    violations = scan_fixture(
        tmp_path,
        "class Worker:\n"
        "    def setUp(self):\n"
        "        self.pendingWork = True\n",
    )
    assert ("src/package/module.py", "Worker", "field-name", "pendingWork") in violations
    assert ("src/package/module.py", "Worker", "temp-field", "pendingWork") in violations


def test_wraps_rule_still_reports_an_injected_method(tmp_path: Path) -> None:
    violations = scan_fixture(
        tmp_path,
        "class Base:\n"
        "    def __init_subclass__(cls, **kwargs):\n"
        "        def listModels(self):\n"
        "            return []\n"
        "        cls.listModels = listModels\n",
    )
    assert ("src/package/module.py", "Base", "field-name", "listModels") in violations
    assert ("src/package/module.py", "Base", "temp-field", "listModels") in violations
