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
    # Map local alias -> resolved module prefix (e.g., {"recorder": "recorder", "svc": "recorder.service"})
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
        if prefix == "recorder.cli" or (prefix == "recorder" and attrs and attrs[0] == "cli"):
            key = (node.lineno, full_chain)
            if key not in seen_cli:
                seen_cli.add(key)
                cli_hits.append(f"{src_mod}:{node.lineno} -> {full_chain}")
    return priv_hits, cli_hits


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
        forbidden = {"recorder.backend", "recorder.supervisor", "recorder.source", "recorder.service", "recorder.cli"}
        self.assertEqual(ledger_deps & forbidden, set(), f"Ledger must not depend on {ledger_deps & forbidden}")

    def test_desktop_ui_presentation_layer_never_imports_recorder(self):
        edges = _collect_internal_imports()
        ui_modules = (
            "desktop.window",
            "desktop.dialogs",
            "desktop.watch_bridge",
            "desktop.widgets",
            "desktop.theme",
            "desktop.icons",
        )
        violations: list[str] = []
        for mod in ui_modules:
            self.assertIn(mod, edges, f"Expected UI module {mod} to exist")
            for dst, _, ln, _ in edges[mod]:
                if dst == "recorder" or dst.startswith("recorder."):
                    violations.append(f"{mod}:{ln} -> {dst}")
        self.assertEqual(
            violations,
            [],
            f"Layer-5 UI modules must talk through desktop.services, never recorder.*: {violations}",
        )

    def test_desktop_and_recorder_internals_never_import_recorder_cli(self):
        edges = _collect_internal_imports()
        violations = [
            f"{src}:{ln} -> {dst}"
            for src, lst in edges.items()
            if src != "recorder.cli"
            for dst, _, ln, _ in lst
            if dst == "recorder.cli" or dst.startswith("recorder.cli.")
        ]
        for src_mod, path in _iter_module_files():
            if src_mod == "recorder.cli":
                continue
            rel = path.relative_to(ROOT)
            _, cli_attrs = _find_recorder_attr_violations_in_source(
                src_mod, path.read_text(encoding="utf-8"), rel.parent.parts
            )
            violations.extend(cli_attrs)
        self.assertEqual(violations, [], f"Modules must depend on recorder.service, not recorder.cli: {violations}")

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

        # 4. Chained attribute access on recorder modules (e.g. recorder.service._x / recorder.cli._media_root) is caught.
        chained_src = (
            "import recorder.service\n"
            "import recorder as rec\n"
            "x = recorder.service._x\n"
            "y = rec.cli._media_root({})\n"
            "z = rec.cli.record()\n"
        )
        priv_chained, cli_chained = _find_recorder_attr_violations_in_source(
            "desktop.probe", chained_src, ("desktop",)
        )
        self.assertTrue(any("recorder.service._x" in h for h in priv_chained), priv_chained)
        self.assertTrue(any("recorder.cli._media_root" in h for h in priv_chained), priv_chained)
        self.assertTrue(any("recorder.cli.record" in h for h in cli_chained), cli_chained)

    def test_service_patch_intercepts_cli_subcommands_and_monitor_once(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from unittest.mock import patch

        from recorder import cli, service

        calls: list[tuple] = []

        def fake_record(cfg, mode, episode, preferred="main", **kwargs):
            calls.append((mode, episode, preferred, kwargs.get("automatic")))
            return {"verify": {"exit_code": 0, "status": "VERIFIED"}}

        fake_client = SimpleNamespace(list_on_air=lambda: [{"episode_id": "18326"}])
        out = io.StringIO()
        with patch.object(service, "record", side_effect=fake_record), contextlib.redirect_stdout(out):
            rc = cli.cmd_record_live({}, 18326, "main")
            payload, mon_rc = cli.monitor_once({}, [18326], client=fake_client)
        self.assertEqual(rc, 0)
        self.assertEqual(mon_rc, 0)
        self.assertEqual(payload["status"], "CHECKED")
        self.assertEqual(calls, [("live", 18326, "main", None), ("live", 18326, "main", True)])

    def test_backward_compatible_reexports_preserved(self):
        from desktop import runtime
        from recorder import backend, cli, evidence, naming, policy, service, source, supervisor, util

        self.assertIs(naming._FileLock, util.FileLock)
        self.assertIs(source._clean_iso_timestamp, util.clean_iso_timestamp)
        self.assertIs(evidence._clean_bound, util.clean_iso_timestamp)
        self.assertIs(backend.clean_transient, util.clean_transient)
        self.assertIs(supervisor.SupervisorConfig, policy.SupervisorConfig)
        self.assertIs(supervisor.effective_streamlink_timeouts, policy.effective_streamlink_timeouts)
        self.assertIs(supervisor.validate_segment_timeout, policy.validate_segment_timeout)
        self.assertIs(supervisor.validate_thread_count, policy.validate_thread_count)
        self.assertIs(runtime._AUTH_ERROR_MESSAGES, runtime.AUTH_ERROR_MESSAGES)
        self.assertIs(cli.record, service.record)
        self.assertIs(cli.monitor_once, service.monitor_once)
        self.assertIs(cli.load_config, service.load_config)
        self.assertIs(cli.tools_root, service.tools_root)
        self.assertIs(cli.make_tokens, service.make_tokens)
        self.assertIs(cli.make_source, service.make_source)
        self.assertIs(cli.make_supervisor_cfg, service.make_supervisor_cfg)
        self.assertIs(cli.numeric_episode, service.numeric_episode)
        self.assertIs(cli._media_root, service.media_root)
        self.assertIs(cli._auth_path, service.auth_path)
        self.assertIs(cli._fmt_bytes, service.format_bytes)
        self.assertIs(cli._request, service.build_request)


if __name__ == "__main__":
    unittest.main()
