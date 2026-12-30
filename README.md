# NATSLIVE Recorder

[![CI](https://github.com/ArcticPole04/natslive-recorder/actions/workflows/ci.yml/badge.svg)](https://github.com/ArcticPole04/natslive-recorder/actions/workflows/ci.yml)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D4)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)
[![License: MIT](https://img.shields.io/badge/license-MIT-0F6B63)](LICENSE)

面向 Windows 用户的 **NATSLIVE 本地直播预约、回放补录与成片管理桌面工具**（V2 单核架构，含配套命令行工具）。

> **合规与使用声明**：本项目为**非官方、个人留存用途**的开源工具，与 NATSLIVE 官方无任何关联；不代用户开通账号、不收集密码、不代跑自动登录，也不提供任何绕过平台权限或限制的能力。录制结果仅供个人留存，请勿再分发；使用前请确认你对所用账号与内容拥有合法访问权限，并遵守平台条款与当地法律法规。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/preview-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/preview-light.png">
  <img alt="NATSLIVE Recorder 桌面端离线预览界面" src="docs/assets/preview-light.png">
</picture>

<details>
<summary>查看浅色 / 深色双主题对比截图（均采集自离线演示数据）</summary>

| 浅色主题 | 深色主题 |
|---|---|
| ![浅色主题预览](docs/assets/preview-light.png) | ![深色主题预览](docs/assets/preview-dark.png) |

</details>

---

## 为什么用它

- **开播自动蹲点，断流自动回放补全**：预约后可最小化到系统托盘后台待录（可在「设置 → 常规」开启防休眠）；若直播因网络波动出现缺口或失败，软件会在回放上架后自动补录完整版本，并守住画质与完整时长，绝不用残缺或更低画质的回放静默覆盖直播原版。
- **默认双机位留档，不漏副机位也不误打扰**：桌面端默认勾选「双机位（主+副）」——对明确仅有主机位的场次自动静默按单机位录制；对开播前机位未知的场次双路守候，若开播后实测无副机位会明确记录提醒。
- **一眼看清录制进度、场次与成片状态**：顶栏五大视图（`节目表` / `过往回放` / `任务中心` / `成片库` / `通知`）搭配顶部紧凑状态条一键直达。明确区分 `可补录回放`、`回放转码中`、`需 Gold 会员`、`无可用回放`、`场次已取消`、`待定档` 六类状态——不可录场次直接隐藏预约表单并提供一键异步「重新检查回放状态」，杜绝误建任务与误报。「任务中心」拆分 `进行中`、`预约守候`、`排队下载`、`异常` 四栏，实时显示网速、分段进度与预计剩余时间；「成片库」按系列自动归类，出现分片缺失时会用中文时间轴标明缺失位置与时长，并支持展开已脱敏的原分片对照明细。
- **边录边看，互不抢文件**：录制过程中可一键在系统浏览器里只读预览主/副双机位实时画面（自动联动深/浅色主题与严格 CSP 隔离），不影响本地录制写入与封装。
- **轻量简洁的 Windows 原生体验**：无需额外安装第三方下载器，内置断点续传与无损 MP4/TS 封装；支持浅/深色跟随系统、Windows 10/11 原生无边框与阴影（Windows 11 自动启用原生圆角与边框着色）、全局键盘 `:focus-visible` 焦点环、非当年节目自动显示年份（`YYYY-MM-DD HH:MM`）及单按钮关注切换。

---

## 快速上手（3 分钟跑通）

> **发布形态说明**：自 **`v0.2.1`** 起，[Releases](https://github.com/ArcticPole04/natslive-recorder/releases) 已正式提供**免装 Python 的 Windows 64 位便携包（`NATSLIVE-Recorder-v0.2.1-win64-portable.zip`）**，解压即用；同时保留源码运行方式供开发者与 CLI 用户使用。

### 方式一：Windows 便携包（推荐，免装 Python）

1. 前往 [Releases](https://github.com/ArcticPole04/natslive-recorder/releases) 下载 **`NATSLIVE-Recorder-v0.2.1-win64-portable.zip`**（可按附带的 `.sha256.txt` 校验文件完整性），解压到本地目录（例如 `D:\Tools\NATSLIVE-Recorder`）。
2. 安装 **FFmpeg / FFprobe**（用于无损 MP4 封装，二选一）：
   - **系统安装（最简单）**：在 PowerShell 执行 `winget install Gyan.FFmpeg` 后重启软件即可自动识别；
   - **完全便携**：将 `ffmpeg.exe` 与 `ffprobe.exe` 放入解压目录下的 `tools\` 文件夹（或在「设置 → 高级」直接浏览选择 `ffmpeg.exe`）。
3. 先双击 **`NATSLIVE-Preview.cmd`** 打开离线演示沙盒确认界面正常；日常使用直接双击 **`NATSLIVE.exe`**（数据自动保存在同目录 `.natslive-data\`，成片保存在同目录 `recordings\`，支持「设置 → 常规」开机自启）。

> 从旧版升级：直接将原有 `.natslive-data\` 与 `recordings\` 文件夹复制到新版便携包目录即可，数据库会自动平滑升级至 schema v3。

<details>
<summary>方式二：从源码运行（适合开发者与 CLI 用户）</summary>

#### 1. 获取代码

- **Download ZIP**：点击本页右上角绿色 **`Code`** → **`Download ZIP`** 解压到本地目录；
- **Git 克隆**：
  ```powershell
  git clone https://github.com/ArcticPole04/natslive-recorder.git
  cd natslive-recorder
  ```

#### 2. 安装 Python 3.11+、FFmpeg 与依赖

| 组件 | 要求与安装建议 |
|---|---|
| **系统** | Windows 10 / 11（64 位） |
| **Python** | **3.11 或以上**（已验证 3.12）。安装官方安装包时请勾选 **`Add python.exe to PATH`**。 |
| **FFmpeg / FFprobe** | 推荐执行 `winget install Gyan.FFmpeg`，或将 `ffmpeg.exe`/`ffprobe.exe` 放至项目 `tools\` 目录，或在「设置 → 高级」浏览指定。 |

在项目根目录安装依赖（仅 `PySide6-Essentials`、`psutil`、`urllib3`）：

```powershell
python -m pip install -r requirements.txt
```

#### 3. 启动桌面端

```powershell
# 离线预览沙盒（不联网、不读写正式数据）
python -B .\NATSLIVE.pyw --preview
```

日常使用可直接**双击 `NATSLIVE.cmd` 或 `NATSLIVE.pyw`** 无黑框启动（使用 `venv` 时请激活环境后运行 `pythonw -B .\NATSLIVE.pyw`）。

常用启动参数（`NATSLIVE.exe`、`NATSLIVE.pyw`、`NATSLIVE.cmd` 均支持）：
- `--preview`：离线演示沙盒（与 `--tray` 互斥）
- `--tray`：静默启动到系统托盘（与 `--preview` 互斥）
- `--data-dir <目录>`：覆盖默认便携数据目录（默认为程序根目录下的 `.natslive-data/`）

</details>

### 接入账号

软件**不会询问你的账号密码**，仅读取你本人从浏览器导出的本地登录续期凭据：

1. 点击桌面端右上角的「**待接入账号**」（接入成功后会变为「账号已接入」）。
2. 在弹窗中导入本地凭据 JSON 文件，或将内容粘贴到文本框点击「自动识别」（也可展开「**手动填写凭据（高级）**」分别填写）。
3. 点击「保存凭据」完成校验，随后点击顶部扳手图标运行「环境自检」确认就绪。

<details>
<summary>展开查看：如何从浏览器自行导出本地登录凭据（含脱敏结构示例）</summary>

1. 在你常用的 Chrome / Edge 浏览器中打开 NATSLIVE 官网并完成本人登录。
2. 按 `F12` 打开浏览器开发者工具，切换到 **Application（应用程序）** 面板。
3. 在左侧栏依次展开 **Storage → IndexedDB → `firebaseLocalStorageDb` → `firebaseLocalStorage`**。
4. 点击右侧列表中的登录记录，复制其中的 `value` 对象 JSON（软件会自动提取 `stsTokenManager.refreshToken` 与 `apiKey`），粘贴到软件的「自动识别」框，或另存为本地 `.json` 文件后点击「导入凭据文件…」。

支持的最小脱敏结构示例（**请替换为真实值，程序会拒绝未替换的示例占位符**）：

```json
{
  "apiKey": "<YOUR_API_KEY>",
  "stsTokenManager": {
    "refreshToken": "<YOUR_REFRESH_TOKEN>"
  }
}
```

> 安全提醒：导出的 `.json` 文件等同于你的登录会话凭据，导入完成后即可删除临时文件，切勿发送给他人或上传到网盘/Issue。

</details>

### 日常录制与成片目录

- **默认输出目录**：项目根目录下的 **`recordings/<系列名>/<日期>_<标题>.mp4`**（或 `.ts`，双机位场次自动附加 `_主机位` / `_副机位` 后缀），可在「设置 → 录制」或「成片与存储」中随时更改。
- **常用键盘快捷键**：`Ctrl+1` ~ `Ctrl+5` 快速切换顶部 5 个视图、`Ctrl+F` 聚焦搜索框、`F5` 刷新节目表。
- **完整度标签**：`完整`（`COMPLETE`）、`可用·含瑕疵`（`USABLE`，可在右侧展开缺失分片时间轴与对照明细）、`失败`（`FAILED`）。
- **旧版 V1 升级**：桌面端首次启动会自动执行非破坏性 V1 数据迁移，无需手动操作。

---

## 隐私与安全边界

| 保护项 | 实际机制 |
|---|---|
| **零密码收集 & 零遥测** | 不保存账号密码、不代跑自动登录、无任何第三方统计或回传上报。 |
| **本地凭据权限收紧** | `.natslive-data/auth.json` 在 Windows 上自动收紧为仅当前用户 / SYSTEM / Administrators 可访问的 DACL，加载宽权限文件时自动自愈。 |
| **边录边看隔离** | 本地观看服务仅监听 `127.0.0.1`，强制随机路径令牌 + `Host` 校验防 DNS 重绑定 + 短时只读拷贝，不锁录制文件。 |
| **代理与脱敏防泄漏** | 网络代理支持「跟随系统 / 直连 / 自定义 `http(s)://`」（明确拒绝不受支持的 `socks5://`）；日志、异常提示、剪贴板明细与排障包自动脱敏令牌、签名参数与代理密码。 |

> 切勿公开上传 `.natslive-data/`、`auth.json`、`private_inputs/`、带完整签名参数的 URL、代理凭据或未脱敏日志。

---

## 常见问题（FAQ）

<details>
<summary>1. 自定义代理填了 <code>socks5://...</code> 为什么报错？</summary>

当前内置网络层仅支持 `http://` 与 `https://` 代理，填 `socks5://` 会被主动拦截以防静默直连或凭据泄露。若本地代理客户端（如 Clash / v2rayN）同时提供 HTTP 端口，请改填 `http://127.0.0.1:<HTTP端口>`，或选择「跟随系统代理」。

</details>

<details>
<summary>2. 录好的视频默认保存在哪里？怎么改保存路径？</summary>

默认保存在项目根目录下的 `recordings/<系列名>/`。在桌面端点击右上角齿轮进入「设置 → 录制」，或在「成片与存储」弹窗点击「更改目录…」即可修改为任意已存在的绝对路径。

</details>

<details>
<summary>3. 双击 <code>NATSLIVE.cmd</code> 提示找不到 Python 怎么办？</summary>

请确认安装 Python 3.11+ 时已勾选 **Add python.exe to PATH**，并在新打开的 PowerShell 中运行 `where.exe pythonw` 验证；如果依赖装在自定义 `venv` 里，请激活该环境后运行 `pythonw -B .\NATSLIVE.pyw`。

</details>

<details>
<summary>4. 账号凭据过期或失效了怎么更新？</summary>

日常使用中软件会在有效期内自动静默续期 ID Token；若遇到密码修改、远端吊销等导致 `refresh_token` 失效的情况，重新在浏览器登录并按第 4 步重新导入一次凭据即可覆盖更新。

</details>

<details>
<summary>5. 刷新节目表时出现 GraphQL 400（Operation is not allowed）怎么办？</summary>

服务端启用了精确查询白名单，官方客户端大版本更新后可能变更查询语句。日志中会记录脱敏的 `operationName` 与 `query_hash`，详见 [docs/RELIABILITY.md](docs/RELIABILITY.md) 的白名单排查章节并提交 Issue。

</details>

<details>
<summary>6. 遇到 Bug 如何安全地提交 Issue？</summary>

在桌面端点击右上角扳手打开「环境自检」→「复制排障报告」（或在命令行运行 `python -m recorder.cli doctor --read-only --bundle`），该报告已自动脱敏本机用户名、路径、令牌与代理密码，可直接粘贴到 Issue 中说明复现步骤。

</details>

---

## 开发者与命令行进阶

### 命令行工具（CLI）

桌面端与 CLI 共用同一录制核心。**全局参数**（`--data-dir`、`--output-dir`、`--json`）须放在子命令之前：

```powershell
# 查看凭据状态与 ACL
python -m recorder.cli auth status

# 导入本地凭据 JSON（支持 --file 或 --stdin；可选 --no-verify / --force；不接受明文 token 参数）
python -m recorder.cli auth import --file <local.json>

# 运行 4 项环境自检（凭据与 ACL、FFmpeg/FFprobe、输出目录、本地数据库读写探测）
python -m recorder.cli doctor
python -m recorder.cli --json doctor --read-only --bundle

# 录入并录制单场（注意：CLI --camera 默认为 main，录制双机位请显式传 --camera both；更多覆盖参数见 --help）
python -m recorder.cli record <episode_ref> --mode auto --camera both
python -m recorder.cli record --help

# 查看任务、成片与未读通知 / 手工执行 V1 非破坏性迁移
python -m recorder.cli status
python -m recorder.cli migrate-v1 [--v1-root <dir>]
```

<details>
<summary>查看技术架构亮点与验证命令（离线单测 / 实证验收）</summary>

- **技术亮点**：纯 `PySide6-Essentials` + 自研浅/深色 Design Tokens 与 `desktop/chrome.py` 原生 Win32 DWM 封装；原生 `urllib3` HLS 引擎 + VOD 尾部 SHA-256 校验续传 + 单遍 FFmpeg 无损转封装；单库 `.natslive-data/app.sqlite`（schema v3，含 `artifacts.continuity_json` 与完整 `live_status`/`archive_status`/`is_cancelled` 状态细粒度）；严格 L0–L5 单向分层（由 `tests/test_architecture_boundaries.py` AST 静态守护，生产包零 `assert`）。

#### 自行构建 Windows 便携包

```powershell
python -m pip install pyinstaller
python -B scripts/build_portable.py
# 产物输出至 dist/NATSLIVE-Recorder-v0.2.1-win64-portable.zip 及对应 .sha256.txt
```

#### 离线单元测试（无需账号或外网）

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -O -m unittest discover -s tests -v
```

#### 可重复实证验收（证据包输出至 `%TEMP%`，零仓库污染）

```powershell
# 若同一终端刚跑过离屏单测，先清除 QT_QPA_PLATFORM，否则实机 Win32 DWM 场景会跳过
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue

# 快速验收（安全 / FFmpeg 续传转封装 / CLI / 桌面端离屏 + 实机 Win32 DWM；非 150% DPI 屏上 150% 门禁会自动 SKIP）
python -B -O scripts/run_acceptance.py --mode quick

# 全量验收（额外通过 npx 拉起 @playwright/mcp + 无头 Microsoft Edge 跑完边录边看 DOM/无障碍树闭环，需 Node.js + Edge + 联网）
python -B -O scripts/run_acceptance.py --mode full
```

</details>

---

## 文档索引、许可与第三方声明

- 架构分层索引：[ARCHITECTURE.md](ARCHITECTURE.md)
- 完整性分档、自愈与白名单契约：[docs/RELIABILITY.md](docs/RELIABILITY.md)
- 端到端实证验收规范：[docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)
- 参与贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
- 版本变更记录：[CHANGELOG.md](CHANGELOG.md)

本项目源码按 [MIT License](LICENSE) 开源；运行依赖（如 PySide6、FFmpeg）及随仓分发的第三方前端/图标资产（`hls.js` Apache-2.0、`@fluentui/svg-icons` MIT）的完整许可说明见 [NOTICE](NOTICE)。
