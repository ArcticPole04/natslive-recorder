"""Build the standalone Windows portable package (PyInstaller --onedir ZIP + SHA256SUMS)."""
from __future__ import annotations

import argparse
import hashlib
import marshal
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_EXCLUDED_MODULES: tuple[str, ...] = (
    "tkinter",
    "_tkinter",
    "unittest",
    "pydoc",
    "doctest",
    "test",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtConcurrent",
    "PySide6.QtDataVisualization",
    "PySide6.QtDBus",
    "PySide6.QtDesigner",
    "PySide6.QtGraphs",
    "PySide6.QtGraphsWidgets",
    "PySide6.QtHelp",
    "PySide6.QtHttpServer",
    "PySide6.QtLocation",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNfc",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtPrintSupport",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialBus",
    "PySide6.QtSerialPort",
    "PySide6.QtSpatialAudio",
    "PySide6.QtSql",
    "PySide6.QtStateMachine",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtUiTools",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
    "PySide6.QtXml",
)

_REQUIRED_BUNDLE_ASSETS: tuple[str, ...] = (
    "desktop/assets/watch.html",
    "desktop/assets/watch.css",
    "desktop/assets/watch.js",
    "desktop/assets/hls.light.min.js",
    "desktop/assets/icons/dismiss.svg",
    "desktop/assets/icons/window_minimize.svg",
    "desktop/assets/icons/window_maximize.svg",
    "desktop/assets/icons/window_restore.svg",
    "desktop/assets/icons/chevron_down_light.svg",
    "desktop/assets/icons/chevron_down_dark.svg",
)

_TOOLS_README = """FFmpeg 放置说明（便携模式可选）
================================

NATSLIVE Recorder 支持通过以下任意一种方式自动找到 FFmpeg / FFprobe：

1. 推荐（系统安装）：在 PowerShell 执行：
       winget install Gyan.FFmpeg
   安装完成后重启本程序即可自动识别。

2. 便携放置（不改系统环境）：
   将 ffmpeg.exe 与 ffprobe.exe 直接放到当前 tools\\ 目录下，
   或将官方解压后的 ffmpeg-*\\bin\\ 整体放到 tools\\ 目录下，
   程序启动时会自动检测并优先使用。

3. 手动指定：
   启动软件后点击右上角齿轮 ->「设置 -> 高级」，直接浏览选择 ffmpeg.exe。
"""

_PREVIEW_CMD = '@echo off\r\nstart "" "%~dp0NATSLIVE.exe" --preview %*\r\n'


def _read_version() -> str:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ver = str(data.get("project", {}).get("version") or "").strip()
    if not ver:
        raise RuntimeError("Missing [project].version in pyproject.toml")
    return ver


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


_FORBIDDEN_BUNDLE_DIRS: frozenset[str] = frozenset(
    {".natslive-data", ".natslive_staging", "private_inputs", "recordings"}
)
_FORBIDDEN_BUNDLE_NAMES: frozenset[str] = frozenset(
    {"auth.json", "app.sqlite", "desktop.lock", ".env"}
)
_FORBIDDEN_BUNDLE_SUFFIXES: frozenset[str] = frozenset(
    {".sqlite", ".sqlite-wal", ".sqlite-shm", ".log", ".key", ".pem", ".p12"}
)
_GENERIC_USERNAMES: frozenset[str] = frozenset({"root", "user", "test", "admin", "runner"})


def _build_host_leak_needles(
    *,
    username: str | None = None,
    hostname: str | None = None,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> list[tuple[str, str]]:
    """Return labeled lowercase host-identifying strings that must never appear in release bundles."""
    raw_user = (
        username
        if username is not None
        else (os.environ.get("USERNAME") or os.environ.get("USER") or "")
    ).strip()
    raw_host = (hostname if hostname is not None else socket.gethostname()).strip()
    raw_root = repo_root if repo_root is not None else REPO_ROOT
    raw_home = home_dir if home_dir is not None else Path.home()
    root_path = raw_root.resolve()
    home_path = raw_home.resolve()

    needles: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(label: str, value: str) -> None:
        low = value.strip().lower()
        if len(low) < 4 or low in seen:
            return
        seen.add(low)
        needles.append((label, low))

    if raw_user and raw_user.lower() not in _GENERIC_USERNAMES:
        _add("host_username", raw_user)
    if raw_host:
        _add("host_name", raw_host)
    for label, path_obj in (
        ("local_repo_path", raw_root),
        ("local_repo_path", root_path),
        ("local_home_path", raw_home),
        ("local_home_path", home_path),
    ):
        _add(label, str(path_obj))
        _add(label, path_obj.as_posix())
    return needles


def _scan_code_object(
    co: object,
    origin: str,
    needles: list[tuple[str, str]],
    findings: list[str],
) -> None:
    fn = str(getattr(co, "co_filename", "") or "").lower()
    if fn:
        for label, needle in needles:
            if needle in fn:
                findings.append(f"{origin}:co_filename leaked {label}")
    for const in getattr(co, "co_consts", ()):
        if hasattr(const, "co_filename"):
            _scan_code_object(const, origin, needles, findings)
        elif isinstance(const, str):
            low = const.lower()
            for label, needle in needles:
                if needle in low:
                    findings.append(f"{origin}:co_const leaked {label}")


def scan_bundle_for_host_leaks(
    bundle_dir: Path,
    *,
    username: str | None = None,
    hostname: str | None = None,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> list[str]:
    """Audit a portable bundle for private files, host usernames, hostnames, and local build paths.

    Returns a list of secret-free violation descriptions (empty list means clean).
    """
    bundle_dir = bundle_dir.resolve()
    needles = _build_host_leak_needles(
        username=username,
        hostname=hostname,
        repo_root=repo_root,
        home_dir=home_dir,
    )
    byte_needles: list[tuple[str, bytes, bytes]] = [
        (label, needle.encode("utf-8"), needle.encode("utf-16le")) for label, needle in needles
    ]
    findings: list[str] = []

    for path in sorted(bundle_dir.rglob("*")):
        rel = path.relative_to(bundle_dir)
        rel_posix = rel.as_posix()
        parts_low = [p.lower() for p in rel.parts]
        if any(p in _FORBIDDEN_BUNDLE_DIRS for p in parts_low):
            findings.append(f"{rel_posix}: forbidden private directory")
            continue
        if not path.is_file():
            continue
        name_low = path.name.lower()
        if (
            name_low in _FORBIDDEN_BUNDLE_NAMES
            or path.suffix.lower() in _FORBIDDEN_BUNDLE_SUFFIXES
            or name_low.startswith(("auth_state", "cookies"))
        ):
            findings.append(f"{rel_posix}: forbidden private/runtime file")
            continue

        for label, needle in needles:
            if needle in rel_posix.lower():
                findings.append(f"{rel_posix}: path leaked {label}")

        raw = path.read_bytes()
        raw_low = raw.lower()
        for label, utf8_b, utf16_b in byte_needles:
            if utf8_b in raw_low or utf16_b in raw_low:
                findings.append(f"{rel_posix}: binary/text content leaked {label}")

    base_lib = bundle_dir / "_internal" / "base_library.zip"
    if base_lib.is_file():
        with zipfile.ZipFile(base_lib) as zf:
            for member in zf.namelist():
                if not member.endswith(".pyc"):
                    continue
                payload = zf.read(member)
                if len(payload) <= 16:
                    continue
                try:
                    co = marshal.loads(payload[16:])
                except Exception:
                    continue
                _scan_code_object(co, f"base_library.zip:{member}", needles, findings)

    exe = bundle_dir / "NATSLIVE.exe"
    if exe.is_file():
        try:
            from PyInstaller.archive.readers import CArchiveReader
        except Exception:
            CArchiveReader = None  # type: ignore[assignment]
        if CArchiveReader is not None:
            try:
                carch = CArchiveReader(str(exe))
            except Exception:
                carch = None
            if carch is not None:
                for entry_name, entry in carch.toc.items():
                    typ = entry[-1]
                    if typ in ("s", b"s"):
                        try:
                            co = marshal.loads(carch.extract(entry_name))
                        except Exception:
                            continue
                        _scan_code_object(co, f"NATSLIVE.exe:{entry_name}", needles, findings)
                    elif typ in ("z", b"z"):
                        try:
                            pyz = carch.open_embedded_archive(entry_name)
                        except Exception:
                            continue
                        for mod_name in pyz.toc:
                            try:
                                co = marshal.loads(pyz.extract(mod_name))
                            except Exception:
                                continue
                            _scan_code_object(co, f"PYZ:{mod_name}", needles, findings)

    return findings


_KEEP_QT_TRANSLATION_SUFFIXES: tuple[str, ...] = ("_zh_cn.qm", "_zh_tw.qm", "_en.qm", "_ja.qm")

# Binaries/plugins verified unused by our pure QWidget + Fusion + SVG + CPython-urllib3 app.
# - opengl32sw.dll: software OpenGL fallback unused without QtOpenGL/QtQuick.
# - libcrypto-3-x64.dll / libssl-3-x64.dll / qopensslbackend.dll: duplicate OpenSSL stack pulled
#   solely by Qt's OpenSSL TLS plugin (CPython uses libcrypto-3.dll/libssl-3.dll and QtNetwork
#   retains native Windows qschannelbackend.dll).
# - qdirect2d/qminimal/qtuiotouchplugin & raster imageformat plugins beyond qsvg/qico (PNG is
#   built into Qt6Gui.dll).
_REDUNDANT_BUNDLE_FILES: tuple[str, ...] = (
    "PySide6/opengl32sw.dll",
    "libcrypto-3-x64.dll",
    "libssl-3-x64.dll",
    "PySide6/plugins/tls/qopensslbackend.dll",
    "PySide6/plugins/platforms/qdirect2d.dll",
    "PySide6/plugins/platforms/qminimal.dll",
    "PySide6/plugins/generic/qtuiotouchplugin.dll",
    "PySide6/plugins/imageformats/qtiff.dll",
    "PySide6/plugins/imageformats/qjpeg.dll",
    "PySide6/plugins/imageformats/qwebp.dll",
    "PySide6/plugins/imageformats/qgif.dll",
    "PySide6/plugins/imageformats/qicns.dll",
    "PySide6/plugins/imageformats/qtga.dll",
    "PySide6/plugins/imageformats/qwbmp.dll",
)

_REQUIRED_RUNTIME_FILES: tuple[str, ...] = (
    "libcrypto-3.dll",
    "libssl-3.dll",
    "PySide6/plugins/platforms/qwindows.dll",
    "PySide6/plugins/platforms/qoffscreen.dll",
    "PySide6/plugins/imageformats/qsvg.dll",
    "PySide6/plugins/iconengines/qsvgicon.dll",
)


def prune_qt_translations(bundle_dir: Path) -> int:
    """Remove unused Qt .qm locale files, retaining only Chinese (zh_CN/zh_TW), English, and Japanese."""
    tr_dir = bundle_dir / "_internal" / "PySide6" / "translations"
    if not tr_dir.is_dir():
        return 0
    removed = 0
    for qm in sorted(tr_dir.glob("*.qm")):
        if not qm.name.lower().endswith(_KEEP_QT_TRANSLATION_SUFFIXES):
            qm.unlink(missing_ok=True)
            removed += 1
    return removed


def prune_redundant_binaries(bundle_dir: Path) -> int:
    """Remove verified-unused Qt plugins, software OpenGL fallback, and duplicate Qt OpenSSL DLLs."""
    internal = bundle_dir / "_internal"
    if not internal.is_dir():
        return 0
    removed = 0
    for rel in _REDUNDANT_BUNDLE_FILES:
        target = internal / rel
        if target.is_file():
            target.unlink(missing_ok=True)
            removed += 1
    generic_dir = internal / "PySide6" / "plugins" / "generic"
    if generic_dir.is_dir() and not any(generic_dir.iterdir()):
        generic_dir.rmdir()
    return removed


def _verify_bundle(bundle_dir: Path, *, run_smoke: bool) -> None:
    exe = bundle_dir / "NATSLIVE.exe"
    if not exe.is_file():
        raise RuntimeError(f"Expected executable missing: {exe}")
    internal = bundle_dir / "_internal"
    for rel in (*_REQUIRED_BUNDLE_ASSETS, *_REQUIRED_RUNTIME_FILES):
        cand = internal / rel
        if not cand.is_file():
            raise RuntimeError(f"Bundled runtime/asset missing: {cand}")
    leaks = scan_bundle_for_host_leaks(bundle_dir)
    if leaks:
        preview = "; ".join(leaks[:10])
        raise RuntimeError(f"Host privacy / secret leak gate failed ({len(leaks)} hit(s)): {preview}")
    if not run_smoke:
        return
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONUTF8"] = "1"
    env["NO_PROXY"] = "*"
    proc = subprocess.Popen(
        [str(exe), "--preview"],
        cwd=str(bundle_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        time.sleep(3.0)
        rc = proc.poll()
        if rc is not None:
            out, err = proc.communicate(timeout=5)
            raise RuntimeError(
                f"Frozen exe exited prematurely (rc={rc}): "
                f"stdout={out.decode('utf-8', 'replace')[:300]!r} "
                f"stderr={err.decode('utf-8', 'replace')[:300]!r}"
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def build_portable(*, out_dir: Path, work_dir: Path, skip_smoke: bool = False) -> tuple[Path, Path]:
    version = _read_version()
    out_dir = out_dir.resolve()
    work_dir = work_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    pyi_dist = work_dir / "dist"
    pyi_build = work_dir / "build"
    pyi_spec = work_dir / "spec"
    for d in (pyi_dist, pyi_build, pyi_spec):
        if d.exists():
            shutil.rmtree(d)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--noupx",
        "--onedir",
        "--windowed",
        "--name",
        "NATSLIVE",
        "--distpath",
        str(pyi_dist),
        "--workpath",
        str(pyi_build),
        "--specpath",
        str(pyi_spec),
        "--add-data",
        f"{REPO_ROOT / 'desktop' / 'assets'}{os.pathsep}desktop/assets",
        "--hidden-import",
        "PySide6.QtSvg",
        "--hidden-import",
        "PySide6.QtNetwork",
    ]
    for mod in _EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])
    cmd.append(str(REPO_ROOT / "NATSLIVE.pyw"))

    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True)

    bundle_dir = pyi_dist / "NATSLIVE"
    for doc_name in ("README.md", "LICENSE", "NOTICE", "CHANGELOG.md"):
        src = REPO_ROOT / doc_name
        if src.is_file():
            shutil.copy2(src, bundle_dir / doc_name)

    tools_dir = bundle_dir / "tools"
    tools_dir.mkdir(exist_ok=True)
    (tools_dir / "README.txt").write_text(_TOOLS_README, encoding="utf-8")
    (bundle_dir / "NATSLIVE-Preview.cmd").write_text(_PREVIEW_CMD, encoding="utf-8", newline="")

    prune_qt_translations(bundle_dir)
    prune_redundant_binaries(bundle_dir)
    _verify_bundle(bundle_dir, run_smoke=not skip_smoke)

    folder_name = f"NATSLIVE-Recorder-v{version}-win64"
    zip_path = out_dir / f"NATSLIVE-Recorder-v{version}-win64-portable.zip"
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(bundle_dir.rglob("*")):
            if file_path.is_file():
                arcname = f"{folder_name}/{file_path.relative_to(bundle_dir).as_posix()}"
                zf.write(file_path, arcname)

    digest = _sha256_file(zip_path)
    sums_path = out_dir / f"NATSLIVE-Recorder-v{version}-win64-portable.sha256.txt"
    sums_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return zip_path, sums_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Windows portable ZIP for NATSLIVE Recorder.")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "dist")
    parser.add_argument("--work-dir", type=Path, default=REPO_ROOT / "build" / "portable")
    parser.add_argument("--skip-smoke", action="store_true")
    args = parser.parse_args(argv)
    zip_path, sums_path = build_portable(
        out_dir=args.out_dir,
        work_dir=args.work_dir,
        skip_smoke=args.skip_smoke,
    )
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"BUILT: {zip_path} ({size_mb:.1f} MiB)")
    print(f"SHA256: {sums_path.read_text(encoding='utf-8').strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
