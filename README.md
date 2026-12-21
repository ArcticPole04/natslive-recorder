# NATSLIVE Recorder

**非官方、个人留存用途的 Windows 本地直播与回放录制工具。** 本项目与 NATSLIVE 官方无关，不代用户开通账号，也不提供绕过平台限制的能力。录制结果仅供个人留存，不得再分发；使用前请确认你自己有权使用相应账号与内容，并遵守平台条款与当地法律。

> **当前状态（2026-12-21）**：已完成源码清场、桌面持久化/账本一致/长直播接续修复，以及本地自助账号接入与完整环境自检。真实平台长期稳定性与正式验收仍有多项 `PARTIAL`/`NOT RUN` 缺口（详见文末“已知限制与验收状态”），请在了解边界后用于个人留存。

## 项目能做什么

- **桌面预约与录制**：按节目播出时间预约、开播时检查新鲜在播状态并录制；关注只提醒、不自动预约；支持补录、取消、停止与“我的预约”。
- **直播与回放**：直播使用 Streamlink 8.6.3；回放使用 N_m3u8DL-RE 0.6.0，先固化计划再核对实际落盘的分片、字节与时长。
- **完整性判定**：以 SQLite 账本和 `verify.json` 为准，综合检查来源、边界、段序、时长、实际字节、哈希与解码；**不以退出码判成功**。
- **本地归档**：权威存储为 `media/runs/<run_id>/` 与 `media/verified/<run_id>.ts`；不自动导入旧目录，也不改写已有归档。
- **可复现离线测试**：离线测试套件全部使用本地回环与 `tests/fixtures/` 中的合成夹具，无需真实账号或外网即可复跑。

更完整的录制、账本与恢复规则见 [docs/RELIABILITY.md](docs/RELIABILITY.md)。

## 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10/11（x64），媒体所在卷需支持 NTFS 硬链接 |
| Python | 3.11 及以上；已验证 3.12.10 |
| Python 依赖 | 见 [requirements.txt](requirements.txt)：`PySide6-Essentials==6.12.0`、`psutil==7.2.2` |
| 直播引擎 | Streamlink 8.6.3（配置为模块目录） |
| 回放引擎 | N_m3u8DL-RE 0.6.0（配置为可执行文件） |
| 媒体检查 | PATH 中可用 FFmpeg 与 FFprobe |
| 其他 | **没有安装器**；本仓库不内置上述引擎、FFmpeg 或便携 Python |

许可与第三方说明见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

### 安装依赖

```powershell
python -m pip install -r requirements.txt
python -B -c "import sys, PySide6, psutil; print(sys.version); print(PySide6.__version__, psutil.__version__)"
```

Streamlink 与 N_m3u8DL-RE 需自行获取，并由 `recorder/config.toml` 的 `[supervisor]` 项 `streamlink_pythonpath` 与 `n_m3u8dl_exe` 指定位置（默认 `tools/streamlink-8.6.3` 与 `tools/nm3u8dl-0.6.0/N_m3u8DL-RE.exe`）。`NATSLIVE_TOOLS_ROOT` 是 `recorder/config.toml` 中**相对工具路径的根**：不设置时为仓库根，设置后解析为 `<$NATSLIVE_TOOLS_ROOT>/tools/...`（默认配置的 `tools/...` 前缀需保留）。测试用的 `NATSLIVE_TEST_TOOLS`（兼容旧名 `P1_TEST_TOOLS`）则直接指向包含 `streamlink-8.6.3/` 与 `nm3u8dl-0.6.0/` 的 `tools/` 目录，两者不是同一含义。`tools/` 不纳入版本库。

## 快速开始

### 1. 只看界面（不联网、不录制、不保存正式预约）

在项目根目录：

```powershell
python -B .\NATSLIVE.pyw --preview
```

预览使用演示用时间、标题和简介，不联网、不录制、不保存正式预约，并会禁用账号接入、环境自检、存储清理与登录项等真实入口；关闭后预览操作不保留。双击 `NATSLIVE.cmd` 或 `NATSLIVE.pyw` 默认进入正式模式（见下方第 3 节）。

### 2. 首次配置：本地自助账号接入与环境自检

本工具**不收集密码、不代跑自动登录**，仅支持用户本人在浏览器完成官方登录后，将本地续期凭据安全导入到 `recorder/config.toml` 中 `[paths] auth_state` 指定的位置（默认 `private_inputs/auth_state.json`，该目录被 `.gitignore` 排除）：

- **桌面端**：点击顶部「账号接入」按钮，按向导在系统默认浏览器打开官方登录页登录，粘贴浏览器 `IndexedDB → firebaseLocalStorageDb` 对象 JSON（或导入本地 JSON 文件 / 在遮罩输入框填写 `refresh_token` 与公开 `api_key`），点击「验证并保存」。运行中若凭据失效（`NEEDS_REAUTH`），界面会直接提示并高亮「账号接入」，重新授权不会中断正在进行的录制。
- **命令行**：
  ```powershell
  python -m recorder.cli auth-status
  python -m recorder.cli auth-setup
  # 或从本地 JSON 文件导入（默认联网做 1 次安全校验；--no-verify 仅离线落盘，覆盖已有有效凭据需加 --force）
  python -m recorder.cli auth-setup --from-file <local.json>
  ```
  命令行不接受 `--refresh-token` / `--api-key` 明文参数，交互输入不回显；验证成功后持久化服务器可能轮换后的 `refresh_token` 与新 `id_token`，验证失败不会覆盖已有有效凭据。不要提交、截图或上传 `private_inputs/`、`auth_state.json`、`media/` 或含原始响应的运行日志。

- **环境自检**：
  - `python -m recorder.cli doctor`：只读基础检查（工具/目录/凭据文件存在性与多级媒体目录上级检查），无磁盘副作用。
  - `python -m recorder.cli doctor --deep`（以及桌面端「环境自检」弹窗）：深度校验工具可执行性、凭据字段完整度、桌面依赖（`PySide6`/`psutil`）以及媒体目录的**写盘与同卷硬链接能力**（会在 `media_root` 或其最近已存在上级目录短暂创建并立即清理两个 `.natslive_doctor_*` 探测文件）。支持 `--json` 输出结构化结果。

### 3. 正式启动与日常流程

- **启动**：双击 `NATSLIVE.cmd`（或关联正确的 `.pyw`）。点击 × 默认收进托盘；右键托盘可完全退出；没有可用托盘时关窗会走退出流程。重复启动只保留一个实例。
- **预约**：在桌面端搜索节目；可区分名单命中与疑似出演。核对本地时间与日本时间后预约，直播默认录主机位最高画质；对没有录到的场次可在直播仍进行时优先尝试接录剩余部分，已确认可用的回放可另行补录，二者分别保存，不拼接。
- **停止与补录**：用“我的预约”或“录制记录”修改、取消、补录。取消只停止当前任务并保留已有文件；未知回放等待人工选择，不自动派发。录制中若发生重试、HTTP 403 或停写，详情栏会实时显示脱敏告警；并发数统一受 `recorder/config.toml` 的 `[supervisor] max_concurrent` 硬上限约束。
- **查找素材与空间回收**：在“录制记录”中查看每次运行的状态、批次目录、原始素材与成片；只有权威账本认可的 `media/verified/` 归档才作为完整成片使用（如 `media/` 下存在旧版历史目录，本工具不会自动迁移或改写）。录制会同时保留原片/分片与成片（约 2~3 倍空间）；可在桌面端「设置 → 存储与清理…」或命令行 `python -m recorder.cli storage` / `python -m recorder.cli reclaim --run-id <rid> [--execute]` 查看空间分布并在显式确认后将可安全回收的终态运行（仅限成片大小/哈希/独立性复核通过的 `VERIFIED` 以及 `FATAL`、`INTERRUPTED`；`PARTIAL`、`UNKNOWN`、`LOST` 与活跃任务均排除）的 `runs/<run_id>/aNNN/` 请求移入系统回收站（实际可恢复性取决于目标卷的 Windows 回收站策略与配额；始终保留 `verified/` 成片、`verify.json` 与账本，绝不自动删除）。
- **异常恢复**：计划、磁盘、凭据或网络失败时，以界面提示和 `recorder/cli.py` 的 `reconcile` 为准；保存失败时不要假定任务已成功。保留运行目录与日志后再排查。
- **安全反馈**：不要公开上传 `private_inputs/`、`auth_state.json`、原始 `media/` 目录、带完整签名参数的 URL 或未脱敏日志。反馈问题时只提供脱敏后的错误类型、时间、运行编号与复现步骤。

命令行入口（从项目根运行；若在旧版 Windows PowerShell 5.1 中终端字体/代码页显示异常，可先执行 `chcp 65001` 或设置 `$env:PYTHONUTF8 = '1'`）：

```powershell
python -m recorder.cli doctor
python -m recorder.cli doctor --deep
python -m recorder.cli auth-status
python -m recorder.cli auth-setup
python -m recorder.cli list
python -m recorder.cli record-live --episode-id 18286 --preferred main --quality best
python -m recorder.cli record-vod --episode-gid <episode-gid> --preferred main --quality 720p
python -m recorder.cli monitor-once --episode-id 18286 --episode-id 18287
python -m recorder.cli reconcile
python -m recorder.cli storage
python -m recorder.cli reclaim --run-id <32-hex-run-id>
```

上述编号只是格式示例。更详细的退出码、并发与恢复说明见 [docs/RELIABILITY.md](docs/RELIABILITY.md)。

## 本地测试

测试只依赖本机回环、合成数据与上述外部工具；不会使用生产凭据、生产账本或访问真实平台。先确保 PATH 中有 FFmpeg/FFprobe，并把 `NATSLIVE_TEST_TOOLS`（兼容 `P1_TEST_TOOLS`）指向包含 `streamlink-8.6.3/` 和 `nm3u8dl-0.6.0/` 的工具目录：

```powershell
$env:NATSLIVE_TEST_TOOLS = '<工具目录>'
$env:PATH = '<FFmpeg bin 目录>;' + $env:PATH
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
python -B -m unittest discover -s tests -v
```

- 全部离线套件（含 `scripts/` 辅助工具测试）已统一收归 `tests/`，共 229 项。
- 当前没有本地 18304 历史运行产物时，只允许相关两处用例跳过（`test_cross_attempt_audit.py` 与 `test_run_watch.py` 的 18304 回放）；其余应全部通过。
- `tests/fixtures/` 为最小合成夹具，SHA-256 见 `tests/fixtures/SHA256SUMS`。
- 测试通过只代表合成/回环条件，不等于真实平台、真实账号、电源或唤醒行为已验证。

## 已知限制与验收状态

以下限制需要在把本项目用于真实录制前了解：

- **验收结论尚未通过**：当前没有任何验收项可标 `VERIFIED`。正式验收口径中，技术 `VERIFIED` 0 项、`PARTIAL` 8 项（A3、A4、A5、A7、A8、A9、A10、A11）、`NOT RUN` 3 项（A2、A6、A6b）；A1 按用户 2026-12-17 的人工授权决定「人工授权放行（免测）」，不是技术复核通过；正式验收表还有 A12 缺行这一既有缺口。
- **账号接入边界**：提供本地自助账号接入与失效重连向导，但不收集密码、不代跑登录；首次接入仍需用户本人在系统浏览器登录官方页面并导入本人续期凭据。
- **真实链路与资料有限**：桌面持久化、权威账本一致展示与长直播接续已补齐离线回归，但真实平台直播/回放的长时间稳定性、晚高峰网络抖动/HTTP 403/缺口恢复、断网恢复、真实回放写盘、并发与系统唤醒/登录项都未取得完整通过证据。
- **格式边界**：仅支持无加密、音视频复用的单路 MPEG-TS 直播/回放；尚不支持 fMP4、AES-128 等加密、初始化段（EXT-X-MAP）、Discontinuity 自动拼接或封装导出（A6/A6b 未运行）。
- **空间与清理**：录制原片与归档会占用多份空间，磁盘不足会中断任务；清理须由用户确认，不自动删除原片或证据。
- **平台与合规**：非官方接口可能随时变更；账号、授权、平台条款与个人留存边界由使用者自行负责。

## 许可与免责声明

本项目源代码按 [LICENSE](LICENSE)（MIT）提供；第三方依赖与工具的许可按其各自条款执行，详见 [NOTICE](NOTICE)。软件按“现状”提供，不承诺适用于任何特定目的；录制完整性、平台可用性与账号风险由使用者自行评估。
