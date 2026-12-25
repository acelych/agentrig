"""Independent Mermaid and Python inventories for the class-model test."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, replace
from importlib.util import resolve_name
from inspect import Parameter, Signature
import re
import warnings


@dataclass(frozen=True)
class Relation:
    left: str
    right: str
    kind: str
    role: str
    location: str
    left_count: str = ""
    right_count: str = ""
    directed: bool = True

    def describe(self):
        arrow = "->" if self.directed else "--"
        return (f"{self.left} [{self.left_count or '?'}] {arrow} "
                f"{self.right} [{self.right_count or '?'}] {self.kind}"
                f" ({self.role or 'no role'}) @ {self.location}")


class MermaidRelations:
    OPERATORS = {
        "--|>": ("generalization", False), "<|--": ("generalization", True),
        "..|>": ("implementation", False), "<|..": ("implementation", True),
        "*--": ("composition", False), "--*": ("composition", True),
        "o--": ("aggregation", False), "--o": ("aggregation", True),
        "-->": ("association", False), "<--": ("association", True),
        "..>": ("dependency", False), "<..": ("dependency", True),
        "--": ("association", False), "..": ("association", False),
    }
    NAME = r"[A-Za-z_]\w*"
    COUNT = r'"(\d+(?:\.\.(?:\d+|\*))?|\*)"'
    LINE = re.compile(
        rf"({NAME})\s*(?:{COUNT}\s*)?"
        rf"({'|'.join(map(re.escape, OPERATORS))})"
        rf"\s*(?:{COUNT}\s*)?({NAME})(?:\s*:\s*(.+))?"
    )
    RELATION_COMMENT = re.compile(r"%%\s*relation\s*:\s*")

    def __init__(self, path):
        self.classes = set()
        self.members = defaultdict(set)
        self.relations = []
        self.issues = []
        owner = None
        for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            location = f"{path}:{number}"
            if marker := self.RELATION_COMMENT.match(line):
                edge = self.parseRelation(line[marker.end():], location)
                if (owner or edge is None or edge.kind != "generalization"
                        or edge.role or edge.left_count or edge.right_count):
                    self.issues.append(f"invalid generalization declaration @ {location}: {raw}")
                else:
                    self.relations.append(edge)
                continue
            if line.startswith("%%"):
                continue
            if owner:
                if line == "}":
                    owner = None
                elif member := re.match(rf"[+#-]?\s*({self.NAME})", line):
                    self.members[owner].add(member[1])
                continue
            if declaration := re.fullmatch(rf"class\s+({self.NAME})(\s*\{{)?", line):
                if declaration[1] in self.classes:
                    self.issues.append(f"duplicate class @ {location}: {line}")
                self.classes.add(declaration[1])
                if declaration[2]:
                    owner = declaration[1]
            elif edge := self.parseRelation(line, location):
                self.relations.append(edge)
            elif re.search(r"--|\.\.|\|[<>]|[<>]\|", line):
                self.issues.append(f"unparsed relation @ {location}: {raw}")
        if owner:
            self.issues.append(f"unclosed class {owner} @ {path}")
        seen = {}
        for edge in self.relations:
            if edge.left not in self.classes or edge.right not in self.classes:
                self.issues.append(f"missing model endpoint: {edge.describe()}")
            ends = ((edge.left, edge.left_count), (edge.right, edge.right_count))
            if edge.kind == "generalization":
                key = (edge.kind, edge.left, edge.right)
            else:
                key = (ends if edge.directed else tuple(sorted(ends)), edge.kind, edge.role, edge.directed)
            if key in seen:
                self.issues.append(f"duplicate relation: {edge.describe()} and {seen[key]}")
            seen[key] = edge.location

    @classmethod
    def parseRelation(cls, line, location):
        match = cls.LINE.fullmatch(line)
        if not match:
            return None
        left, lc, operator, rc, right, role = match.groups()
        kind, reverse = cls.OPERATORS[operator]
        if reverse:
            left, right, lc, rc = right, left, rc, lc
        return Relation(left, right, kind, role or "", location, lc or "", rc or "",
                        operator not in {"--", ".."})


def inheritanceIssues(relations, names):
    bases = defaultdict(list)
    issues = []
    for edge in relations:
        if edge.kind in {"generalization", "implementation"}:
            if edge.left not in names or edge.right not in names:
                issues.append(f"missing inheritance endpoint: {edge.describe()}")
            else:
                bases[edge.left].append(edge)
    visited = set()

    def visit(name, active):
        if name in visited:
            return
        for edge in bases[name]:
            if edge.right in active:
                issues.append(f"inheritance cycle: {' -> '.join((*active, edge.right))} @ {edge.location}")
            else:
                visit(edge.right, (*active, edge.right))
        visited.add(name)

    for name in sorted(names):
        visit(name, (name,))
    return issues


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
IMPORTS = (ast.Import, ast.ImportFrom)


def scopedNodes(node):
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
            yield from scopedNodes(child)


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (prefix := dotted(node.value)):
        return f"{prefix}.{node.attr}"
    return ""


@dataclass(frozen=True)
class Shape:
    target: str
    count: str = "1"
    type_object: bool = False


class Symbols:
    def __init__(self, root, ignored=()):
        self.modules = {}
        self.paths = {}
        self.classes = {}
        self.bindings = defaultdict(dict)
        self.duplicates = []
        ignored_prefixes = tuple(tuple(entry.strip("/").split("/")) for entry in ignored if entry.strip("/"))
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel_parts = path.relative_to(root).parts
            if any(rel_parts[:len(prefix)] == prefix for prefix in ignored_prefixes):
                continue
            parts = path.relative_to(root.parent).with_suffix("").parts
            module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            self.modules[module] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            self.paths[module] = path
        for module, tree in self.modules.items():
            for node in scopedNodes(tree):
                if isinstance(node, IMPORTS):
                    self.bindings[module].update(self.imports(module, node))
                elif isinstance(node, ast.ClassDef):
                    qualified = f"{module}.{node.name}"
                    if qualified in self.classes:
                        self.duplicates.append(f"duplicate Python class {qualified} @ {self.location(module, node)}")
                    self.classes[qualified] = node
                    self.bindings[module][node.name] = qualified

    def location(self, module, node):
        return f"{self.paths[module]}:{node.lineno}"

    def imports(self, module, node):
        if isinstance(node, ast.Import):
            return {entry.asname or entry.name.split('.')[0]: entry.name if entry.asname else entry.name.split('.')[0]
                    for entry in node.names}
        package = module if self.paths[module].name == "__init__.py" else module.rpartition(".")[0]
        parent = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
        return {entry.asname or entry.name: f"{parent}.{entry.name}" for entry in node.names}

    def resolve(self, name, env):
        first, sep, rest = name.partition(".")
        if first in env:
            prefix = env[first]
            if prefix is None:
                return ""
            name = prefix + sep + rest
        seen = set()
        while name not in seen:
            seen.add(name)
            parts = name.split(".")
            for i in range(1, len(parts)):
                if alias := self.bindings.get(".".join(parts[:i]), {}).get(parts[i]):
                    expanded = ".".join([alias, *parts[i + 1:]])
                    if expanded != name:
                        name = expanded
                        break
            else:
                return name
        return name

    def annotation(self, node, env):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return set()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            shapes = self.annotation(node.left, env) | self.annotation(node.right, env)
            if any(isinstance(part, ast.Constant) and part.value is None for part in (node.left, node.right)):
                return {replace(s, count="0..1") if s.count == "1" else s for s in shapes}
            return shapes
        if isinstance(node, ast.Subscript):
            outer = self.resolve(dotted(node.value), env).rsplit(".", 1)[-1]
            values = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            shapes = set().union(*(self.annotation(part, env) for part in values))
            if outer == "Optional" or (outer == "Union" and any(isinstance(v, ast.Constant) and v.value is None for v in values)):
                return {replace(s, count="0..1") if s.count == "1" else s for s in shapes}
            if outer in {"list", "List", "dict", "Dict", "Mapping", "Sequence", "set", "Set", "Iterable", "Iterator"} or (
                outer in {"tuple", "Tuple"} and any(isinstance(v, ast.Constant) and v.value is Ellipsis for v in values)
            ):
                return {replace(s, count="0..*") for s in shapes}
            if outer in {"type", "Type"}:
                return {replace(s, type_object=True) for s in shapes}
            return shapes
        qualified = self.resolve(dotted(node), env)
        return {Shape(qualified)} if qualified in self.classes else set()


def signature(node):
    args = node.args
    parameters = []
    positional = [*args.posonlyargs, *args.args]
    decorators = {dotted(d).split(".")[-1] for d in node.decorator_list}
    defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults
    for index, (arg, default) in enumerate(zip(positional, defaults)):
        if index == 0 and "staticmethod" not in decorators:
            continue
        kind = Parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else Parameter.POSITIONAL_OR_KEYWORD
        parameters.append(Parameter(arg.arg, kind, default=Parameter.empty if default is None else None))
    if args.vararg:
        parameters.append(Parameter(args.vararg.arg, Parameter.VAR_POSITIONAL))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        parameters.append(Parameter(arg.arg, Parameter.KEYWORD_ONLY, default=Parameter.empty if default is None else None))
    if args.kwarg:
        parameters.append(Parameter(args.kwarg.arg, Parameter.VAR_KEYWORD))
    return Signature(parameters)


def acceptsCalls(required, offered):
    """Check the positional prefixes and keyword names allowed by the protocol."""
    contract = list(required.parameters.values())
    implementation = list(offered.parameters.values())
    positional = {Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD}
    count = sum(p.kind in positional for p in contract)
    if any(p.kind == Parameter.VAR_POSITIONAL for p in contract):
        count = max(count, sum(p.kind in positional for p in implementation)) + 1
    keyword_names = {p.name for p in contract if p.kind in {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}}
    if any(p.kind == Parameter.VAR_KEYWORD for p in contract):
        keyword_names |= set(offered.parameters) | {"__extra_protocol_keyword"}
    for n in range(count + 1):
        args = [None] * n
        consumed = {p.name for p in [p for p in contract if p.kind in positional][:n]}
        required_keys = {p.name for p in contract if p.name in keyword_names and p.name not in consumed
                         and p.kind in {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}
                         and p.default is Parameter.empty}
        for names in [required_keys, *(required_keys | {key} for key in sorted(keyword_names - required_keys))]:
            kwargs = dict.fromkeys(names)
            try:
                required.bind(*args, **kwargs)
            except TypeError:
                continue
            try:
                offered.bind(*args, **kwargs)
            except TypeError:
                return False
    return True


class PythonRelations:
    def __init__(self, root, ignored=()):
        self.symbols = Symbols(root, ignored=ignored)
        self.inheritance = []
        self.bases = defaultdict(list)
        self.methods = {}
        self.fields = defaultdict(set)
        self.constructor_arguments = defaultdict(set)
        self.returns = defaultdict(set)
        self.declared_returns = defaultdict(set)
        self.issues = list(self.symbols.duplicates)
        self.uses = []
        self.holdings = []
        protocols = set()
        for owner, node in self.symbols.classes.items():
            module = owner.rpartition(".")[0]
            env = self.symbols.bindings[module]
            for base in node.bases:
                name = self.symbols.resolve(dotted(base.value if isinstance(base, ast.Subscript) else base), env)
                if name in {"typing.Protocol", "typing_extensions.Protocol"}:
                    protocols.add(owner)
                elif name in self.symbols.classes:
                    self.bases[owner].append((name, self.symbols.location(module, base)))
                elif name.startswith(root.name + ".") or not name:
                    self.issues.append(f"unresolved base {ast.unparse(base)} @ {self.symbols.location(module, base)}")
            for method in node.body:
                if isinstance(method, FUNCTIONS):
                    self.methods[owner, method.name] = method
                    self.declared_returns[owner, method.name] = self.symbols.annotation(method.returns, env)
                    self.returns[owner, method.name] |= self.declared_returns[owner, method.name]

        for owner, bases in self.bases.items():
            for base, location in bases:
                kind = "implementation" if base in protocols and owner not in protocols else "generalization"
                self.inheritance.append(Relation(self.short(owner), self.short(base), kind, "", location))
                if kind == "implementation":
                    self.checkProtocol(owner, base, location)
        self.protocols = protocols
        self.enums = self.enumNames()

        # Solve field and return types across methods without importing production modules.
        # The finite set of (class, multiplicity, type-object) facts only grows.
        while True:
            before = self.factCount()
            self.scan(False)
            if before == self.factCount():
                break
        self.scan(True)
        self.issues.extend(inheritanceIssues(self.inheritance, {self.short(name) for name in self.symbols.classes}))

    @staticmethod
    def short(name):
        return name.rsplit(".", 1)[-1]

    def factCount(self):
        return sum(len(facts) for table in (self.fields, self.returns, self.constructor_arguments)
                   for facts in table.values())

    def ancestors(self, owner, seen=None):
        seen = set() if seen is None else seen
        if owner in seen:
            return
        seen.add(owner)
        yield owner
        for base, _ in self.bases.get(owner, ()):
            yield from self.ancestors(base, seen)

    def lookup(self, table, owner, member):
        for base in self.ancestors(owner):
            if (base, member) in table and table[base, member]:
                return table[base, member]
        return set()

    def checkProtocol(self, owner, protocol, location):
        for base in self.ancestors(protocol):
            node = self.symbols.classes[base]
            for member in node.body:
                if isinstance(member, FUNCTIONS):
                    offered = next((self.methods[candidate, member.name] for candidate in self.ancestors(owner)
                                    if (candidate, member.name) in self.methods), None)
                    if offered and any(isinstance(body, ast.Expr) and isinstance(body.value, ast.Constant)
                                       and body.value.value is Ellipsis for body in offered.body):
                        offered = None
                    if not offered or not acceptsCalls(signature(member), signature(offered)):
                        self.issues.append(f"incompatible protocol member {owner}.{member.name} for {base} @ {location}")
                elif isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
                    name = member.target.id
                    if not any(
                        isinstance(item, ast.AnnAssign) and dotted(item.target) == name
                        or isinstance(item, ast.Attribute) and isinstance(item.ctx, ast.Store)
                        and dotted(item.value) == "self" and item.attr == name
                        or isinstance(item, FUNCTIONS) and item.name == name
                        and any(dotted(dec) == "property" for dec in item.decorator_list)
                        for candidate in self.ancestors(owner) if candidate != base
                        for item in ast.walk(self.symbols.classes[candidate])
                    ):
                        self.issues.append(f"missing protocol field {owner}.{name} for {base} @ {location}")

    def scan(self, report):
        for owner, node in self.symbols.classes.items():
            scope = Scope(self, owner, "<class>", report)
            for item in node.body:
                if isinstance(item, FUNCTIONS):
                    scope.method(item)
                elif isinstance(item, (ast.Assign, ast.AnnAssign)):
                    scope.assignment(item, class_field=True)

    def relations(self, ownership):
        edges = list(self.inheritance)
        issues = list(self.issues)
        holdings = defaultdict(list)
        for edge in self.holdings:
            holdings[edge.left, edge.right, edge.role].append(edge)
        for (left, role, right) in sorted(ownership):
            if (left, right, role) not in holdings:
                issues.append(f"no static holding for exercised ownership role: {left}.{role} -> {right}")
        for (left, right, role), facts in sorted(holdings.items()):
            counts = {fact.right_count for fact in facts}
            # Empty initializer plus later insertion, or None plus later assignment.
            count = "0..*" if "0..*" in counts else "0..1" if "0..1" in counts else "1"
            kind = ownership.get((left, role, right))
            if kind is None and right in self.enums:
                kind = "association"  # A field naming a shared enum member is a reference.
            location = " / ".join(dict.fromkeys(f.location for f in facts))
            edge = Relation(left, right, kind or "unresolved ownership", role, location,
                            "1" if kind == "composition" else "", count)
            if kind is None:
                issues.append(f"missing ownership evidence (part, reference, or exclusive lifecycle): {edge.describe()}")
            edges.append(edge)

        # Accessing a member owned via composition or aggregation is already
        # covered by that whole-part relation and needs no extra dependency.
        owned_pairs = {
            (edge.left, edge.right) for edge in edges
            if edge.kind in {"composition", "aggregation"}
        }
        # Multiple uses within one member are evidence for one dependency role.
        # Different members remain available to match explicit roles on parallel edges.
        groups = defaultdict(list)
        for edge in self.uses:
            if (edge.left, edge.right) in owned_pairs or edge.right in self.enums:
                continue
            groups[edge.left, edge.right, edge.role].append(edge.location)
        for (left, right, role), locations in sorted(groups.items()):
            sites = list(dict.fromkeys(locations))
            location = sites[0] + (f" (+{len(sites) - 1} use sites)" if len(sites) > 1 else "")
            edges.append(Relation(left, right, "dependency", role, location))
        return edges, list(dict.fromkeys(issues))

    def enumNames(self):
        return {
            self.short(owner) for owner in self.symbols.classes
            if any(self.symbols.resolve(dotted(base), self.symbols.bindings[ancestor.rpartition('.')[0]])
                   in {"enum.Enum", "enum.IntEnum", "enum.StrEnum", "enum.Flag", "enum.IntFlag"}
                   for ancestor in self.ancestors(owner) for base in self.symbols.classes[ancestor].bases)
            or self.short(owner) == "Status"
        }


class Scope:
    def __init__(self, scan, owner, member, report, parent=None):
        self.scan = scan
        self.symbols = scan.symbols
        self.owner = owner
        self.module = owner.rpartition(".")[0]
        self.member = member
        self.report = report
        self.env = dict(parent.env if parent else self.symbols.bindings[self.module])
        self.locals = defaultdict(set, parent.locals if parent else {})
        self.receiver = parent.receiver if parent else "self"
        self.class_receiver = parent.class_receiver if parent else False
        self.field_locals = defaultdict(set)
        self.parameter_fields = defaultdict(set)
        self.aliases = defaultdict(set)
        self.insertions = defaultdict(set)
        self.return_annotation = set()
        self.parents = {}

    def method(self, node, nested=False):
        scope = Scope(self.scan, self.owner,
                      f"{self.member}.{node.name}" if nested else node.name, self.report, self)
        scope.analyze(node, nested)

    def name(self, node):
        return self.symbols.resolve(dotted(node), self.env)

    @staticmethod
    def many(shapes):
        return {replace(s, count="0..*") for s in shapes}

    @staticmethod
    def element(shapes):
        return {replace(s, count="1") for s in shapes}

    def value(self, node):
        if isinstance(node, ast.Name):
            if node.id in self.locals:
                return self.locals[node.id]
            if node.id == self.receiver:
                return {Shape(self.owner, type_object=self.class_receiver)}
        if (name := self.name(node)) in self.symbols.classes:
            return {Shape(name, type_object=True)}
        if isinstance(node, ast.Attribute):
            receiver = self.name(node.value)
            if receiver in self.symbols.classes and self.scan.short(receiver) in self.scan.enums:
                if any(isinstance(item, ast.Assign) and any(dotted(t) == node.attr for t in item.targets)
                       for item in self.symbols.classes[receiver].body):
                    return {Shape(receiver)}
            return set().union(*(self.scan.lookup(self.scan.fields, s.target, node.attr)
                                 for s in self.value(node.value)))
        if isinstance(node, ast.IfExp):
            values = self.value(node.body) | self.value(node.orelse)
            if any(isinstance(part, ast.Constant) and part.value is None for part in (node.body, node.orelse)):
                values = {replace(s, count="0..1") if s.count == "1" else s for s in values}
            return values
        if isinstance(node, ast.Subscript):
            return self.element(self.value(node.value))
        if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            nodes = node.values if isinstance(node, ast.Dict) else node.elts
            return self.many(set().union(*(self.value(part) for part in nodes)))
        if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp, ast.DictComp)):
            return self.many(self.value(node.value if isinstance(node, ast.DictComp) else node.elt))
        if isinstance(node, ast.BoolOp):
            return set().union(*(self.value(part) for part in node.values))
        if isinstance(node, ast.Call):
            if node.args and dotted(node.func) in {"list", "dict", "tuple", "set", "reversed", "iter"}:
                return self.many(self.value(node.args[0]))
            if isinstance(node.func, ast.Attribute):
                receiver = self.value(node.func.value)
                if node.func.attr in {"get", "pop", "values", "copy"} and any(s.count == "0..*" for s in receiver):
                    if node.func.attr in {"get", "pop"}:
                        return self.element(receiver)
                    return receiver
                returns = set().union(*(self.scan.lookup(self.scan.returns, s.target, node.func.attr)
                                        for s in receiver if s.count != "0..*"))
                if returns:
                    return returns
            return {replace(s, type_object=False, count="1") for s in self.value(node.func) if s.type_object}
        return set()

    def field(self, node):
        if isinstance(node, ast.Attribute) and dotted(node.value) == self.receiver:
            return node.attr
        return ""

    def addHolding(self, field, shapes, node, operation):
        # A class object in a declaration is a type dependency, not a service instance.
        instances = {s for s in shapes if not s.type_object}
        self.scan.fields[self.owner, field].update(shapes)
        if self.report:
            for shape in sorted(instances, key=lambda s: (s.target, s.count)):
                self.scan.holdings.append(Relation(self.scan.short(self.owner), self.scan.short(shape.target),
                                                   "holding", field, self.where(node, operation),
                                                   right_count=shape.count))

    def where(self, node, operation):
        return f"{self.symbols.location(self.module, node)} {self.member} [{operation}]"

    def use(self, shapes, node, operation):
        if self.report:
            for target in sorted({s.target for s in shapes} - {self.owner}):
                self.scan.uses.append(Relation(self.scan.short(self.owner), self.scan.short(target),
                                               "dependency", self.member.split('.')[0], self.where(node, operation)))

    def assignment(self, node, class_field=False):
        annotation = self.symbols.annotation(node.annotation, self.env) if isinstance(node, ast.AnnAssign) else set()
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = node.value
        for target in targets:
            self.bind(target, value, annotation, node, class_field)

    def bind(self, target, value, annotation, node, class_field=False):
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)):
                for left, right in zip(target.elts, value.elts):
                    self.bind(left, right, set(), node, class_field)
            return
        shapes = annotation or self.value(value)
        field = dotted(target) if class_field and isinstance(target, ast.Name) else self.field(target)
        if isinstance(target, ast.Subscript) and (field := self.field(target.value)):
            shapes = self.many(shapes)
        if field:
            self.addHolding(field, shapes, node, "annotation" if annotation else "assignment")
            for origin in self.origins(value):
                self.parameter_fields[origin].add(field)
        elif isinstance(target, ast.Name):
            self.locals[target.id].update(shapes)
            self.aliases[target.id].update(self.origins(value) - {target.id})
            alias = self.name(value)
            self.env[target.id] = alias if alias in self.symbols.classes or alias in self.symbols.modules else None
        elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
            name = target.value.id
            self.locals[name].update(self.many(shapes))
            self.aliases[name].update(self.origins(value) - {name})

    def origins(self, value):
        if isinstance(value, ast.Name):
            return {value.id, *self.aliases[value.id]}
        if isinstance(value, ast.IfExp):
            return self.origins(value.body) | self.origins(value.orelse)
        if isinstance(value, ast.Call) and dotted(value.func) in {"list", "dict", "tuple", "set"} and value.args:
            return self.origins(value.args[0])
        return set()

    def analyze(self, node, nested):
        nodes = list(scopedNodes(node))
        self.parents = {child: parent for parent in nodes for child in ast.iter_child_nodes(parent)}
        args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        # Python makes a stored name local to the entire function, even when
        # an enclosing function has a binding with the same spelling.
        for item in nodes:
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                self.locals[item.id] = set()
                self.env[item.id] = None
        if not nested and args and not any(dotted(d).endswith("staticmethod") for d in node.decorator_list):
            self.receiver = args[0].arg
            self.class_receiver = any(dotted(d).endswith("classmethod") for d in node.decorator_list)
            self.locals.pop(self.receiver, None)
        # Annotations resolve in the defining scope. Local imports additionally
        # provide bindings for postponed annotations and method bodies.
        for item in nodes:
            if isinstance(item, IMPORTS):
                self.env.update(self.symbols.imports(self.module, item))
        self.return_annotation = self.symbols.annotation(node.returns, self.env)
        for arg in args:
            if arg.arg != self.receiver:
                self.locals[arg.arg] = self.symbols.annotation(arg.annotation, self.env)
                if arg.annotation is None and not nested and node.name == "__init__":
                    self.locals[arg.arg].update(self.scan.constructor_arguments[self.owner, arg.arg])
                self.env[arg.arg] = None

        for item in nodes:
            if isinstance(item, (ast.For, ast.comprehension)):
                if (field := self.field(item.iter)) and isinstance(item.target, ast.Name):
                    self.field_locals[item.target.id].add(field)

        # Precollect guard types before evaluating assignments. Optionality comes
        # from annotations, a None default, or a field's own None assignment.
        optional = {a.arg for a, default in zip([*node.args.posonlyargs, *node.args.args][-len(node.args.defaults):],
                                               node.args.defaults) if isinstance(default, ast.Constant) and default.value is None}
        optional |= {a.arg for a, default in zip(node.args.kwonlyargs, node.args.kw_defaults)
                     if isinstance(default, ast.Constant) and default.value is None}
        optional |= {part.left.id for part in nodes if isinstance(part, ast.Compare)
                     and isinstance(part.left, ast.Name)
                     and any(isinstance(v, ast.Constant) and v.value is None for v in part.comparators)}
        subclass_constraints = defaultdict(set)
        for item in nodes:
            if not isinstance(item, ast.Call) or dotted(item.func) not in {"isinstance", "issubclass"} or len(item.args) != 2:
                continue
            subject, constraint = item.args
            kind = "issubclass" == dotted(item.func)
            shapes = self.testTypes(constraint, kind)
            if isinstance(subject, ast.Name) and subject.id != self.receiver:
                if kind:
                    subclass_constraints[subject.id].update(shapes)
                    continue
                annotated = self.locals[subject.id]
                fresh = {s for s in shapes if s.target not in {old.target for old in annotated}}
                self.locals[subject.id].update(replace(s, count="0..1") if subject.id in optional else s for s in fresh)
                for field in self.field_locals[subject.id]:
                    known = self.scan.fields[self.owner, field]
                    general = {shape for shape in shapes if not any(
                        old.target != shape.target and old.target in self.scan.ancestors(shape.target) for old in known
                    )}
                    self.addHolding(field, self.many(general), item, "container element guard")
            elif field := self.field(subject):
                known = self.scan.fields[self.owner, field]
                if not known:
                    self.addHolding(field, shapes, item, "field guard")
                elif self.report:
                    # Retain the guard evidence even after it seeded the fixed point.
                    self.addHolding(field, {old for old in known if any(s.target == old.target for s in shapes)},
                                    item, "field guard")

        # Prefer actual class values from assignments (e.g. a dispatch table).
        # A subclass constraint bounds an otherwise unknown value, but cannot
        # add the tested base itself to a set of known constructor targets.
        self.propagateLocals(nodes)
        for name, constraints in subclass_constraints.items():
            if not self.locals[name]:
                self.locals[name].update(constraints)
        self.propagateLocals(nodes)

        self.reportUses(node, args, nodes, nested)

    def propagateLocals(self, nodes):
        # Local aliases and loop elements may precede a use in AST visit order.
        for _ in range(len(nodes) + 1):
            before = sum(map(len, self.locals.values()))
            for item in nodes:
                if isinstance(item, (ast.Assign, ast.AnnAssign)):
                    self.assignment(item)
                elif isinstance(item, (ast.For, ast.comprehension)) and isinstance(item.target, ast.Name):
                    self.locals[item.target.id].update(self.element(self.value(item.iter)))
                elif isinstance(item, ast.NamedExpr):
                    self.bind(item.target, item.value, set(), item)
                elif isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and item.args:
                    if item.func.attr in {"append", "extend", "add", "update"}:
                        if isinstance(item.func.value, ast.Name):
                            local = item.func.value.id
                            if local in self.locals:
                                self.locals[local].update(self.many(self.value(item.args[0])))
                        elif field := self.field(item.func.value):
                            self.addHolding(field, self.many(self.value(item.args[0])), item, "container write")
                            for origin in self.origins(item.args[0]):
                                self.parameter_fields[origin].add(field)
                            self.insertions[item.args[0]].add(field)
                    elif dotted(item.func) == "object.__setattr__" and len(item.args) == 3:
                        receiver, attr, value = item.args
                        if dotted(receiver) == self.receiver and isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                            self.addHolding(attr.value, self.value(value), item, "object field write")
                            self.insertions[value].add(attr.value)
            if before == sum(map(len, self.locals.values())):
                break

    def reportUses(self, node, args, nodes, nested):
        for arg in args:
            self.use(self.withoutHeld(arg.arg, self.symbols.annotation(arg.annotation, self.env)), arg, "parameter annotation")
        self.use({s for s in self.return_annotation if not self.returnedField(nodes, s)}, node, "return annotation")
        for item in nodes:
            if isinstance(item, FUNCTIONS):
                self.method(item, nested=True)
            elif isinstance(item, ast.Return) and item.value is not None:
                values = self.value(item.value)
                if not nested and not self.return_annotation:
                    # An unannotated class factory returning its own family
                    # exposes the family type to callers. Its concrete builds
                    # remain dependencies of the factory method itself.
                    values = {replace(s, target=self.owner) if not s.type_object
                              and self.owner in self.scan.ancestors(s.target) else s for s in values}
                    self.scan.returns[self.owner, self.member].update(values)
                if not nested and not self.field(item.value):
                    self.use({s for s in values if (not self.return_annotation or s in self.return_annotation)
                              and not self.stored(item.value, s.target, nodes)}, item, "return value")
            elif isinstance(item, ast.Call):
                self.call(item, nodes)
            elif isinstance(item, ast.AnnAssign) and not self.field(item.target):
                self.use(self.symbols.annotation(item.annotation, self.env), item, "local annotation")
            elif isinstance(item, ast.Attribute) and not isinstance(item.ctx, ast.Store):
                if any(isinstance(parent, ast.Call) and parent.func is item for parent in nodes):
                    continue
                qualified = self.name(item.value)
                if (qualified in self.symbols.classes and not self.stored(item, qualified, nodes)
                        and not self.comparesHeldEnum(item, qualified, nodes)):
                    self.use({Shape(qualified)}, item, "class member")

    def comparesHeldEnum(self, member, target, nodes):
        if self.scan.short(target) not in self.scan.enums:
            return False
        for node in nodes:
            if not isinstance(node, ast.Compare):
                continue
            operands = [node.left, *node.comparators]
            if len(operands) != 2:
                continue
            left, right = operands
            for field_expr, constant in ((left, right), (right, left)):
                if constant is not member and not (
                    isinstance(constant, (ast.Tuple, ast.Set, ast.List)) and member in constant.elts
                ):
                    continue
                field = self.field(field_expr)
                if field and any(shape.target == target for shape in self.scan.fields[self.owner, field]):
                    return True
        return False

    def returnedField(self, nodes, shape):
        returns = [item.value for item in nodes if isinstance(item, ast.Return)]
        return bool(returns) and all(self.field(value) and shape in self.value(value) for value in returns)

    def withoutHeld(self, parameter, shapes):
        held = set().union(*(self.scan.fields[self.owner, name] for name in self.parameter_fields[parameter]))
        return {s for s in shapes if not any(s.target == h.target for h in held)}

    def testTypes(self, node, type_object=False):
        if isinstance(node, ast.Tuple):
            return set().union(*(self.testTypes(part, type_object) for part in node.elts))
        qualified = self.name(node)
        return {Shape(qualified, type_object=type_object)} if qualified in self.symbols.classes else set()

    def stored(self, expr, target, nodes):
        if any(s.target == target for name in self.insertions[expr] for s in self.scan.fields[self.owner, name]):
            return True
        if isinstance(expr, ast.Name) and not self.withoutHeld(expr.id, {Shape(target)}):
            return True
        for item in nodes:
            if not isinstance(item, (ast.Assign, ast.AnnAssign)) or item.value is None:
                continue
            # Only suppress the operation which produces the held value. A
            # class call nested in a different constructor is an independent use.
            eligible = {item.value}
            if isinstance(item.value, ast.IfExp):
                eligible.update((item.value.body, item.value.orelse))
            if expr not in eligible:
                continue
            for destination in item.targets if isinstance(item, ast.Assign) else [item.target]:
                field = self.field(destination.value if isinstance(destination, ast.Subscript) else destination)
                if field and any(s.target == target for s in self.scan.fields[self.owner, field]):
                    return True
                if isinstance(destination, ast.Name) and not self.withoutHeld(destination.id, {Shape(target)}):
                    return True
        return False

    def receiverTypes(self, expr):
        # A loop variable may dispatch to unrelated methods with the same name.
        # Narrow only inside a positive guard, before any possible reassignment.
        types = self.value(expr)
        if not isinstance(expr, ast.Name):
            return types
        child = expr
        while (parent := self.parents.get(child)) is not None:
            if isinstance(parent, ast.If) and child in parent.body:
                test = parent.test
                if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
                    test = test.values[0]
                if (isinstance(test, ast.Call) and dotted(test.func) == "isinstance"
                        and len(test.args) == 2 and dotted(test.args[0]) == expr.id):
                    guarded = self.testTypes(test.args[1])
                    if guarded and not any(
                        isinstance(part, ast.Name) and part.id == expr.id and isinstance(part.ctx, ast.Store)
                        and part.lineno <= expr.lineno for stmt in parent.body for part in ast.walk(stmt)
                    ):
                        return guarded
                    break
            child = parent
        return types

    def call(self, item, nodes):
        function = dotted(item.func)
        if function in {"isinstance", "issubclass"} and len(item.args) == 2:
            subject, constraint = item.args
            shapes = self.testTypes(constraint)
            if self.report:
                for shape in shapes:
                    if shape.target in self.scan.protocols and any(
                        shape.target not in self.scan.ancestors(actual.target) for actual in self.value(subject)
                        if actual.target != shape.target
                    ):
                        self.scan.issues.append(f"unresolved structural protocol use @ {self.where(item, ast.unparse(item))}")
            if isinstance(subject, ast.Name):
                shapes = self.withoutHeld(subject.id, shapes)
                if self.field_locals[subject.id]:
                    shapes = {s for s in shapes if not any(s.target == held.target
                              for field in self.field_locals[subject.id] for held in self.scan.fields[self.owner, field])}
            elif field := self.field(subject):
                shapes = self.withoutHeldField(field, shapes)
            self.use(shapes, item, "type test")
            return
        if isinstance(item.func, ast.Attribute):
            receiver = self.receiverTypes(item.func.value)
            field = self.field(item.func.value)
            # Instance methods on a field navigate its existing relation. Calls
            # through an imported class or a resolved factory use another class.
            self.use({s for s in receiver if s.type_object}, item, "class method")
            if not field and receiver:
                owners = {s.target for s in receiver if not s.type_object
                          and self.scan.lookup(self.scan.methods, s.target, item.func.attr)}
                if not self.field_locals[dotted(item.func.value)]:
                    self.use({Shape(owner) for owner in owners}, item, "resolved instance method")
                for owner in owners:
                    self.usePassedArguments(owner, item)
            declared = set().union(*(self.scan.lookup(self.scan.declared_returns, s.target, item.func.attr)
                                     for s in receiver))
            for shape in declared:
                if not self.stored(item, shape.target, nodes) and not field:
                    self.use({shape}, item, "declared call result")
        for shape in self.value(item.func):
            if not shape.type_object:
                continue
            if not shape.count == "0..*":
                self.feedConstructor(shape.target, item)
            if not self.stored(item, shape.target, nodes):
                self.use({shape}, item, "construction")
        if self.report and function == "getattr" and len(item.args) >= 2:
            base = self.name(item.args[0])
            dynamic = not self.literalStrings(item.args[1], nodes)
            metadata = any(isinstance(node, ast.Call) and dotted(node.func) == "getattr"
                           and len(node.args) >= 2 and node.args[0] is item
                           and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
                           and node.args[1].value.startswith("__") and node.args[1].value.endswith("__")
                           for node in nodes)
            if dynamic and not metadata and (base in self.symbols.modules or self.value(item.args[0])):
                # A bounded class lookup can be resolved by its explicit
                # subclass guard. Other reflective lookups remain unproved.
                destinations = [target.id for node in nodes if isinstance(node, ast.Assign) and node.value is item
                                for target in node.targets if isinstance(target, ast.Name)]
                if not any(any(s.type_object for s in self.locals[name]) for name in destinations):
                    self.scan.issues.append(f"unresolved dynamic project lookup @ {self.where(item, ast.unparse(item))}")

    def feedConstructor(self, owner, call):
        constructor = self.scan.methods.get((owner, "__init__"))
        if not constructor:
            return
        for arg, actual in self.boundArguments(constructor, call):
            # The receiver has a definite lexical type. A flow-insensitive
            # union of arbitrary argument values cannot safely be propagated
            # across constructors (for example after fluent setters/getters).
            if arg.annotation is None and dotted(actual) == self.receiver:
                self.scan.constructor_arguments[owner, arg.arg].update(self.value(actual))

    def usePassedArguments(self, owner, call):
        method = self.scan.lookup(self.scan.methods, owner, call.func.attr)
        for arg, actual in self.boundArguments(method, call):
            if self.field(actual):
                continue
            method_owner = next(candidate for candidate in self.scan.ancestors(owner)
                                if self.scan.methods.get((candidate, call.func.attr)) is method)
            env = self.symbols.bindings[method_owner.rpartition('.')[0]]
            declared = self.symbols.annotation(arg.annotation, env)
            inferred = self.value(actual)
            self.use({s for s in declared if any(v.target == s.target for v in inferred)}, actual,
                     "passed typed value")

    @staticmethod
    def boundArguments(method, call):
        arguments = method.args
        decorators = {dotted(node).rsplit('.', 1)[-1] for node in method.decorator_list}
        offset = 0 if "staticmethod" in decorators else 1
        positional = [*arguments.posonlyargs, *arguments.args][offset:]
        named = {arg.arg: arg for arg in [*arguments.args, *arguments.kwonlyargs]}
        bindings = []
        for arg, actual in zip(positional, call.args):
            if isinstance(actual, ast.Starred):
                break
            bindings.append((arg, actual))
        bindings.extend((named[kw.arg], kw.value) for kw in call.keywords if kw.arg in named)
        return bindings

    def literalStrings(self, expr, nodes):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            parts = [self.literalStrings(part, nodes) for part in expr.elts]
            return set().union(*parts) if all(parts) else set()
        if isinstance(expr, ast.Name):
            for node in nodes:
                if isinstance(node, (ast.For, ast.comprehension)) and dotted(node.target) == expr.id:
                    if isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)):
                        return self.literalStrings(node.iter, ())
        return set()

    def withoutHeldField(self, field, shapes):
        return {s for s in shapes if not any(s.target == held.target for held in self.scan.fields[self.owner, field])}


def compareRelations(model, source):
    """Match exact pairs first, then diagnose conflicts and unmatched evidence."""
    actual = list(source)
    expected = list(model.relations)
    issues = list(model.issues)
    issues.extend(inheritanceIssues(expected, model.classes))
    generalization_parents = defaultdict(set)
    held_targets = defaultdict(set)
    owned_targets = defaultdict(set)
    for edge in source:
        if edge.kind == "generalization":
            generalization_parents[edge.left].add(edge.right)
        elif edge.kind in {"composition", "aggregation", "association"}:
            held_targets[edge.left].add(edge.right)
            if edge.kind in {"composition", "aggregation"}:
                owned_targets[edge.left].add(edge.right)

    def strictAncestors(name):
        ancestors = set()
        stack = list(generalization_parents.get(name, ()))
        while stack:
            parent = stack.pop()
            if parent == name or parent in ancestors:
                continue
            ancestors.add(parent)
            stack.extend(generalization_parents.get(parent, ()))
        return ancestors

    def vassalTargets(name):
        """Parts owned directly or transitively through any held member."""
        vassals = set()
        stack = []
        for owner in (name, *strictAncestors(name)):
            for direct in held_targets.get(owner, ()):
                if direct in owned_targets.get(owner, ()):
                    vassals.add(direct)
                stack.append(direct)
        seen = set(stack)
        while stack:
            current = stack.pop()
            for child in owned_targets.get(current, ()):
                vassals.add(child)
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        return vassals

    matched_dependencies = set()
    matched_model_dependencies = []

    def orient(expected_edge, actual_edge):
        if (expected_edge.left, expected_edge.right) == (actual_edge.left, actual_edge.right):
            return actual_edge
        if (expected_edge.left, expected_edge.right) == (actual_edge.right, actual_edge.left) and (
            not expected_edge.directed and not actual_edge.directed
        ):
            return replace(actual_edge, left=actual_edge.right, right=actual_edge.left,
                           left_count=actual_edge.right_count, right_count=actual_edge.left_count)
        return None

    def counts(edge, counterpart):
        normal = {"*": "0..*", "0..0": "0", "1..1": "1"}
        return all(not declared or normal.get(declared, declared) == normal.get(found, found)
                   for declared, found in ((edge.left_count, counterpart.left_count),
                                           (edge.right_count, counterpart.right_count)))

    def role(edge, candidate):
        label = re.match(r"[A-Za-z_]\w*", edge.role)
        if not label:
            return None
        token = label[0]
        names = {member.lstrip("_") for member in model.members.get(edge.left, ())}
        if token.lstrip("_") == candidate.role.lstrip("_"):
            return True
        if token.lstrip("_") in names or re.match(r"[A-Za-z_]\w*\(", edge.role):
            return False
        return None

    def match(stage):
        for edge in expected[:]:
            candidates = []
            for candidate in actual:
                same_direction = orient(edge, candidate)
                same_kind = edge.kind == candidate.kind
                if stage < 3 and (same_direction is None or edge.directed != candidate.directed):
                    continue
                if stage < 2 and not same_kind:
                    continue
                if stage == 3:
                    reversed_endpoints = (edge.left, edge.right) == (candidate.right, candidate.left)
                    if not same_kind or not (reversed_endpoints or (
                        same_direction is not None and edge.directed != candidate.directed
                    )):
                        continue
                match_role = role(edge, candidate)
                if match_role is False and stage < 3:
                    continue
                if stage == 0 and (match_role is not True or not counts(edge, same_direction)):
                    continue
                if stage == 1 and not counts(edge, same_direction):
                    continue
                if stage == 2 and not same_kind and candidate.kind == "dependency" and edge.kind != "dependency":
                    continue
                candidates.append((candidate, match_role))
            exact = [candidate for candidate, is_role in candidates if is_role is True]
            candidates = exact or [candidate for candidate, _ in candidates]
            if not candidates:
                continue
            # A prose dependency can summarize several use sites. Preserve
            # distinct field roles and reserve explicit member roles first.
            if len(candidates) > 1 and (edge.kind != "dependency" or any(c.kind != "dependency" for c in candidates)):
                continue
            chosen = candidates[0]
            expected.remove(edge)
            actual.remove(chosen)
            if stage <= 1 and edge.kind == "dependency" and chosen.kind == "dependency":
                matched_dependencies.add((edge.left, edge.right))
                matched_model_dependencies.append(edge)
            if stage <= 1 and edge.kind == "dependency" and not exact:
                for candidate in candidates[1:]:
                    actual.remove(candidate)
            if stage >= 2 and chosen.kind != "unresolved ownership":
                difference = "direction" if stage == 3 else "kind" if edge.kind != chosen.kind else "multiplicity"
                issues.append(f"{difference} mismatch: model {edge.describe()} | Python {chosen.describe()}")

    def coveredDependency(edge):
        if edge.kind != "dependency":
            return False
        if edge.right in vassalTargets(edge.left):
            return True
        left_ancestors = strictAncestors(edge.left)
        right_ancestors = strictAncestors(edge.right)
        # Rule 1a: base class dispatching to its own subclass needs no reverse edge.
        if edge.left in right_ancestors:
            return True
        # Rule 1b & Rule 2: a matched dependency from self or an ancestor to
        # target or an ancestor covers this subclass/subtype dependency.
        for sup in (edge.left, *left_ancestors):
            for base in (edge.right, *right_ancestors):
                if (sup, base) != (edge.left, edge.right) and (sup, base) in matched_dependencies:
                    return True
        return False

    for stage in range(4):
        match(stage)
    for edge in matched_model_dependencies:
        if coveredDependency(edge):
            warnings.warn(f"redundant model dependency: {edge.describe()}", UserWarning, stacklevel=2)
    issues.extend(f"model-only: {edge.describe()}" for edge in expected)
    for edge in actual:
        if edge.kind != "unresolved ownership" and not coveredDependency(edge):
            issues.append(f"Python-only: {edge.describe()}")
    return issues
