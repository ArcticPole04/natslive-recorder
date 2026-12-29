# 贡献指南

感谢关注并参与 `NATSLIVE Recorder` 的开发。本项目定位为**非官方、个人留存用途**的 Windows 本地直播与回放录制工具；提交 Issue 或 Pull Request 前，请确认改动符合以下原则：**不代用户开通账号、不收集密码、不代跑自动登录、不提供绕过平台限制的能力**。

## 开发环境准备

| 组件 | 要求 |
|---|---|
| 系统 | Windows 10/11（x64） |
| Python | 3.11+（已验证 3.12） |
| 运行时依赖 | `requirements.txt`（`PySide6-Essentials`、`psutil`、`urllib3`） |
| 静态检查 | `ruff` |
| 外部媒体工具 | PATH 中可用 `ffmpeg` 与 `ffprobe` |

```powershell
python -m pip install -r requirements.txt ruff
```

## 架构与编码约定

完整模块分层见 [ARCHITECTURE.md](ARCHITECTURE.md)，核心边界由 `tests/test_architecture_boundaries.py` 通过 AST 静态强制守护：

- **统一核心（L0–L4）**：`recorder/` 为唯一录制与状态核心，`recorder/cli.py` 仅作极薄入口委托给 `recorder/commands.py`。
- **单向桌面网关**：`desktop/services.py`（L4）是桌面端**唯一**允许导入 `recorder.*` 的桥接网关；所有 L5 表现层模块（`app`、`window`、`dialogs`、`chrome`、`widgets`、`theme`、`icons`、`windows`、`live_watch`、`watch_bridge`）禁止直接导入 `recorder.*` 或绕过网关访问数据库。
- **零坏依赖形态**：全包保持零循环依赖、零跨模块私有符号导入、零函数内延迟内部导入；不引入重型第三方 UI 主题库或外部下载器依赖。
- **`python -O` 兼容**：业务代码与验收门禁中禁止使用 `assert` 作为运行时校验（`-O` 下会被优化移除），请使用显式条件判断并抛出明确异常。
- **桌面端 UI 与无边框约定**：
  - 主窗口与弹窗分别继承 `desktop/chrome.py` 的 `FramelessMainWindow` / `FramelessDialog`，统一走 Win32 DWM 原生圆角与阴影（禁止为顶层 `QDialog` 设置 CSS `border-radius` 或 `QGraphicsDropShadowEffect`）。
  - 浅色与深色主题文字对比度须满足 WCAG AA（`>= 4.5:1`），前台默认展示面向普通用户的中文白话摘要（原始 `HTTP` 状态码或技术细节收纳于折叠区 / 排障包，避免直接暴露 `GID` / `VOD` 等内部术语）。

## 本地验证与验收门禁

### 1. 静态检查与语法编译

规则配置见 [pyproject.toml](pyproject.toml)（行宽 120，目标 `py311`）：

```powershell
ruff check --no-cache .
git diff --check
python -B -m compileall -q recorder desktop scripts tests
```

> 说明：CI 中 `ruff check --no-cache .` 为强制阻断门禁，`ruff format --check .` 当前为提示项（advisory）。

### 2. 离线单元测试

测试完全离线运行，仅依赖本机回环与 `tests/fixtures/` 合成夹具，不访问真实平台或生产目录：

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -O -m unittest discover -s tests -v
```

### 3. 可重复实证验收

涉及录制引擎、封装/自愈、CLI、本地实时观看或桌面端窗口/交互改动时，请额外运行实证验收脚本（详见 [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)）：

```powershell
# 若同一终端刚跑过离屏单测，先清除 QT_QPA_PLATFORM，避免跳过实机 Win32 DWM 场景
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue

# 快速实证验收（含安全、FFmpeg 续传/转封装、CLI、离屏 GUI 及实机 Win32 DWM；非 150% DPI 屏上 150% 门禁会自动 SKIP）
python -B -O scripts/run_acceptance.py --mode quick

# 全量实证验收（额外执行 Playwright MCP 无头 Edge 边录边看闭环，需 Node.js npx + Edge + 联网）
python -B -O scripts/run_acceptance.py --mode full
```

> 注意：指定 `--out-dir` 时必须使用仓库根目录之外的空目录，脚本会自动核验运行前后 `git status` 零污染。

## 换行符、夹具与提交规范

- 换行符由 `.gitattributes` 统一管理：`*.cmd` / `*.bat` 保持 CRLF，其余文本文件保持 LF。
- 请勿随意修改 `tests/fixtures/**`；若确需变更合成夹具，须同步更新 `tests/fixtures/SHA256SUMS`。
- 提交信息遵循 **Conventional Commits**（例如 `feat(desktop): ...`、`fix(hls): ...`、`docs(readme): ...`、`test(acceptance): ...`）。
- PR 建议保持单一主题，并在描述中注明变更动机、影响范围及已执行的验证命令与结果。
- GitHub Actions（`.github/workflows/ci.yml`）会在 push 与 PR 时自动运行 Linux 静态检查与 Windows（含 FFmpeg）全量离线测试套件。

## 安全与脱敏红线

以下内容**严禁提交到仓库、贴入 Issue/PR 截图或写入测试夹具**：

- `.natslive-data/`、`auth.json`、`private_inputs/` 或任何账号 token / API 密钥
- 真实录制媒体文件、暂存 `.ts` 与运行日志
- 带完整签名查询参数的 CDN / HLS URL、含用户名密码的代理地址或未脱敏错误堆栈

新增错误提示、诊断包、剪贴板明细或持久化元数据时，必须经过统一的脱敏路径（如 `redact` / `redact_error`），并补充相应的防泄漏回归测试。

## 目录约定

| 路径 | 用途 |
|---|---|
| `recorder/` | V2 统一录制核心、SQLite 状态库与极薄 CLI |
| `desktop/` | PySide6 Fluent 3 原生无边框桌面端、本地只读观看服务与唯一网关 `services.py` |
| `tests/` | 离线单元测试与 AST 架构边界门禁（`test_architecture_boundaries.py`） |
| `scripts/` | 实证验收 runner（`run_acceptance.py`）、本地验证与基准脚本 |
| `docs/` | 架构、可靠性契约（`RELIABILITY.md`）与实证验收规范（`ACCEPTANCE.md`） |
