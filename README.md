# NATSLIVE Recorder

**非官方、个人留存用途的 Windows 本地直播与回放录制工具。** 本项目与 NATSLIVE 官方无关，不代用户开通账号，也不提供绕过平台限制的能力。录制结果仅供个人留存，不得再分发；使用前请确认你自己有权使用相应账号与内容，并遵守平台条款与当地法律。

## 核心特性（V2）

- **原生无边框 Fluent 3 桌面端**：基于纯原生 `PySide6-Essentials` 与自研浅/深色 Design Tokens 构建，主窗口与全部弹窗统一采用 Windows 10/11 原生 DWM 无边框/圆角/阴影呈现，支持高 DPI（含 150% 缩放）零漂移几何记忆、多屏恢复、全键盘导航（`Ctrl+1~5` / `Ctrl+F` / `F5`）及可配置的关闭窗口策略（每次询问 / 最小化到托盘待录 / 彻底退出）。
- **任务中心与成片库工作台**：顶栏五视图（`节目表` / `过往回放` / `任务中心` / `成片库` / `通知`）搭配单行紧凑状态条（`MonitorBar`）与 1:1 跳转。「任务中心」按单路任务粒度分为 `进行中`、`预约守候`、`排队下载`、`异常` 四分段，实时展示下载速率、分片进度与续传 ETA，并支持重试、停止与移除异常；「成片库」支持评级筛选、一键重新补录与安全移入回收站。
- **留档优先的双机位与跨年排期体验**：默认录制机位为「双机位（主+副）」，对已知单机位场次静默收敛为主机位不产生多余提醒，对开播前机位未知的场次双路守候并在实测无副机位时显式记录提醒；非本年度节目自动展示 4 位年份（`YYYY-MM-DD HH:MM`）；关注/取消关注整合为单一有态切换按钮。
- **零外部下载器依赖与断点续传**：内置原生 `urllib3` HLS 引擎（支持直播与回放多并发抓取、VOD 尾部 SHA-256 校验安全续传、网络代理模式配置），运行时仅需 **Python 3.11+** 与系统 **FFmpeg / FFprobe**，直接单遍无损交付 MP4 / TS 到 `<输出目录>/<系列名>/`。
- **三档完整性、分片时间轴对照与自动自愈**：统一裁决 `COMPLETE` / `USABLE` / `FAILED`；若成片存在分片缺失，成片库以白话时间轴标明缺失位置与时长，并提供可折叠、已脱敏的「原 TS 分片对照明细」；直播未达 `COMPLETE` 且存在回放时自动触发 **Live→VOD 自愈**，并执行**画质与覆盖时长回退守卫**，绝不静默用更差或截断的回放覆盖直播版。
- **本地只读「边录边看」与单库便携状态**：录制中通过本地回环 `127.0.0.1` 随机令牌 HTTP 服务提供外部浏览器双机位只读预览；所有状态统一存于 `.natslive-data/app.sqlite`，账号凭据存于 `.natslive-data/auth.json` 并自动收紧 Windows DACL 权限；CLI 与桌面端共用同一核心。

深入文档：
- 模块分层与架构不变量：[ARCHITECTURE.md](ARCHITECTURE.md)
- 完整性分档、自愈与恢复契约：[docs/RELIABILITY.md](docs/RELIABILITY.md)
- 端到端实证验收规范（Playwright MCP + 实机 Win32 DWM）：[docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)
- 参与开发与提交流程：[CONTRIBUTING.md](CONTRIBUTING.md)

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

许可与第三方声明见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 快速开始

### 1. 离线预览模式（不联网、不读写生产数据）

```powershell
python -B .\NATSLIVE.pyw --preview
```

> 桌面端同时支持 `--tray`（静默启动到系统托盘）与 `--data-dir <目录>`（覆盖默认便携数据目录）。

### 2. 首次配置：账号接入与环境自检

本工具**不收集密码、不代跑自动登录**。用户在系统浏览器完成官方登录后，将续期凭据导入 `.natslive-data/auth.json`：

- **桌面端**：点击右上角「账号接入」，按三步向导导入本地凭据 JSON 文件或粘贴内容自动识别（也可展开「手动填写（高级）」填入 `Refresh Token` 与 `API Key`），校验并保存；点击扳手图标可运行「环境自检」并一键复制脱敏排障报告。
- **命令行**（`--json` / `--data-dir` / `--output-dir` 为全局参数，须放在子命令之前）：
  - 查看凭据状态：`python -m recorder.cli auth status`
  - 导入凭据 JSON：`python -m recorder.cli auth import --file <local.json>`（亦支持 `--stdin` 从标准输入读取 JSON，可加 `--no-verify` 离线保存或 `--force` 覆盖；不接受明文 token 参数）
  - 环境自检：`python -m recorder.cli doctor`（检查 FFmpeg/FFprobe、凭据与 ACL、输出目录；只读 JSON 示例：`python -m recorder.cli --json doctor --read-only --bundle`）
  - 录入并录制：`python -m recorder.cli record <episode_ref> [--mode auto|live|vod] [--camera main|secondary|both]`
  - 查看任务与成片状态：`python -m recorder.cli status`
  - V1 非破坏性迁移：`python -m recorder.cli migrate-v1 [--v1-root <dir>]`

### 3. 日常使用与目录组织

- 双击 `NATSLIVE.cmd` 或 `NATSLIVE.pyw` 启动桌面端；重复启动会自动唤醒已有单实例窗口。
- 在「节目表」/「过往回放」中搜索、筛选已关注出演者并预约直播或回放补录；在「任务中心」查看实时进度与处理异常；在「成片库」播放、打开目录、查看缺失分片对照明细或重新补录。
- 录制成品按三层系列识别自动存放于：`<输出目录>/<系列名>/<文件名>.mp4`（或 `.ts`）。
- 完整度状态统一为 `COMPLETE`（完整）、`USABLE`（可用·含瑕疵）、`FAILED`（失败）。

## 离线测试与实证验收

### 离线单元测试

全部单测使用本地回环与 `tests/fixtures/` 合成夹具，无需真实账号或外网：

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -O -m unittest discover -s tests -v
```

### 可重复实证验收

支持一键运行真实交付产物验收（输出脱敏证据包至 `%TEMP%`，不污染仓库）：

```powershell
# 快速验收（安全 / 媒体续传转封装 / CLI / 桌面端离屏 + 实机 Win32 DWM）
python -B -O scripts/run_acceptance.py --mode quick

# 全量验收（包含 Playwright MCP 无头 Edge 边录边看 DOM/无障碍树闭环）
python -B -O scripts/run_acceptance.py --mode full
```

详见 [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)。

## 安全与合规提示

- 切勿公开上传 `.natslive-data/`、`auth.json`、`private_inputs/`、带完整签名参数的 URL、代理凭据或未脱敏日志。
- 本项目按 [LICENSE](LICENSE)（MIT）提供；软件按“现状”提供，非官方接口可能随时变更，账号与个人留存合规边界由使用者自行负责。
