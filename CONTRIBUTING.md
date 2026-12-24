# 贡献指南

本项目是**非官方、个人留存用途**的 Windows 录制工具。贡献前请先确认改动符合这一定位：不代用户开通账号、不收集密码、不提供绕过平台限制的能力。

## 环境准备

| 组件 | 要求 |
|---|---|
| 系统 | Windows 10/11（x64） |
| Python | 3.11+（已验证 3.12） |
| Python 依赖 | `requirements.txt`（`PySide6-Essentials`、`psutil`、`urllib3`） |
| 外部媒体工具 | PATH 中可用 `ffmpeg` 与 `ffprobe` |

```powershell
python -m pip install -r requirements.txt
```

## 架构约定

- 完整分层见 [ARCHITECTURE.md](ARCHITECTURE.md)。
- **`recorder/`** 为统一核心，`recorder/cli.py` 仅作为极薄入口委托给 `recorder/commands.py`。
- **`desktop/services.py`** 是桌面端唯一允许导入 `recorder.*` 的桥接网关；L5 表现层模块不得直接导入 `recorder.*`。
- 全包保持零循环依赖、零跨模块私有符号导入、零函数内延迟内部导入。相关约束由 `tests/test_architecture_boundaries.py` 静态强制校验。

## 跑测试

测试全部离线运行，仅依赖本机回环与 `tests/fixtures/` 合成夹具，不访问真实平台或生产数据：

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -m unittest discover -s tests -v
```

## 静态检查与代码风格

- 行宽 120，目标版本 `py311`，配置见 `pyproject.toml`。
- 提交前运行：

```powershell
ruff check .
ruff format --check .
python -B -m compileall -q recorder desktop scripts tests
```

- 换行符由 `.gitattributes` 统一：`*.cmd` / `*.bat` 保持 CRLF，其余 LF。不要修改 `tests/fixtures/**`。

## CI 与提交规范

- 使用 Conventional Commits（例如 `feat(hls): ...`、`fix(orchestrator): ...`、`docs(readme): ...`）。
- GitHub Actions 会在 push / PR 时运行静态检查（Linux）与离线测试套件（Windows + FFmpeg）。

## 安全红线

以下内容**永远不要提交、截图或上传**：

- `.natslive-data/`、`auth.json`、`private_inputs/` 或任何凭据/token
- 原始录制媒体文件与运行日志
- 带完整签名参数的 URL 或未脱敏的错误输出

## 目录约定

| 路径 | 用途 |
|---|---|
| `recorder/` | 核心库与极薄 CLI |
| `desktop/` | PySide6 桌面端 |
| `tests/` | 离线测试套件 |
| `scripts/` | 验证规格与基准脚本 |
| `docs/` | 深入文档（可靠性、恢复规则） |
