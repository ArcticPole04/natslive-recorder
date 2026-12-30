"""AST-level architecture boundary and dependency hygiene tests for V2."""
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


def _unwind_attribute_chain(node: ast.Attribute) -> tuple[str, list[str]] | None:
    """Unwind `a.b.c` into ('a', ['b', 'c']); return None if root is not a Name."""
    attrs: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        attrs.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    attrs.reverse()
    return cur.id, attrs


def _find_recorder_attr_violations_in_source(
    src_mod: str, source: str, pkg_parts: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """Return (private_attr_violations, cli_attr_violations) for a module's source."""
    tree = ast.parse(source)
    recorder_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "recorder" or alias.name.startswith("recorder."):
                    if alias.asname:
                        recorder_aliases[alias.asname] = alias.name
                    else:
                        recorder_aliases["recorder"] = "recorder"
        elif isinstance(node, ast.ImportFrom):
            dst = _resolve_import_from(pkg_parts, node.level or 0, node.module or "")
            if dst == "recorder":
                for alias in node.names:
                    recorder_aliases[alias.asname or alias.name] = f"recorder.{alias.name}"

    priv_hits: list[str] = []
    cli_hits: list[str] = []
    seen_priv: set[tuple[int, str]] = set()
    seen_cli: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        unwound = _unwind_attribute_chain(node)
        if unwound is None:
            continue
        root_name, attrs = unwound
        prefix = recorder_aliases.get(root_name)
        if not prefix:
            continue
        full_chain = f"{prefix}.{'.'.join(attrs)}"
        if any(a.startswith("_") and not a.startswith("__") for a in attrs):
            key = (node.lineno, full_chain)
            if key not in seen_priv:
                seen_priv.add(key)
                priv_hits.append(f"{src_mod}:{node.lineno} -> {full_chain}")
        if (
            prefix in ("recorder.cli", "recorder.commands")
            or (prefix == "recorder" and attrs and attrs[0] in ("cli", "commands"))
        ):
            key = (node.lineno, full_chain)
            if key not in seen_cli:
                seen_cli.add(key)
                cli_hits.append(f"{src_mod}:{node.lineno} -> {full_chain}")
    return priv_hits, cli_hits


def _find_backend_db_access_in_source(src_mod: str, source: str) -> list[str]:
    """Return violations where code accesses `backend.db` or `*.backend.db` attributes."""
    tree = ast.parse(source)
    hits: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or node.attr != "db":
            continue
        val = node.value
        if isinstance(val, ast.Attribute) and val.attr == "backend":
            fallback = "*.backend.db"
        elif isinstance(val, ast.Name) and val.id == "backend":
            fallback = "backend.db"
        else:
            continue
        unwound = _unwind_attribute_chain(node)
        label = f"{unwound[0]}.{'.'.join(unwound[1])}" if unwound is not None else fallback
        hits.add((node.lineno, label))
    return [f"{src_mod}:{lineno} -> {label}" for lineno, label in sorted(hits)]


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

    def test_l0_util_has_zero_internal_dependencies(self):
        edges = _collect_internal_imports()
        self.assertIn("recorder.util", edges)
        self.assertEqual(edges["recorder.util"], [], "L0 leaf recorder.util must have zero internal imports")

    def test_l1_pure_logic_layer_boundaries(self):
        edges = _collect_internal_imports()
        forbidden = {
            "recorder.db",
            "recorder.api",
            "recorder.hls",
            "recorder.remux",
            "recorder.orchestrator",
            "recorder.diagnostics",
            "recorder.commands",
            "recorder.cli",
        }
        for mod in ("recorder.naming", "recorder.retry", "recorder.metadata"):
            with self.subTest(module=mod):
                self.assertIn(mod, edges)
                deps = {dst for dst, _, _, _ in edges[mod]}
                self.assertEqual(deps & forbidden, set(), f"{mod} must not depend on {deps & forbidden}")

    def test_db_does_not_depend_on_upper_layers(self):
        edges = _collect_internal_imports()
        self.assertIn("recorder.db", edges)
        db_deps = {dst for dst, _, _, _ in edges["recorder.db"]}
        forbidden = {
            "recorder.api",
            "recorder.hls",
            "recorder.remux",
            "recorder.orchestrator",
            "recorder.diagnostics",
            "recorder.commands",
            "recorder.cli",
        }
        self.assertEqual(db_deps & forbidden, set(), f"recorder.db must not depend on {db_deps & forbidden}")

    def test_desktop_presentation_layer_never_imports_recorder(self):
        edges = _collect_internal_imports()
        desktop_modules = sorted(
            mod for mod in edges if (mod == "desktop" or mod.startswith("desktop.")) and mod != "desktop.services"
        )
        self.assertTrue(desktop_modules, "Expected desktop presentation modules to be discovered")
        violations: list[str] = []
        for mod in desktop_modules:
            for dst, _, ln, _ in edges[mod]:
                if dst == "recorder" or dst.startswith("recorder."):
                    violations.append(f"{mod}:{ln} -> {dst}")
        self.assertEqual(
            violations,
            [],
            f"L5 desktop presentation modules must go through desktop.services, never recorder.*: {violations}",
        )

    def test_desktop_ui_never_accesses_backend_db_directly(self):
        violations: list[str] = []
        for src_mod, path in _iter_module_files():
            if not (src_mod == "desktop" or src_mod.startswith("desktop.")) or src_mod == "desktop.services":
                continue
            violations.extend(_find_backend_db_access_in_source(src_mod, path.read_text(encoding="utf-8")))
        self.assertEqual(
            violations,
            [],
            f"L5 desktop UI modules must go through desktop.services instead of accessing backend.db directly: {violations}",
        )

    def test_internals_never_import_cli_or_commands(self):
        edges = _collect_internal_imports()
        forbidden = ("recorder.cli", "recorder.commands")
        violations = [
            f"{src}:{ln} -> {dst}"
            for src, lst in edges.items()
            if src != "recorder.cli"
            for dst, _, ln, _ in lst
            if any(dst == f or dst.startswith(f"{f}.") for f in forbidden)
        ]
        for src_mod, path in _iter_module_files():
            if src_mod == "recorder.cli":
                continue
            rel = path.relative_to(ROOT)
            _, cli_attrs = _find_recorder_attr_violations_in_source(
                src_mod, path.read_text(encoding="utf-8"), rel.parent.parts
            )
            violations.extend(cli_attrs)
        self.assertEqual(violations, [], f"Modules must not import recorder.cli/recorder.commands: {violations}")

    def test_desktop_never_accesses_private_recorder_module_attributes(self):
        violations: list[str] = []
        for src_mod, path in _iter_module_files():
            if not (src_mod == "desktop" or src_mod.startswith("desktop.")):
                continue
            rel = path.relative_to(ROOT)
            priv_attrs, _ = _find_recorder_attr_violations_in_source(
                src_mod, path.read_text(encoding="utf-8"), rel.parent.parts
            )
            violations.extend(priv_attrs)
        self.assertEqual(violations, [], f"Desktop must not access private recorder module attrs: {violations}")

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

        # 4. Chained attribute access on recorder modules is caught.
        chained_src = (
            "import recorder.commands\n"
            "import recorder as rec\n"
            "x = recorder.commands._x\n"
            "y = rec.cli._media_root({})\n"
            "z = rec.commands.main()\n"
        )
        priv_chained, cli_chained = _find_recorder_attr_violations_in_source(
            "desktop.probe", chained_src, ("desktop",)
        )
        self.assertTrue(any("recorder.commands._x" in h for h in priv_chained), priv_chained)
        self.assertTrue(any("recorder.cli._media_root" in h for h in priv_chained), priv_chained)
        self.assertTrue(any("recorder.commands.main" in h for h in cli_chained), cli_chained)

        # 5. Direct backend.db attribute access in UI code is caught.
        db_src = (
            "a = self.backend.db.list_jobs()\n"
            "b = win.backend.db\n"
            "c = backend.db.get_setting('k')\n"
            "ok1 = self.db.list_jobs()\n"
            "ok2 = services.db\n"
        )
        db_hits = _find_backend_db_access_in_source("desktop.probe", db_src)
        self.assertEqual(
            db_hits,
            [
                "desktop.probe:1 -> self.backend.db",
                "desktop.probe:2 -> win.backend.db",
                "desktop.probe:3 -> backend.db",
            ],
        )

    def test_thin_cli_entrypoint(self):
        from recorder import cli, commands

        self.assertIs(cli.main, commands.main)

    def test_zero_assert_statements_in_production_packages(self):
        """Production packages (recorder/ and desktop/) must never rely on `assert` (python -O strips them)."""
        violations: list[str] = []
        for mod_name, path in _iter_module_files():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    violations.append(f"{mod_name}:{node.lineno}")
        self.assertEqual(
            violations,
            [],
            f"Found ast.Assert in production modules (stripped under python -O): {violations}",
        )

    def test_recorder_package_all_exports_importable(self):
        import importlib
        import recorder

        exported = list(getattr(recorder, "__all__", ()))
        self.assertTrue(exported)
        for stale in ("source", "supervisor", "verify"):
            self.assertNotIn(stale, exported)
        for name in exported:
            mod = importlib.import_module(f"recorder.{name}")
            self.assertIsNotNone(mod)


if __name__ == "__main__":
    unittest.main()
