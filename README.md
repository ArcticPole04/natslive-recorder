# NATSLIVE Recorder

**非官方、个人留存用途的 Windows 本地直播与回放录制工具。** 本项目与 NATSLIVE 官方无关，不代用户开通账号，也不提供绕过平台限制的能力。录制结果仅供个人留存，不得再分发；使用前请确认你自己有权使用相应账号与内容，并遵守平台条款与当地法律。

## V2 核心特性

- **零外部下载器依赖**：内置原生 `urllib3` HLS 录制引擎，运行时仅需 **Python 3.11+** 与系统 **FFmpeg / FFprobe**。
- **单库便携状态**：所有预约、任务、记录与设置统一保存在 `.natslive-data/app.sqlite`；账号凭据保存在 `.natslive-data/auth.json` 并自动收紧 Windows ACL 权限。
- **单遍 MP4 / TS 交付**：直接封装输出到 `<输出目录>/<系列名>/`，自动完成三层系列识别与安全命名，减少磁盘冗余占用。
- **三档完整性与自动自愈**：统一输出 `COMPLETE` / `USABLE` / `FAILED`；直播结束若未达到 `COMPLETE` 且存在可用回放，会自动触发 **Live→VOD 自愈** 并执行**画质回退守卫**，避免低画质覆盖高画质成品。
- **简洁桌面端 + 极薄 CLI**：PySide6 Fluent 3 桌面端隐藏内部路径与实现细节，支持排期浏览、双机位预约、实时观看与环境诊断；CLI 与桌面端共用同一核心。

完整性规则与恢复细节见 [docs/RELIABILITY.md](docs/RELIABILITY.md)，模块分层见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10/11（x64） |
| Python | 3.11 及以上（已验证 3.12） |
| Python 依赖 | 见 [requirements.txt](requirements.txt)：`PySide6-Essentials`、`psutil`、`urllib3` |
| 媒体工具 | PATH 中可用 `ffmpeg` 与 `ffprobe` |

### 安装依赖

```powershell
python -m pip install -r requirements.txt
python -B -c "import PySide6, psutil, urllib3; print(PySide6.__version__, psutil.__version__, urllib3.__version__)"
ffmpeg -version | Select-Object -First 1
ffprobe -version | Select-Object -First 1
```

许可与第三方说明见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 快速开始

### 1. 预览模式（不联网、不录制）

```powershell
python -B .\NATSLIVE.pyw --preview
```

### 2. 首次配置：账号接入与环境诊断

本工具**不收集密码、不代跑自动登录**。用户在系统浏览器完成官方登录后，将续期凭据导入 `.natslive-data/auth.json`：

- **桌面端**：点击「账号接入」，按向导粘贴浏览器 `firebaseLocalStorageDb` 对象 JSON 或导入本地 JSON 文件（也可填入 `refresh_token` 与公开 `api_key`），验证并保存。
- **命令行**（`--json` / `--data-dir` / `--output-dir` 为全局参数，需放在子命令之前）：
  - 查看凭据状态：`python -m recorder.cli auth status`
  - 导入凭据 JSON：`python -m recorder.cli auth import --file <local.json>`（也支持 `--stdin` 从标准输入读取 JSON，可加 `--no-verify` 离线保存或 `--force` 覆盖；不接受明文 token 参数）
  - 环境诊断：`python -m recorder.cli doctor`（检查 FFmpeg/FFprobe、凭据状态、ACL 与输出目录；只读 JSON 示例：`python -m recorder.cli --json doctor --read-only`；可加 `--bundle` 输出脱敏排障包）
  - 录入并录制：`python -m recorder.cli record <episode_ref> [--mode auto|live|vod] [--camera main|secondary|both]`
  - 查看状态：`python -m recorder.cli status`
  - V1 非破坏性迁移：`python -m recorder.cli migrate-v1 [--v1-root <dir>]`

### 3. 日常使用与目录组织

- 双击 `NATSLIVE.cmd` 或 `NATSLIVE.pyw` 启动桌面端；重复启动仅保留一个实例。
- 在桌面端搜索并预约直播/回放，支持主/副双机位与只读本地实时观看。
- 录制成品按三层系列识别自动存放于：`<输出目录>/<系列名>/<文件名>.mp4`（或 `.ts`）。
- 完整度状态统一为 `COMPLETE`（完整）、`USABLE`（可用但存在缺口或画质降级）、`FAILED`（失败）。

## 离线测试

测试仅使用本地回环与 `tests/fixtures/` 中的合成夹具，无需真实账号或外网：

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -m unittest discover -s tests -v
```

## 安全与合规提示

- 切勿公开上传 `.natslive-data/`、`auth.json`、带完整签名参数的 URL 或未脱敏日志。
- 本项目按 [LICENSE](LICENSE)（MIT）提供；软件按“现状”提供，非官方接口可能随时变更，账号与个人留存合规边界由使用者自行负责。
