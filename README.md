# NATSLIVE Recorder

**非官方、个人留存用途的 Windows 本地直播与回放录制工具。** 本项目与 NATSLIVE 官方无关，不代用户开通账号，也不提供绕过平台限制的能力。录制结果仅供个人留存，不得再分发；使用前请确认你自己有权使用相应账号与内容，并遵守平台条款与当地法律。

## 项目能做什么

- **桌面预约与录制**：按节目播出时间预约、开播时检查新鲜在播状态并录制；关注只提醒、不自动预约；支持补录、取消、停止与“我的预约”。
- **直播与回放**：直播使用 Streamlink 8.6.3；回放使用 N_m3u8DL-RE 0.6.0（上游仅发布 beta 构建），先固化计划再核对实际落盘的分片、字节与时长。引擎版本与校验和以 [tools.lock.json](tools.lock.json) 为准。
- **完整性判定**：以 SQLite 账本和 `verify.json` 为准，综合检查来源、边界、段序、时长、实际字节、哈希与解码；**不以退出码判成功**。
- **本地归档**：权威存储为 `media/runs/<run_id>/` 与 `media/verified/<run_id>.ts`；不自动导入旧目录，也不改写已有归档。
- **可复现离线测试**：离线测试套件全部使用本地回环与 `tests/fixtures/` 中的合成夹具，无需真实账号或外网即可复跑。

录制、账本、退出码与恢复规则的完整说明见 [docs/RELIABILITY.md](docs/RELIABILITY.md)。

## 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10/11（x64），媒体所在卷需支持 NTFS 硬链接 |
| Python | 3.11 及以上；已验证 3.12.10 |
| Python 依赖 | 见 [requirements.txt](requirements.txt)：`PySide6-Essentials==6.12.0`、`psutil==7.2.2` |
| 直播引擎 | Streamlink 8.6.3（配置为模块目录） |
| 回放引擎 | N_m3u8DL-RE 0.6.0（配置为可执行文件；上游仅发布 beta 构建） |
| 媒体检查 | PATH 中可用 FFmpeg 与 FFprobe |
| 其他 | **没有安装器**；本仓库不内置上述引擎、FFmpeg 或便携 Python |

### 安装依赖

```powershell
python -m pip install -r requirements.txt
python -B -c "import sys, PySide6, psutil; print(sys.version); print(PySide6.__version__, psutil.__version__)"
```

Streamlink 与 N_m3u8DL-RE 需自行获取，并由 `recorder/config.toml` 的 `[supervisor]` 项 `streamlink_pythonpath` 与 `n_m3u8dl_exe` 指定位置（默认 `tools/streamlink-8.6.3` 与 `tools/nm3u8dl-0.6.0/N_m3u8DL-RE.exe`）。`tools/` 不纳入版本库。

许可与第三方说明见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 快速开始

### 1. 只看界面（不联网、不录制、不保存正式预约）

在项目根目录：

```powershell
python -B .\NATSLIVE.pyw --preview
```

预览使用演示用时间、标题和简介，并禁用账号接入、环境自检、存储清理与登录项等真实入口；关闭后预览操作不保留。双击 `NATSLIVE.cmd` 或 `NATSLIVE.pyw` 默认进入正式模式。

### 2. 首次配置：账号接入与环境自检

本工具**不收集密码、不代跑自动登录**。用户本人在系统浏览器完成官方登录后，把本地续期凭据导入到 `recorder/config.toml` 中 `[paths] auth_state` 指定的位置（默认 `private_inputs/auth_state.json`，该目录被 `.gitignore` 排除）：

- **桌面端**：点击顶部「账号接入」按钮，按向导打开官方登录页登录，粘贴浏览器 `IndexedDB → firebaseLocalStorageDb` 对象 JSON（或导入本地 JSON 文件 / 在遮罩输入框填写 `refresh_token` 与公开 `api_key`），点击「验证并保存」。运行中若凭据失效（`NEEDS_REAUTH`），界面会提示并高亮「账号接入」，重新授权不会中断正在进行的录制。
- **命令行**：`python -m recorder.cli auth-status` 查看状态，`python -m recorder.cli auth-setup` 接入（支持 `--from-file <local.json>`）。交互输入不回显，不接受 `--refresh-token` / `--api-key` 明文参数；验证失败不会覆盖已有有效凭据。
- **环境自检**：`python -m recorder.cli doctor` 做只读基础检查；`doctor --deep`（以及桌面端「环境自检」弹窗）额外校验工具可执行性、凭据字段完整度、桌面依赖与媒体目录的写盘/硬链接能力，支持 `--json`。

### 3. 正式启动与日常流程

- **启动**：双击 `NATSLIVE.cmd`（或关联正确的 `.pyw`）。点击 × 默认收进托盘，右键托盘可完全退出；重复启动只保留一个实例。
- **预约**：在桌面端搜索节目，可区分名单命中与疑似出演。核对本地时间与日本时间后预约，直播默认录主机位最高画质；对没有录到的场次可在直播仍进行时尝试接录剩余部分，已确认可用的回放可另行补录，二者分别保存、不拼接。
- **停止与补录**：用“我的预约”或“录制记录”修改、取消、补录。取消只停止当前任务并保留已有文件；未知回放等待人工选择，不自动派发。录制中若发生重试、HTTP 403 或停写，详情栏会实时显示脱敏告警。
- **查找素材与空间回收**：在“录制记录”中查看每次运行的状态、批次目录、原始素材与成片；只有权威账本认可的 `media/verified/` 归档才作为完整成片使用。录制会同时保留原片/分片与成片（约 2~3 倍空间）；清理须在桌面端「设置 → 存储与清理…」或 `python -m recorder.cli reclaim` 中显式确认，默认只预览，绝不自动删除成片、`verify.json` 与账本。
- **异常恢复**：计划、磁盘、凭据或网络失败时，以界面提示和 `python -m recorder.cli reconcile` 为准；保存失败时不要假定任务已成功，先保留运行目录与日志再排查。
- **安全反馈**：不要公开上传 `private_inputs/`、`auth_state.json`、原始 `media/` 目录、带完整签名参数的 URL 或未脱敏日志。反馈问题时只提供脱敏后的错误类型、时间、运行编号与复现步骤。

### 命令行入口

从项目根运行；若在 Windows PowerShell 5.1 中终端显示异常，可先执行 `chcp 65001` 或设置 `$env:PYTHONUTF8 = '1'`：

```powershell
python -m recorder.cli doctor            # 环境自检（加 --deep 做深度校验）
python -m recorder.cli auth-status       # 凭据状态
python -m recorder.cli auth-setup        # 账号接入
python -m recorder.cli list              # 当前在播节目
python -m recorder.cli record-live --episode-id 18286 --preferred main --quality best
python -m recorder.cli record-vod --episode-gid <episode-gid> --preferred main --quality 720p
python -m recorder.cli monitor-once --episode-id 18286 --episode-id 18287
python -m recorder.cli reconcile         # 对账与恢复
python -m recorder.cli storage           # 空间分布
python -m recorder.cli reclaim --run-id <32-hex-run-id>
```

上述编号只是格式示例。退出码、并发上限、回收范围与恢复规则见 [docs/RELIABILITY.md](docs/RELIABILITY.md)。

## 本地测试

测试只依赖本机回环、合成数据与上述外部工具；不会使用生产凭据、生产账本或访问真实平台。先确保 PATH 中有 FFmpeg/FFprobe，并把 `NATSLIVE_TEST_TOOLS`（兼容 `P1_TEST_TOOLS`）指向包含 `streamlink-8.6.3/` 和 `nm3u8dl-0.6.0/` 的工具目录：

```powershell
$env:NATSLIVE_TEST_TOOLS = '<工具目录>'
$env:PATH = '<FFmpeg bin 目录>;' + $env:PATH
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
python -B -m unittest discover -s tests -v
```

`tests/fixtures/` 为最小合成夹具，SHA-256 见 `tests/fixtures/SHA256SUMS`。测试通过只代表合成/回环条件，不等于真实平台、真实账号、电源或唤醒行为已验证。

## 使用边界

- **账号接入**：仅支持本地自助导入本人续期凭据；不收集密码、不代跑登录，首次接入仍需用户本人在系统浏览器登录官方页面。
- **格式**：仅支持无加密、音视频复用的单路 MPEG-TS 直播/回放；尚不支持 fMP4、AES-128 等加密、初始化段（EXT-X-MAP）、Discontinuity 自动拼接或封装导出。
- **稳定性**：真实平台的长时录制、晚高峰网络抖动与 HTTP 403、断网恢复、真实回放写盘、并发与系统唤醒/登录项尚未取得完整通过证据；离线测试结果不构成平台稳定性证明。验收状态明细见 [docs/RELIABILITY.md](docs/RELIABILITY.md)。
- **空间**：录制原片与归档会占用多份空间，磁盘不足会中断任务；清理须由用户确认，不自动删除原片或证据。
- **合规**：非官方接口可能随时变更；账号、授权、平台条款与个人留存边界由使用者自行负责。

## 许可与免责声明

本项目源代码按 [LICENSE](LICENSE)（MIT）提供；第三方依赖与工具的许可按其各自条款执行，详见 [NOTICE](NOTICE)。软件按“现状”提供，不承诺适用于任何特定目的；录制完整性、平台可用性与账号风险由使用者自行评估。
