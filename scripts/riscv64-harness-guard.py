#!/usr/bin/env python3
"""Refuse a riscv64 build if anything loads the target runtime by default.

The target runtime (mistralai.vibe.harness, PyPI dist mistralai-vibe-harness)
ships a compiled module and wheels for x86_64, aarch64, macOS and Windows only,
with no sdist, so the riscv64 build drops it. That is safe only while no code
path that runs by default imports it, so this script decides that statically
from the sources under vibe/ and the local harness. Run from the repo root.

Since v3.2.0, vibe/app_server/_target_*.py import it at module level. They are
reached only through:
  - imports under ``if TYPE_CHECKING:``, which never run;
  - function-local imports listed in ALLOWED_LAZY, which sit on the target
    runtime, used only when ``experimental_target_runtime`` is set (default
    False) or a Session stored by a run that had it set is reopened.

The script fails when:
  - a module outside TARGET_ONLY can no longer be imported without the harness
    (a module-level import chain reaches it);
  - a function-local import reaches it from anywhere not in ALLOWED_LAZY;
  - ``experimental_target_runtime`` no longer defaults to False, or
    TargetRuntimeHost is constructed anywhere but the one reviewed place.
Any of these means upstream changed the shape this relies on: re-review it.

With --import-check, it also imports every module it judged safe, which must
then run in an environment where the harness is not installed.

Exit 0: safe to build. 1: refuse. 2: could not analyse (fail closed).
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
import re
import sys
import traceback

HARNESS = "mistralai.vibe.harness"
ROOTS = (Path("vibe"), Path("harness/runtimes/python/python"))
TARGET_ONLY = re.compile(r"^vibe\.app_server\._target_[a-z_]+$")
# (importing module, enclosing function), reviewed against v3.2.0.
ALLOWED_LAZY = {
    ("vibe.app_server._target_runtime", "TargetRuntimeHost._loaded"),
    ("vibe.app_server._session_api_commands", "SessionApiCommands.for_target"),
}
HOST_CLASS = "TargetRuntimeHost"
HOST_SITE = ("vibe.app_server._unified_harness_backend_adapter", "_runtime_host")
FLAG_FILE = Path("vibe/core/config/vibe_schema.py")
FLAG = "experimental_target_runtime"
VIBE_MODULE = re.compile(r"vibe(\.\w+)+")

# (imported name, "top" | "typecheck" | "lazy", enclosing qualname, line)
Found = tuple[str, str, str, int]


class AnalysisError(Exception):
    """A source could not be read or parsed: the result would be unsound."""


def is_harness(name: str) -> bool:
    return name == HARNESS or name.startswith(HARNESS + ".")


def on_harness_path(missing: str) -> bool:
    """Whether a missing module is the harness or a package only it provides.

    With the harness absent, Python names the first missing package on the
    path (mistralai.vibe), not the module that was asked for. A missing
    top-level ``mistralai`` is a different problem and does not count.
    """
    return is_harness(missing) or ("." in missing and HARNESS.startswith(missing + "."))


def is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


class Imports(ast.NodeVisitor):
    """Every import in a module, tagged 'top', 'typecheck' or 'lazy'."""

    def __init__(self, module: str, is_pkg: bool) -> None:
        parts = module.split(".")
        self.package = parts if is_pkg else parts[:-1]
        self.found: list[Found] = []
        self.calls: list[tuple[str, str, int]] = []
        self.scope: list[str] = []
        self.funcs = 0
        self.typecheck = 0

    def _add(self, name: str, line: int) -> None:
        if self.typecheck:
            kind = "typecheck"
        else:
            kind = "lazy" if self.funcs else "top"
        self.found.append((name, kind, ".".join(self.scope), line))

    def visit_If(self, node: ast.If) -> None:
        if not is_type_checking(node.test):
            self.generic_visit(node)
            return
        self.typecheck += 1
        for child in node.body:
            self.visit(child)
        self.typecheck -= 1
        for child in node.orelse:
            self.visit(child)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.funcs += 1
        self.generic_visit(node)
        self.funcs -= 1
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.funcs += 1
        self.generic_visit(node)
        self.funcs -= 1

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._add(alias.name, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            keep = len(self.package) - (node.level - 1)
            base = self.package[:keep] if keep > 0 else []
            mod = ".".join(base + ([node.module] if node.module else []))
        else:
            mod = node.module or ""
        self._add(mod, node.lineno)
        for alias in node.names:
            self._add(f"{mod}.{alias.name}", node.lineno)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        callee = getattr(func, "id", None) or getattr(func, "attr", None)
        if callee in {"import_module", "__import__"} and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                self._add(arg.value, node.lineno)
        if callee:
            self.calls.append((callee, ".".join(self.scope), node.lineno))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        # A dotted vibe module name as a string (lazy-import tables) counts as
        # an import of it. Harness-named strings are annotation keys, not
        # import targets, and the pattern does not match them.
        if isinstance(node.value, str) and VIBE_MODULE.fullmatch(node.value):
            self._add(node.value, node.lineno)


def parse(path: Path) -> ast.Module:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), str(path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise AnalysisError(f"{path}: cannot read or parse ({exc})") from exc


def load_modules() -> dict[str, tuple[Path, Imports]]:
    modules: dict[str, tuple[Path, Imports]] = {}
    for root in ROOTS:
        if not root.is_dir():
            raise AnalysisError(f"{root}: missing")
        base = Path() if root.parts[0] == "vibe" else root
        for path in sorted(root.rglob("*.py")):
            parts = list(path.relative_to(base).with_suffix("").parts)
            is_pkg = parts[-1] == "__init__"
            name = ".".join(parts[:-1] if is_pkg else parts)
            visitor = Imports(name, is_pkg)
            visitor.visit(parse(path))
            modules[name] = (path, visitor)
    return modules


def executed(name: str, known: set[str]) -> set[str]:
    """Known modules that importing `name` executes: it and its parents."""
    parts = name.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)} & known


def harness_dependent(modules: dict[str, tuple[Path, Imports]]) -> set[str]:
    """Modules that cannot be imported without the harness."""
    known = set(modules)
    blocked = {
        mod
        for mod, (_, v) in modules.items()
        if any(kind == "top" and is_harness(n) for n, kind, _, _ in v.found)
    }
    changed = True
    while changed:
        changed = False
        for mod, (_, v) in modules.items():
            if mod not in blocked and any(
                kind == "top" and executed(n, known) & blocked
                for n, kind, _, _ in v.found
            ):
                blocked.add(mod)
                changed = True
    return blocked


def chain_problems(
    modules: dict[str, tuple[Path, Imports]], blocked: set[str]
) -> list[str]:
    known = set(modules)
    problems = [
        f"{modules[mod][0]}: needs {HARNESS} at import time "
        "(module-level chain), outside the target runtime"
        for mod in sorted(blocked)
        if not TARGET_ONLY.match(mod)
    ]
    for mod, (path, v) in sorted(modules.items()):
        if mod in blocked:
            continue
        for name, kind, func, line in v.found:
            reaches = is_harness(name) or executed(name, known) & blocked
            if kind == "lazy" and reaches and (mod, func) not in ALLOWED_LAZY:
                problems.append(
                    f"{path}:{line}: {func or '<lambda>'} imports {name}, "
                    "which needs the harness, and is not in ALLOWED_LAZY"
                )
    return problems


def gate_problems(modules: dict[str, tuple[Path, Imports]]) -> list[str]:
    problems = []
    sites = [
        (mod, func.rsplit(".", 1)[-1], f"{path}:{line}")
        for mod, (path, v) in modules.items()
        for callee, func, line in v.calls
        if callee == HOST_CLASS
    ]
    if [(mod, func) for mod, func, _ in sites] != [HOST_SITE]:
        where = ", ".join(loc for _, _, loc in sites) or "nowhere"
        problems.append(
            f"{HOST_CLASS} is constructed at {where}, expected only in {HOST_SITE}"
        )
    default = None
    for node in ast.walk(parse(FLAG_FILE)):
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == FLAG
            and isinstance(node.value, ast.Call)
        ):
            for kw in node.value.keywords:
                if kw.arg == "default" and isinstance(kw.value, ast.Constant):
                    default = kw.value.value
    if default is not False:
        problems.append(f"{FLAG_FILE}: {FLAG} default is {default!r}, expected False")
    return problems


def import_check(modules: dict[str, tuple[Path, Imports]], blocked: set[str]) -> int:
    """Import every module judged safe; count those that need the harness."""
    failed = skipped = 0
    for mod in sorted(m for m in modules if m.startswith("vibe") and m not in blocked):
        try:
            importlib.import_module(mod)
        except ModuleNotFoundError as exc:
            # With the harness absent, Python names the first missing package
            # on its path, e.g. mistralai.vibe, not the module asked for.
            if on_harness_path(exc.name or ""):
                failed += 1
                print(f"  {mod}: imports {exc.name} at runtime")
                traceback.print_exc(limit=-3)
            else:
                skipped += 1
                print(f"  {mod}: skipped, {exc.name} missing (not the harness)")
        except Exception as exc:
            # Unrelated import-time failures are not this check's question.
            skipped += 1
            print(f"  {mod}: skipped, {type(exc).__name__}: {exc}")
    print(f"import check: {failed} harness failures, {skipped} modules skipped")
    return failed


def main() -> int:
    try:
        modules = load_modules()
        blocked = harness_dependent(modules)
        problems = chain_problems(modules, blocked) + gate_problems(modules)
    except AnalysisError as exc:
        print(f"cannot analyse: {exc}")
        return 2
    if problems:
        print(f"The riscv64 build drops {HARNESS}, and that is no longer safe:")
        for problem in problems:
            print(f"  {problem}")
        return 1
    if "--import-check" in sys.argv[1:] and import_check(modules, blocked):
        return 1
    print(
        f"{HARNESS} is needed only by {len(blocked)} target-runtime modules, "
        f"reached through {len(ALLOWED_LAZY)} reviewed lazy imports behind "
        f"{FLAG}=False"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
