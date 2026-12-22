"""Require production Python classes and Mermaid class models to match strictly and bidirectionally."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
import re
from textwrap import dedent

import pytest

from tests.class_model_relations import MermaidRelations, PythonRelations, compareRelations, inheritanceIssues


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / "agentrig"
MODEL_ROOT = ROOT / "docs" / "mmds"
PARIGNORE_PATH = Path(__file__).resolve().parent / ".parignore"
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

    @staticmethod
    def loadParignore(ignore_file: Path = PARIGNORE_PATH) -> tuple[str, ...]:
        if not ignore_file.is_file():
            return ()
        entries: list[str] = []
        for raw in ignore_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            normalized = line.strip("/")
            if normalized.startswith("agentrig/"):
                normalized = normalized[len("agentrig/"):]
            if normalized:
                entries.append(normalized)
        return tuple(entries)

    @classmethod
    def sourceInventory(
        cls, source_root: Path = SOURCE_ROOT, ignored: tuple[str, ...] | None = None,
    ) -> tuple[dict[str, dict[str, set[str]]], set[str]]:
        declarations: list[str] = []
        inventory: dict[str, dict[str, set[str]]] = {}
        if ignored is None:
            ignored = cls.loadParignore() if source_root == SOURCE_ROOT else ()
        ignored_prefixes = tuple(tuple(entry.strip("/").split("/")) for entry in ignored if entry.strip("/"))
        for path in sorted(source_root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel_parts = path.relative_to(source_root).parts
            if any(rel_parts[:len(prefix)] == prefix for prefix in ignored_prefixes):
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
                    "bases": set(),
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
        inventory: dict[str, dict[str, set[str]]],
    ) -> set[str]:
        result = set(inventory[class_name][key])
        for base in inventory[class_name]["bases"]:
            result |= cls.inheritedMembers(base, key, inventory)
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

            inherited_mmd_fields = cls.inheritedMembers(class_name, "pub_fields", modeled)
            inherited_mmd_methods = cls.inheritedMembers(class_name, "pub_methods", modeled)
            inherited_mmd_nonpub_fields = cls.inheritedMembers(class_name, "nonpub_fields", modeled)
            inherited_mmd_nonpub_methods = cls.inheritedMembers(class_name, "nonpub_methods", modeled)

            inherited_src_fields = cls.inheritedMembers(class_name, "pub_fields", source)
            inherited_src_methods = cls.inheritedMembers(class_name, "pub_methods", source)
            inherited_src_nonpub_fields = cls.inheritedMembers(class_name, "nonpub_fields", source)
            inherited_src_nonpub_methods = cls.inheritedMembers(class_name, "nonpub_methods", source)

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


@pytest.mark.unit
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


@pytest.mark.unit
def test_class_fields_and_methods_match_class_models() -> None:
    (source, _), (modeled, _) = (
        ClassModelInventory.sourceInventory(),
        ClassModelInventory.modelInventory(),
    )
    setBases(source, PythonRelations(SOURCE_ROOT, ignored=ClassModelInventory.loadParignore()).inheritance)
    setBases(modeled, MermaidRelations(MODEL_ROOT / "agent-class-model.mmd").relations)
    mismatches = ClassModelInventory.memberMismatches(source, modeled)
    assert not mismatches, "Class member parity mismatches:\n" + "\n".join(mismatches)


def setBases(inventory, relations):
    issues = inheritanceIssues(relations, set(inventory))
    assert not issues, "\n".join(issues)
    for entry in inventory.values():
        entry["bases"] = set()
    for edge in relations:
        if edge.kind in {"generalization", "implementation"}:
            inventory[edge.left]["bases"].add(edge.right)


@pytest.mark.unit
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
    setBases(source, ())
    setBases(modeled, ())
    mismatches = ClassModelInventory.memberMismatches(source, modeled)
    assert len(mismatches) == 1
    report = mismatches[0]
    assert "pub_methods_missing_in_model=['__eq__']" in report
    assert "nonpub_fields_missing_in_model=['_CONST', '_cfg']" in report
    assert "nonpub_fields_missing_in_code=['_ghost_field']" in report
    assert "nonpub_methods_missing_in_model=['_hiddenHelper']" in report
    assert "nonpub_methods_missing_in_code=['_ghostMethod']" in report


@pytest.fixture
def ownership_evidence(monkeypatch, tmp_path_factory):
    from agentrig import (
        Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat, CliTool, EnvConfigBuilder,
        File, ModelSpec, PersistContext, Prompt, ProviderSpec, ReadToolCall, Status, ToolDesc,
    )
    from agentrig.exec import Execution
    import agentrig.harness as products
    from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessState
    from agentrig.harness.native.serializer import NativeSerializer
    from agentrig.utils.config import AgentConfig, EnvConfig, HarnessConfig, ProviderConfig
    from agentrig.utils.result import AgentResult

    class ChildFragment(HarnessContext):
        pass

    class LocalSerializer(NativeSerializer):
        def deserialize(self, actx, hctx):
            assert isinstance(hctx, ChildFragment)
            turn = Answer("child reply")
            actx.turns.append(turn)
            return None, [turn]

    class LocalHarness(Harness):
        def run(self, execution, hctx, emit):
            emit(ChildFragment(), session_id="child")
            return Status.SUCCEEDED

    class LocalTool(CliTool):
        name = "probe"
        desc = "Ownership probe"

        def schema(self):
            return {"type": "object"}

    class LocalFactory(HarnessFactory):
        name = "class-model-evidence"

        @classmethod
        def canCfgBuilderWorks(cls, builder):
            pass

        @classmethod
        def setCfgBuilderOptions(cls, cfg_builder, default=False):
            pass

        @classmethod
        def canExecuteCommands(cls, builder):
            return True

        @classmethod
        def getHarness(cls, config):
            return LocalHarness(config, LocalSerializer())

    monkeypatch.setattr(products, "LocalFactory", LocalFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "LocalFactory"])
    home = tmp_path_factory.mktemp("rig")
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    builder = AgentConfigBuilder().harness.name(LocalFactory.name)
    builder.env.env_vals({"PROBE": "at build"})
    builder.clits.add(LocalTool)
    with Agent(builder) as first, Agent(builder) as second:
        assert first.exe is not second.exe
        assert first.harness is not second.harness
        assert first.cfg is not second.cfg
        assert first.cfg.env is not second.cfg.env
        assert first.cfg.harness is not second.cfg.harness
        assert first.cfg.provider is not second.cfg.provider
        assert first.harness.serializer is not second.harness.serializer
        assert first.exe.cfg is first.harness.cfg is first.cfg
        workspace = first.cfg.env.workspace
        second_workspace = second.cfg.env.workspace
        borrowed_execution = Execution(first.cfg)
        borrowed_execution.close()
        assert workspace.is_dir()
        assert first.cfg.env.workspace == workspace
        borrowed_harness = LocalHarness(first.cfg, second.harness.serializer)
        assert borrowed_harness.serializer is not second.harness.serializer
        borrowed_harness.close()
        assert workspace.is_dir()
        first_tool = first.clits[LocalTool.name]
        second_tool = second.clits[LocalTool.name]
        assert first_tool is not second_tool
        assert first_tool.cfg is first.cfg and second_tool.cfg is second.cfg
        assert first.cfg.clits is not second.cfg.clits
        first_socket = first.cfg.clits.socket_dir / f"{LocalTool.name}.sock"
        active_record = first_tool.start(first_socket)
        assert active_record.status is Status.RUNNING and first_socket.exists()

        first_round = second.run(AgentContext(), "first round")
        assert first_round.status is Status.SUCCEEDED
        first_record = LocalTool.fetch(first_round)
        assert second_tool.stop() is first_record
        assert first_record.status is Status.SUCCEEDED and second_workspace.is_dir()
        child = first_round.subagent_ctxs["child"]
        assert first_round.getTurns("child")[0] is child.turns[0]
        first_execution, first_harness = first.exe, first.harness
        first.close()
        with pytest.raises(RuntimeError, match="closed"):
            first_execution.resetCancellation()
        assert first_harness.state is HarnessState.CLOSED
        assert not workspace.exists()
        assert not first_socket.exists() and active_record.status is Status.SUCCEEDED
        second.exe.resetCancellation()
        assert second.harness.state is HarnessState.READY
        assert second_workspace.is_dir()
        second_round = second.run(AgentContext(), "second round")
        assert second_round.status is Status.SUCCEEDED
        second_record = LocalTool.fetch(second_round)
        assert second_record is not first_record and second_tool.stop() is second_record
        assert first_round.clits.pop(LocalTool.name) is first_record
        assert first_record.status is Status.SUCCEEDED and first_record.name == LocalTool.name
        assert first_round.subagent_ctxs.pop("child") is child
        child.validate()
        assert child.turns[0].content == "child reply"
        builder.env.env_vals({"PROBE": "after build"})
        assert second.cfg.builder.env.env_vals()["PROBE"] == "at build"
        for name in ("env", "harness", "provider", "clits"):
            part = getattr(second.cfg.builder, name)
            assert part is not getattr(builder, name)
            assert part.root is second.cfg.builder

    turn = Answer("original")
    supplied = [turn]
    context = AgentContext(turns=supplied)
    supplied.clear()
    assert context.turns[0] is turn
    branch = context.fork()
    assert branch.turns[0] is not turn
    branch.turns[0].content = "branch"
    assert turn.content == "original"
    assert context.persist is not AgentContext().persist
    assert branch.persist is not context.persist
    tool = ToolDesc(name="inspect")
    shared_persist = PersistContext(tools=[tool])
    left = AgentContext(persist=shared_persist)
    right = AgentContext(persist=shared_persist)
    fork = left.fork()
    assert left.persist is not right.persist and left.persist is not shared_persist
    left.persist.merge(PersistContext(system="local update"))
    left.persist.tools[0].name = "changed"
    assert right.persist is not shared_persist and right.persist.system is None
    assert right.persist.tools[0].name == fork.persist.tools[0].name == "inspect"
    assert fork.persist.system is None
    other_persist = PersistContext()
    other_persist.merge(shared_persist)
    original = shared_persist.tools.pop()
    assert original is not tool and other_persist.tools[0] is not original
    assert other_persist.toJson()["tools"][0]["name"] == "inspect"
    result = AgentResult()
    result._publish(Status.UPDATED, turn)
    event, = result.events
    assert event.turn is context.turns[0] is turn
    assert result.getTurns()[0] is turn
    another = AgentResult()
    another._publish(Status.UPDATED, turn)
    assert another.events[0] is not event

    source_efforts = ["high"]
    source_headers = {"X-Source": "original"}
    model = ModelSpec("evidence", ApiFormat.OPENAI, "example", efforts=source_efforts)
    source_models = [model]
    spec = ProviderSpec("evidence", ApiFormat.OPENAI, "https://example.invalid", "unused",
                        source_models, source_headers)
    first_provider, second_provider = ProviderConfig(spec, model), ProviderConfig(spec, model)
    assert first_provider.spec is second_provider.spec is spec
    assert first_provider.model is second_provider.model is model
    builder.provider.provider(spec).provider.model(model)
    clone = AgentConfigBuilder(builder)
    builder.provider.provider(None).provider.model(None)
    assert clone.provider.provider() is spec
    assert clone.provider.model() is model

    # Exercise snapshot isolation through both construction paths.
    clone.harness.options({"nested": {"value": "before"}})
    with clone.build() as snapshot:
        source_efforts.clear()
        source_models.clear()
        source_headers["X-Source"] = "changed"
        clone.harness.options({"nested": {"value": "after"}})
        next_model = ModelSpec("other", ApiFormat.OPENAI, "replacement")
        next_spec = ProviderSpec("other", ApiFormat.OPENAI, "https://other.invalid", "unused")
        clone.provider.provider(next_spec).provider.model(next_model)
        with clone.build() as changed:
            assert snapshot.harness.options["nested"]["value"] == "before"
            assert changed.harness.options["nested"]["value"] == "after"
            assert changed.provider.spec == next_spec and changed.provider.model == next_model
            for saved_spec, saved_model in (
                (snapshot.provider.spec, snapshot.provider.model),
                (snapshot.builder.provider.provider(), snapshot.builder.provider.model()),
            ):
                assert saved_spec.name == saved_model.provider == "evidence"
                assert saved_spec.headers["X-Source"] == "original"
                assert saved_spec.models == (saved_model,)
                assert saved_model.efforts == ("high",)
                assert saved_model.selectEffort("high").effort == "high"
                assert saved_model.effort is None

    options = {"nested": {"value": "supplied"}}
    harness_config = HarnessConfig(LocalFactory.name, options)
    options["nested"]["value"] = "edited outside"
    with pytest.raises(TypeError):
        harness_config.options["nested"]["value"] = "invalid edit"
    env_options = dict(home=home, home_contexts=home / "contexts", home_cache=home / "cache")
    with AgentConfig(harness=harness_config, provider=first_provider,
                     env=EnvConfig(**env_options), builder=builder) as owner:
        with AgentConfig(harness=harness_config, provider=first_provider,
                         env=EnvConfig(**env_options), builder=builder) as peer:
            owner_workspace = owner.env.workspace
            owner.close()
            assert not owner_workspace.exists() and peer.env.workspace.is_dir()
            assert len({id(harness_config), id(owner.harness), id(peer.harness)}) == 3
            assert len({id(first_provider), id(owner.provider), id(peer.provider)}) == 3
            assert peer.harness.options["nested"]["value"] == "supplied"
            assert peer.provider.model.selectEffort(None) == model

    source = home / "shared.txt"
    source.write_text("original", encoding="utf-8")
    reference = File(source)
    prompt = Prompt([reference])
    receipt = ReadToolCall("read", Status.SUCCEEDED, source, [reference], False)
    assert prompt.content[0] is receipt.content[0] is reference
    del prompt
    assert receipt.content[0].path.read_text(encoding="utf-8") == "original"

    return {
        ("Prompt", "content", "File"): "aggregation",
        ("ReadToolCall", "content", "File"): "aggregation",
        ("Agent", "cfg", "AgentConfig"): "composition",
        ("Agent", "exe", "Execution"): "composition",
        ("Agent", "harness", "Harness"): "composition",
        ("Agent", "clits", "CliTool"): "aggregation",
        ("AgentConfig", "env", "EnvConfig"): "composition",
        ("AgentConfig", "builder", "AgentConfigBuilder"): "composition",
        ("AgentConfig", "harness", "HarnessConfig"): "composition",
        ("AgentConfig", "provider", "ProviderConfig"): "composition",
        ("AgentConfig", "clits", "CliToolConfig"): "composition",
        ("Execution", "cfg", "AgentConfig"): "association",
        ("Harness", "cfg", "AgentConfig"): "association",
        ("Harness", "serializer", "HarnessSerializer"): "composition",
        ("CliTool", "cfg", "AgentConfig"): "association",
        ("CliTool", "_result", "CliToolResult"): "aggregation",
        ("AgentContext", "turns", "TurnContext"): "composition",
        ("AgentContext", "persist", "PersistContext"): "composition",
        ("PersistContext", "tools", "ToolDesc"): "composition",
        ("AgentEvent", "turn", "TurnContext"): "association",
        ("AgentResult", "events", "AgentEvent"): "composition",
        ("AgentResult", "subagent_ctxs", "AgentContext"): "aggregation",
        ("AgentResult", "clits", "CliToolResult"): "aggregation",
        ("ProviderSpec", "models", "ModelSpec"): "aggregation",
        # Bound selections are value snapshots. Replacing a selection or editing
        # the source containers cannot change the previous configuration.
        ("ProviderConfig", "spec", "ProviderSpec"): "composition",
        ("ProviderConfig", "model", "ModelSpec"): "composition",
        ("ProviderConfigBuilder", "_provider", "ProviderSpec"): "composition",
        ("ProviderConfigBuilder", "_model", "ModelSpec"): "composition",
        **{("AgentConfigBuilder", field, child): "composition" for field, child in (
            ("env", "EnvConfigBuilder"), ("harness", "HarnessConfigBuilder"),
            ("provider", "ProviderConfigBuilder"), ("clits", "CliToolConfigBuilder"),
        )},
        **{(child, "root", "AgentConfigBuilder"): "association" for child in (
            "EnvConfigBuilder", "HarnessConfigBuilder", "ProviderConfigBuilder", "CliToolConfigBuilder",
        )},
    }


@pytest.mark.integration
def test_class_relations_match_in_both_directions(ownership_evidence):
    ignored = ClassModelInventory.loadParignore()
    model = MermaidRelations(MODEL_ROOT / "agent-class-model.mmd")
    python = PythonRelations(SOURCE_ROOT, ignored=ignored)
    source, source_issues = python.relations(ownership_evidence)
    issues = [*source_issues, *compareRelations(model, source)]
    assert not issues, "Class relation parity mismatches:\n" + "\n".join(issues)


@pytest.mark.unit
def test_parignore_excludes_configured_directories(tmp_path):
    source = tmp_path / "pkg"
    (source / "core").mkdir(parents=True)
    (source / "clits" / "examples").mkdir(parents=True)
    (source / "core" / "keep.py").write_text("class Keep:\n    pass\n", encoding="utf-8")
    (source / "clits" / "examples" / "skip.py").write_text("class SkipMe:\n    pass\n", encoding="utf-8")
    ignore_file = tmp_path / ".parignore"
    ignore_file.write_text("# comment\n\nclits/examples/\n", encoding="utf-8")

    ignored = ClassModelInventory.loadParignore(ignore_file)
    assert ignored == ("clits/examples",)
    inventory, duplicates = ClassModelInventory.sourceInventory(source, ignored=ignored)
    assert duplicates == set()
    assert set(inventory) == {"Keep"}
    relations = PythonRelations(source, ignored=ignored)
    assert all(name.endswith(".Keep") for name in relations.symbols.classes)


@pytest.fixture
def graphs(tmp_path):
    source = tmp_path / "sample"
    source.mkdir()
    model = tmp_path / "model.mmd"

    def inspect(code, diagram, ownership=None):
        (source / "__init__.py").write_text("from .types import Part as Exported\n", encoding="utf-8")
        (source / "types.py").write_text("class Part: pass\n", encoding="utf-8")
        (source / "actors.py").write_text(dedent(code), encoding="utf-8")
        model.write_text("classDiagram\nclass Part\n" + dedent(diagram), encoding="utf-8")
        python = PythonRelations(source)
        expected = MermaidRelations(model)
        actual, issues = python.relations(ownership or {})
        return [*issues, *compareRelations(expected, actual)]

    return inspect


@pytest.mark.unit
def test_branch_dispatch_does_not_invent_a_dependency_on_another_receiver(tmp_path):
    code = dedent("""
        class Part:
            def send(self): pass
        class Other:
            def send(self): pass
        class Client:
            def run(self, value: Part | Other):
                if isinstance(value, Part):
                    value.send()
            def changed(self, value: Part | Other):
                if isinstance(value, Part):
                    value = Other()
                    value.send()
    """)
    (tmp_path / "dispatch.py").write_text(code, encoding="utf-8")
    calls = {(edge.role, edge.right) for edge in PythonRelations(tmp_path).uses
             if "resolved instance method" in edge.location}
    assert ("run", "Part") in calls and ("run", "Other") not in calls
    assert ("changed", "Other") in calls


@pytest.mark.unit
def test_direct_inheritance_and_local_reexport_alias(graphs):
    code = """
        from . import Exported as Parent
        class Child(Parent): pass
        class Grandchild(Child): pass
        class Reader:
            def load(self):
                from . import Exported as Local
                from . import Exported as Unused
                return Local()
        """
    edges = "Part <|-- Child\nGrandchild --|> Child\nPart <.. Reader : load()\n"
    diagram = "class Child\nclass Grandchild\nclass Reader\n"
    assert graphs(code, diagram + edges) == []
    missing = graphs(code, diagram + edges.replace("Part <|-- Child\n", ""))
    assert len(missing) == 1 and "Python-only: Child" in missing[0] and "generalization" in missing[0]
    removed = graphs(code.replace("return Local()", "return None"), diagram + edges)
    assert len(removed) == 1 and "model-only: Reader" in removed[0] and "load()" in removed[0]


@pytest.mark.parametrize(("line", "message"), [
    ('Part "0..1" <-- Holder : item', None),
    ('Part "0..1" --> Holder : item', "direction mismatch"),
    ('Holder *-- "0..1" Part : item', "kind mismatch"),
    ('Holder --> "0..*" Part : item', "multiplicity mismatch"),
    ('Holder --> "invalid" Part : item', "unparsed relation"),
    ('Holder --> Ghost : item', "missing model endpoint"),
])
@pytest.mark.unit
def test_relation_mutations_keep_roles_and_independent_use(graphs, line, message):
    code = """
        from .types import Part
        class Holder:
            def __init__(self, item: Part | None, other: Part):
                local = item
                self.item = local
                self.other = other
            def inspect(self, value: Part):
                return value
        """
    ownership = {("Holder", field, "Part"): "association" for field in ("item", "other")}
    diagram = "class Holder {\n+item : Part\n+other : Part\n+inspect()\n}\n"
    issues = graphs(code, diagram + line + '\nHolder --> "1" Part : other\nHolder ..> Part : inspect()\n', ownership)
    if message:
        assert any(message in issue and "model.mmd:" in issue for issue in issues), issues
    else:
        assert issues == [], issues


@pytest.mark.unit
def test_protocol_signature_and_inherited_requirements(graphs):
    code = """
        from typing import Protocol as P
        class Contract(P):
            def call(self, argument, *, switch=True): ...
        class Subcontract(Contract, P): pass
        class Worker(Subcontract):
            def call(self, argument, *, switch=True): pass
        class Coincidence:
            def call(self, argument, *, switch=True): pass
        """
    diagram = "class Contract\nclass Subcontract\nclass Worker\nclass Coincidence\n"
    diagram += "Subcontract --|> Contract\nSubcontract <|.. Worker\n"
    assert graphs(code, diagram) == []
    bad = graphs(code.replace("argument, *, switch=True): pass", "argument, switch, /): pass", 1), diagram)
    assert len(bad) == 1 and "incompatible protocol member" in bad[0]


@pytest.mark.unit
def test_dynamic_lookup_and_unclassified_holding_fail(graphs):
    code = """
        from . import types
        class Reader:
            def __init__(self, value: types.Part):
                self.value = value
            def create(self, name):
                return getattr(types, name)()
        """
    issues = graphs(code, "class Reader\nReader --> Part : value\n")
    assert any("unresolved dynamic project lookup" in issue and "actors.py:7" in issue for issue in issues)
    assert any("missing ownership evidence" in issue and "value" in issue for issue in issues)


@pytest.mark.unit
def test_invalid_model_hierarchy(graphs):
    issues = graphs("class Child: pass\n", "class Child\nChild --|> Part\nPart --|> Child\nChild --|> Ghost\n")
    assert any("inheritance cycle" in issue for issue in issues)
    assert any("missing inheritance endpoint" in issue for issue in issues)


@pytest.mark.unit
def test_product_inheritance_declarations_are_compared_in_both_directions(graphs):
    code = """
        from .types import Part
        class Other: pass
        class Child(Part): pass
        """
    diagram = "class Other\nclass Child\n%% relation notes: Child ..> Other\n"
    assert graphs(code, diagram + "%% relation: Part <|-- Child\n") == []
    missing = graphs(code, diagram)
    assert len(missing) == 1 and "Python-only: Child [?] -> Part" in missing[0]
    wrong = graphs(code, diagram + "%% relation: Child --|> Other\n")
    assert len(wrong) == 2
    assert "model-only: Child [?] -> Other" in wrong[0] and "model.mmd:6" in wrong[0]
    assert wrong[1] == missing[0]
    reversed_edge = graphs(code, diagram + "%% relation: Part --|> Child\n")
    assert len(reversed_edge) == 1 and "direction mismatch" in reversed_edge[0]


@pytest.mark.parametrize(("declaration", "message"), [
    ("%% relation: Child ..> Part", "invalid generalization declaration"),
    ("%% relation: Child ..|> Part", "invalid generalization declaration"),
    ("%% relation: Child --|>", "invalid generalization declaration"),
    ('%% relation: Child --|> "1" Part', "invalid generalization declaration"),
    ("%% relation: Child --|> Missing", "missing model endpoint"),
    ("%% relation: Part <|-- Child", "duplicate relation"),
])
@pytest.mark.unit
def test_invalid_or_duplicate_inheritance_declarations_fail(graphs, declaration, message):
    code = "from .types import Part\nclass Child(Part): pass\n"
    issues = graphs(code, "class Child\nChild --|> Part\n" + declaration + "\n")
    assert any(message in issue and "model.mmd:5" in issue for issue in issues), issues


@pytest.mark.unit
def test_members_use_only_their_own_inheritance(tmp_path):
    source_dir = tmp_path / "sample"
    source_dir.mkdir()
    (source_dir / "classes.py").write_text(dedent("""
        class Parent:
            def method(self): pass
        class Child(Parent):
            def method(self): pass
        """), encoding="utf-8")
    path = tmp_path / "model.mmd"
    classes = "classDiagram\nclass Parent {\n+method()\n}\nclass Child\n"
    path.write_text(classes + "%% relation: Child --|> Parent\n", encoding="utf-8")
    source, _ = ClassModelInventory.sourceInventory(source_dir)
    setBases(source, PythonRelations(source_dir).inheritance)

    def memberIssues():
        modeled, _ = ClassModelInventory.modelInventory(tmp_path)
        setBases(modeled, MermaidRelations(path).relations)
        return ClassModelInventory.memberMismatches(source, modeled)

    assert memberIssues() == []
    path.write_text(classes, encoding="utf-8")
    assert memberIssues() == ["Child: pub_methods_missing_in_model=['method']"]


@pytest.mark.unit
def test_return_contract_and_unstored_type_test_are_distinct_dependencies(graphs):
    diagram = "class Factory\nclass Consumer\nFactory ..> Part : declare()\nConsumer ..> Part : build()\n"
    code = """
        from .types import Part
        class Factory:
            @classmethod
            def declare(cls) -> tuple[Part, ...]:
                return ()
        class Consumer:
            def build(self, item):
                return isinstance(item, Part)
        """
    assert graphs(code, diagram) == []
    issues = graphs(code.replace("isinstance(item, Part)", "bool(item)"), diagram)
    assert len(issues) == 1 and "model-only: Consumer" in issues[0]


@pytest.mark.unit
def test_factory_result_consumption_and_subclass_test_preserve_distinct_evidence(graphs):
    code = """
        from .types import Part
        class Concrete(Part): pass
        class Factory:
            def paths(self) -> tuple[Part, ...]:
                return ()
        class Consumer:
            def paths(self, factory: Factory):
                return tuple(item.path for item in factory.paths())
            def create(self, key):
                registry = {"concrete": Concrete}
                target = registry[key]
                if issubclass(target, Part):
                    return target()
        """
    diagram = """\
        class Factory
        class Consumer
        class Concrete
        %% relation: Concrete --|> Part
        Factory ..> Part : paths()
        Consumer ..> Factory : paths()
        Consumer ..> Part : paths()
        Consumer ..> Part : create()
        Consumer ..> Concrete : create()
        """
    assert graphs(code, diagram) == []
    issues = graphs(code.replace("if issubclass(target, Part):", "if target:"), diagram)
    assert len(issues) == 1 and "model-only: Consumer" in issues[0] and "create()" in issues[0]


@pytest.mark.parametrize("kind,arrow", [("composition", "*--"), ("aggregation", "o--")])
@pytest.mark.unit
def test_owned_member_access_does_not_require_extra_dependency(graphs, kind, arrow):
    code = """
        from .types import Part
        class Holder:
            def __init__(self, item: Part):
                if not isinstance(item, Part):
                    item = Part()
                self.item = item
            def inspect(self, value: Part):
                return isinstance(value, Part)
        """
    ownership = {("Holder", "item", "Part"): kind}
    diagram = f'class Holder\nHolder {arrow} "1" Part : item\n'
    assert graphs(code, diagram, ownership) == []
    extra = graphs(code, diagram + "Holder ..> Part : inspect()\n", ownership)
    assert len(extra) == 1 and "model-only: Holder" in extra[0] and "inspect()" in extra[0]


@pytest.mark.unit
def test_polymorphic_and_inherited_dependencies_exempt_duplicates_only(graphs):
    code = """
        from .types import Part
        class Unrelated: pass
        class Base:
            def build(self):
                return Child()
        class Child(Base): pass
        class Super:
            def consume(self, item: Base):
                return item
        class Sub(Super):
            def consume(self, item: Child):
                return item
            def leak(self):
                return Unrelated()
        """
    diagram = """\
        class Unrelated
        class Base
        class Child
        class Super
        class Sub
        %% relation: Child --|> Base
        %% relation: Sub --|> Super
        Super ..> Base : consume()
        """
    issues = graphs(code, diagram)
    assert len(issues) == 1 and "Python-only: Sub" in issues[0] and "Unrelated" in issues[0]
    ok = graphs(code, diagram + "Sub ..> Unrelated : leak()\n")
    assert ok == [], ok


@pytest.mark.unit
def test_enum_method_use_is_exempt_but_field_association_is_required(graphs):
    code = """
        from enum import Enum
        class Mode(Enum):
            FAST = "fast"
        class Worker:
            def __init__(self, mode: Mode):
                self.mode = mode
            def defaultMode(self):
                return Mode.FAST
        """
    diagram = """\
        class Mode
        class Worker {
            +mode : Mode
            +defaultMode()
        }
        Worker --> "1" Mode : mode
        """
    ownership = {("Worker", "mode", "Mode"): "association"}
    assert graphs(code, diagram, ownership) == []
    missing_field = graphs(code, diagram.replace('Worker --> "1" Mode : mode\n', ""), ownership)
    assert any("Python-only: Worker" in issue and "association" in issue for issue in missing_field)
    stale_dep = graphs(code, diagram + "Worker ..> Mode : defaultMode()\n", ownership)
    assert any("model-only: Worker" in issue and "defaultMode()" in issue for issue in stale_dep)
