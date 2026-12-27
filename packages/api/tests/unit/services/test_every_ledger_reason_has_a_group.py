"""Every reason the code writes to the ledger has one group (R9-094).

The group decides whether a charge counts as background work. A reason without one would
count as nothing, silently, so the code itself is read here: every call that ends in a ledger
row, in every package that can write one.
"""

from __future__ import annotations

import ast
from pathlib import Path

from persona_api.services.background_limit import LEDGER_GROUPS

#: The ledger itself: whatever is passed to one of these as ``reason`` becomes a row.
_WRITERS = frozenset(
    {
        "deduct",
        "deduct_idempotent",
        "capture_up_to",
        "capture_up_to_idempotent",
        "grant_idempotent",
        "grant_payg_lot_idempotent",
        "refund",
        "reset_allowance_idempotent",
        "take_back",
    }
)
_UNREADABLE = "?"


class _Reasons:
    """Finds what the code passes to the ledger as ``reason``.

    It starts at the ledger's own functions and follows a reason back through every function
    that only hands it on (``bill_background_llm(surface=...)``, ``TurnCharger(reason=...)``),
    until it reaches the words. A reason it cannot read is reported, never skipped.
    """

    def __init__(self, sources: list[Path]) -> None:
        self._trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in sources}
        self._constants: dict[str, dict[Path, str]] = {}
        self._calls: list[tuple[ast.Call, list[ast.AST], Path]] = []
        for path, tree in self._trees.items():
            for node in tree.body:
                self._remember_constant(node, path)
            self._collect(tree, [], path)

    def _remember_constant(self, node: ast.stmt, path: Path) -> None:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    self._constants.setdefault(target.id, {})[path] = value.value

    def _collect(self, node: ast.AST, scopes: list[ast.AST], path: Path) -> None:
        if isinstance(node, ast.Call):
            self._calls.append((node, scopes, path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scopes = [*scopes, node]
        for child in ast.iter_child_nodes(node):
            self._collect(child, scopes, path)

    def find(self) -> dict[str, set[str]]:
        """Each reason (up to its first colon) and the files that write it."""
        found: dict[str, set[str]] = {}
        todo = [(name, "reason") for name in _WRITERS]
        done: set[tuple[str, str]] = set()
        while todo:
            sink = todo.pop()
            if sink in done:
                continue
            done.add(sink)
            name, keyword = sink
            for call, scopes, path in self._calls:
                if not _calls(call, name):
                    continue
                for passed in (kw.value for kw in call.keywords if kw.arg == keyword):
                    texts, handed_on = self._read(passed, scopes, path)
                    todo.extend(handed_on)
                    for text in texts:
                        found.setdefault(text.split(":", 1)[0], set()).add(path.name)
        return found

    def _read(
        self, node: ast.expr, scopes: list[ast.AST], path: Path
    ) -> tuple[set[str], list[tuple[str, str]]]:
        """The texts ``node`` can be, or the functions it was handed to."""
        if isinstance(node, ast.Constant):
            return {str(node.value)}, []
        if isinstance(node, ast.IfExp):
            return self._read_all([node.body, node.orelse], scopes, path)
        if isinstance(node, ast.JoinedStr):
            return self._read_joined(node, scopes, path)
        if isinstance(node, ast.Name):
            return self._read_name(node.id, scopes, path)
        if isinstance(node, ast.Attribute):
            return self._read_attribute(node, scopes, path)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            returned = [
                r.value
                for f in ast.walk(self._trees[path])
                if isinstance(f, ast.FunctionDef) and f.name == node.func.attr
                for r in ast.walk(f)
                if isinstance(r, ast.Return) and r.value is not None
            ]
            if returned:
                return self._read_all(returned, scopes, path)
        return {f"{_UNREADABLE}{path.name}:{node.lineno}"}, []

    def _read_all(
        self, nodes: list[ast.expr], scopes: list[ast.AST], path: Path
    ) -> tuple[set[str], list[tuple[str, str]]]:
        texts: set[str] = set()
        handed_on: list[tuple[str, str]] = []
        for node in nodes:
            more, sinks = self._read(node, scopes, path)
            texts |= more
            handed_on += sinks
        return texts, handed_on

    def _read_joined(
        self, node: ast.JoinedStr, scopes: list[ast.AST], path: Path
    ) -> tuple[set[str], list[tuple[str, str]]]:
        """An f-string, as far as its first colon: what follows is how it was priced."""
        texts, handed_on = {""}, []
        for part in node.values:
            value = part.value if isinstance(part, ast.FormattedValue) else part
            more, sinks = self._read(value, scopes, path)  # type: ignore[arg-type]
            handed_on += sinks
            if not more:  # handed on whole: its callers say the words
                return set(), handed_on
            texts = {text + extra for text in texts for extra in more}
            if all(":" in text for text in texts):
                break
        return texts, handed_on

    def _read_name(
        self, name: str, scopes: list[ast.AST], path: Path
    ) -> tuple[set[str], list[tuple[str, str]]]:
        functions = [s for s in scopes if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for function in reversed(functions):
            assigned = _assigned(function, name)
            if assigned:
                return self._read_all(assigned, scopes, path)
            parameters = _parameters(function)
            if name in parameters:
                at = scopes.index(function)
                owner = scopes[at - 1] if at and function.name == "__init__" else function
                sink = (owner.name, name)  # type: ignore[attr-defined]
                given = parameters[name]
                texts, sinks = self._read(given, scopes, path) if given else (set(), [])
                return texts, [*sinks, sink]
        if name in self._constants:  # this file's own, else the one it was imported from
            known = self._constants[name]
            return {known[path]} if path in known else set(known.values()), []
        return {f"{_UNREADABLE}{path.name}:{name}"}, []

    def _read_attribute(
        self, node: ast.Attribute, scopes: list[ast.AST], path: Path
    ) -> tuple[set[str], list[tuple[str, str]]]:
        """``self._reason``: what the class was built with. ``priced.reason``: what every
        object of that shape was built with in this file."""
        for scope in reversed(scopes):
            if isinstance(scope, ast.ClassDef) and isinstance(node.value, ast.Name):
                if node.value.id != "self":
                    break
                for function in scope.body:
                    if isinstance(function, ast.FunctionDef) and function.name == "__init__":
                        for value in _assigned(function, node.attr, on_self=True):
                            return self._read(value, [scope, function], path)
        built = [
            (kw.value, call_scopes)
            for call, call_scopes, call_path in self._calls
            if call_path == path and isinstance(call.func, ast.Name) and call.func.id[:1].isupper()
            for kw in call.keywords
            if kw.arg == node.attr
        ]
        if not built:
            return {f"{_UNREADABLE}{path.name}:{node.lineno}"}, []
        texts: set[str] = set()
        handed_on: list[tuple[str, str]] = []
        for value, call_scopes in built:
            more, sinks = self._read(value, call_scopes, path)
            texts |= more
            handed_on += sinks
        return texts, handed_on


def _calls(call: ast.Call, name: str) -> bool:
    """``name(...)``, ``x.name(...)``, ``_name(...)`` or ``to_thread(x.name, ...)``."""
    for func in (call.func, *call.args[:1]):
        called = getattr(func, "attr", None) or getattr(func, "id", None)
        if called is not None and called.lstrip("_") == name.lstrip("_"):
            return True
    return False


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, ast.expr | None]:
    given: dict[str, ast.expr | None] = {
        arg.arg: None for arg in (*function.args.posonlyargs, *function.args.args)
    }
    given.update(
        (arg.arg, default)
        for arg, default in zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True)
    )
    return given


def _assigned(
    function: ast.FunctionDef | ast.AsyncFunctionDef, name: str, *, on_self: bool = False
) -> list[ast.expr]:
    """What ``name`` (or ``self.name``) is set to inside ``function``."""
    values = []
    for node in ast.walk(function):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            called = target.attr if on_self and isinstance(target, ast.Attribute) else None
            if not on_self and isinstance(target, ast.Name):
                called = target.id
            if called == name:
                values.append(node.value)
    return values


def _ledger_reasons() -> dict[str, set[str]]:
    packages = Path(__file__).resolve().parents[4]
    sources = [
        path
        for package in ("api", "connectors", "core", "runtime", "voice")
        for path in (packages / package / "src").rglob("*.py")
    ]
    assert len(sources) > 500, "the scan does not see the code"
    return _Reasons(sources).find()


def test_every_ledger_reason_has_a_group() -> None:
    """A new reason needs a group, and a group nobody writes any more goes away.

    A failure here means: add the reason to ``LEDGER_GROUPS`` and, when a person can see it in
    Usage, to ``packages/web/src/lib/usage-surfaces.ts``.
    """
    found = _ledger_reasons()

    assert not [reason for reason in found if reason.startswith(_UNREADABLE)]
    assert found.keys() - LEDGER_GROUPS.keys() == set(), found
    assert LEDGER_GROUPS.keys() - found.keys() == set()


def test_a_reason_the_scan_has_to_follow_is_found(tmp_path: Path) -> None:
    """The scan itself: words, a constant, a branch, and a reason handed on twice."""
    source = tmp_path / "somewhere.py"
    source.write_text(
        """
_HERE = "by_constant"

def bill(policy, *, surface, basis):
    policy.capture_up_to_idempotent(reason=f"{surface}:{basis}")

def pass_on(policy, *, label):
    bill(policy, surface=label, basis="x")

class Charger:
    def __init__(self, *, reason="by_default"):
        self._reason = reason

    def go(self, policy):
        policy.deduct(reason=self._reason)

def work(policy, late):
    pass_on(policy, label="handed_on")
    policy.deduct(reason=_HERE)
    policy.refund(reason=f"{'late' if late else 'early'}_refund:why")
    Charger(reason="by_hand").go(policy)
    policy.deduct(reason=unknown())
""",
        encoding="utf-8",
    )
    found = _Reasons([source]).find().keys()

    assert {r for r in found if not r.startswith(_UNREADABLE)} == {
        "handed_on",
        "by_constant",
        "late_refund",
        "early_refund",
        "by_default",
        "by_hand",
    }
    assert len([r for r in found if r.startswith(_UNREADABLE)]) == 1
