"""AST-level architecture boundary and dependency hygiene tests (Wave A)."""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("recorder", "desktop")


def _iter_module_files() -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    for pkg in PACKAGES:
        for path in sorted((ROOT / pkg).rglob("*.py")):
            rel = path.relative_to(ROOT)
            if "__pycache__" in rel.parts:
                continue
            if path.name == "__init__.py":
                mod_name = ".".join(rel.parent.parts)
            else:
                mod_name = ".".join(rel.with_suffix("").parts)
            items.append((mod_name, path))
    return items


def _resolve_import_from(pkg_parts: tuple[str, ...], level: int, module: str) -> str | None:
    """Resolve absolute target module for an ImportFrom node."""
    mod_parts = [p for p in module.split(".") if p] if module else []
    if level > 0:
        drop = level - 1
        if drop > len(pkg_parts):
            return None
        anchor = list(pkg_parts[: len(pkg_parts) - drop])
        target_parts = anchor + mod_parts
    else:
        target_parts = mod_parts
    return ".".join(target_parts) if target_parts else None


def _collect_imports_from_source(
    source: str, pkg_parts: tuple[str, ...]
) -> list[tuple[str, list[str], int, bool]]:
    """Parse Python source and return [(dst_mod, imported_names, lineno, in_function)]."""
    tree = ast.parse(source)
    found: list[tuple[str, list[str], int, bool]] = []

    def record(node: ast.AST, in_func: bool) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in PACKAGES:
                    tail = alias.name.rsplit(".", 1)[-1]
                    found.append((alias.name, [tail], node.lineno, in_func))
        elif isinstance(node, ast.ImportFrom):
            dst = _resolve_import_from(pkg_parts, node.level or 0, node.module or "")
            if not dst:
                return
            top = dst.split(".")[0]
            if top not in PACKAGES:
                return
            if dst in PACKAGES:
                for alias in node.names:
                    found.append((f"{dst}.{alias.name}", [alias.name], node.lineno, in_func))
            else:
                found.append((dst, [alias.name for alias in node.names], node.lineno, in_func))

    def walk(node: ast.AST, in_func: bool = False) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            record(node, in_func)
        nested = in_func or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for child in ast.iter_child_nodes(node):
            walk(child, nested)

    walk(tree)
    return found


def _collect_module_imports(src_mod: str, path: Path) -> list[tuple[str, list[str], int, bool]]:
    rel = path.relative_to(ROOT)
    return _collect_imports_from_source(path.read_text(encoding="utf-8"), rel.parent.parts)


def _collect_internal_imports() -> dict[str, list[tuple[str, list[str], int, bool]]]:
    """Return {src_mod: [(dst_mod, imported_names, lineno, in_function)]}."""
    return {src_mod: _collect_module_imports(src_mod, path) for src_mod, path in _iter_module_files()}


def _find_cycles(edges: dict[str, list[tuple[str, list[str], int, bool]]]) -> list[list[str]]:
    adj = {m: sorted({dst for dst, _, _, _ in lst}) for m, lst in edges.items()}
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    cycles: list[list[str]] = []

    def dfs(u: str, path: list[str]) -> None:
        state[u] = 1
        for v in adj.get(u, ()):
            if v not in adj:
                continue
            if state.get(v, 0) == 1:
                cycles.append(path[path.index(v) :] + [v])
            elif state.get(v, 0) == 0:
                dfs(v, path + [v])
        state[u] = 2

    for mod in sorted(adj):
        if state.get(mod, 0) == 0:
            dfs(mod, [mod])
    return cycles


def _find_reverse_recorder_imports(
    edges: dict[str, list[tuple[str, list[str], int, bool]]]
) -> list[str]:
    return [
        f"{src}:{ln} -> {dst}"
        for src, lst in edges.items()
        if src == "recorder" or src.startswith("recorder.")
        for dst, _, ln, _ in lst
        if dst == "desktop" or dst.startswith("desktop.")
    ]


def _find_private_imports(
    edges: dict[str, list[tuple[str, list[str], int, bool]]]
) -> list[str]:
    violations: list[str] = []
    for src, lst in edges.items():
        for dst, names, ln, _ in lst:
            bad_names = [n for n in names if n.startswith("_") and not n.startswith("__")]
            bad_segs = [s for s in dst.split(".") if s.startswith("_") and not s.startswith("__")]
            if bad_names:
                for name in bad_names:
                    violations.append(f"{src}:{ln} -> {dst}.{name}")
            elif bad_segs:
                violations.append(f"{src}:{ln} -> {dst}")
    return violations


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_no_circular_dependencies(self):
        edges = _collect_internal_imports()
        cycles = _find_cycles(edges)
        self.assertEqual(cycles, [], f"Circular dependencies detected: {cycles}")

    def test_recorder_never_imports_desktop(self):
        edges = _collect_internal_imports()
        violations = _find_reverse_recorder_imports(edges)
        self.assertEqual(violations, [], f"Reverse recorder -> desktop imports: {violations}")

    def test_no_cross_module_private_symbol_imports(self):
        edges = _collect_internal_imports()
        violations = _find_private_imports(edges)
        self.assertEqual(violations, [], f"Cross-module private imports: {violations}")

    def test_no_lazy_internal_imports_in_packages(self):
        edges = _collect_internal_imports()
        violations = [
            f"{src}:{ln} -> {dst} ({names})"
            for src, lst in edges.items()
            for dst, names, ln, in_func in lst
            if in_func
        ]
        self.assertEqual(violations, [], f"Function-local internal imports hide cycles: {violations}")

    def test_leaf_modules_have_zero_internal_dependencies(self):
        edges = _collect_internal_imports()
        leaf_modules = (
            "recorder.util",
            "recorder.child_job",
            "recorder.policy",
            "desktop.live_watch",
            "desktop.theme",
            "desktop.windows",
        )
        for mod in leaf_modules:
            with self.subTest(module=mod):
                self.assertIn(mod, edges)
                self.assertEqual(edges[mod], [], f"Leaf module {mod} must have zero internal imports")

    def test_ledger_does_not_depend_on_execution_or_cli_layers(self):
        edges = _collect_internal_imports()
        ledger_deps = {dst for dst, _, _, _ in edges["recorder.ledger"]}
        forbidden = {"recorder.backend", "recorder.supervisor", "recorder.source", "recorder.cli"}
        self.assertEqual(ledger_deps & forbidden, set(), f"Ledger must not depend on {ledger_deps & forbidden}")

    def test_scanner_catches_multilevel_relative_and_package_private_imports(self):
        # 1. Multi-level relative import from recorder.foo -> desktop.window must be caught.
        edges_rev = {
            "recorder.foo": _collect_imports_from_source(
                "from ..desktop.window import Window\nfrom ..desktop import app\n",
                ("recorder",),
            ),
            "desktop.window": [],
            "desktop.app": [],
        }
        self.assertEqual(
            _find_reverse_recorder_imports(edges_rev),
            ["recorder.foo:1 -> desktop.window", "recorder.foo:2 -> desktop.app"],
        )

        # 2. Subpackage multi-level relative import forms a cycle and is detected.
        edges_cyc = {
            "recorder.sub.a": _collect_imports_from_source("from ..b import x\n", ("recorder", "sub")),
            "recorder.b": _collect_imports_from_source("from .sub.a import y\n", ("recorder",)),
        }
        self.assertEqual(_find_cycles(edges_cyc), [["recorder.b", "recorder.sub.a", "recorder.b"]])

        # 3. Package-root private import and bare private module import are both caught.
        edges_priv = {
            "desktop.foo": _collect_imports_from_source(
                "from recorder import _private_fn\nimport recorder._secret\nfrom . import _helper\n",
                ("desktop",),
            ),
        }
        priv_hits = _find_private_imports(edges_priv)
        self.assertEqual(len(priv_hits), 3, priv_hits)

    def test_backward_compatible_reexports_preserved(self):
        from desktop import runtime
        from recorder import backend, evidence, naming, policy, source, supervisor, util

        self.assertIs(naming._FileLock, util.FileLock)
        self.assertIs(source._clean_iso_timestamp, util.clean_iso_timestamp)
        self.assertIs(evidence._clean_bound, util.clean_iso_timestamp)
        self.assertIs(backend.clean_transient, util.clean_transient)
        self.assertIs(supervisor.SupervisorConfig, policy.SupervisorConfig)
        self.assertIs(supervisor.effective_streamlink_timeouts, policy.effective_streamlink_timeouts)
        self.assertIs(supervisor.validate_segment_timeout, policy.validate_segment_timeout)
        self.assertIs(supervisor.validate_thread_count, policy.validate_thread_count)
        self.assertIs(runtime._AUTH_ERROR_MESSAGES, runtime.AUTH_ERROR_MESSAGES)


if __name__ == "__main__":
    unittest.main()
