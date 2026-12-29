# NATSLIVE Recorder V2 架构索引

> 本文档为仓库根目录架构速查索引，严格控制在 **100–150 行**。可靠性契约、完整性分档与恢复规则见 [docs/RELIABILITY.md](docs/RELIABILITY.md)；使用说明见 [README.md](README.md)。

## 1. 架构分层总览

本项目采用 **V2 单核统一架构**，运行于 Windows 10/11（x64），外部媒体依赖仅保留 **FFmpeg / FFprobe**：

- **L0 基础设施层**：`recorder.util`（零内部依赖）——原子写盘、跨进程 `FileLock`、Windows DACL 收紧、脱敏日志与回收站移动。
- **L1 纯逻辑层**：`recorder.naming`、`recorder.retry`、`recorder.metadata`——文件/系列命名规范、有界重试策略、三层系列识别规则（不依赖数据库、网络、录制或 CLI）。
- **L2 存储与鉴权层**：`recorder.db`、`recorder.credential`、`recorder.auth`——单库 `.natslive-data/app.sqlite`、Firebase `refresh_token → ID token` 单飞续期与账号状态管理。
- **L3 媒体与编排层**：`recorder.api`、`recorder.hls`、`recorder.remux`、`recorder.orchestrator`、`recorder.diagnostics`——节目/播放列表取址、原生 `urllib3` HLS 抓取引擎、单遍 MP4/TS 封装交付、录制调度/自愈与环境诊断。
- **L4 应用网关与命令层**：`recorder.commands`、`recorder.cli`（极薄入口）、`desktop.services`（桌面端**唯一**允许导入 `recorder.*` 的桥接网关）。
- **L5 桌面表现层**：`desktop.{app,window,dialogs,chrome,watch_bridge,live_watch,widgets,theme,icons,windows}`——零 `recorder.*` 直接依赖，零内部路径暴露的原生无边框 Fluent 3 UX。

## 2. 根目录与便携运行布局

| 路径 | 角色 |
|---|---|
| `NATSLIVE.pyw` / `NATSLIVE.cmd` | Windows 桌面端启动入口（支持 `--preview` 隔离演示模式） |
| `pyproject.toml` / `requirements.txt` | Ruff 规则与运行时依赖（`PySide6-Essentials`、`psutil`、`urllib3`） |
| `docs/RELIABILITY.md` / `docs/ACCEPTANCE.md` | 完整性分档、Live→VOD 自愈契约与端到端实证验收规范 |
| `.natslive-data/` *(忽略)* | 便携数据目录：`app.sqlite`（单库统一状态，schema v2）、`auth.json`（Windows ACL 收紧）与刷新锁 |
| `recordings/<系列名>/` *(默认，忽略)* | 用户可见成品目录（可在设置中更改），按三层系列识别自动归类输出 `.mp4` / `.ts` |
| `tests/fixtures/` | 最小离线合成音视频夹具（由 `SHA256SUMS` 校验） |

## 3. 核心模块索引

### 3.1 `recorder/` —— 统一核心与 CLI

| 模块 | 层级 | 职责 |
|---|---|---|
| `util.py` | L0 | 原子写盘（`write_json_atomic`）、`FileLock`、ACL 检查与收紧、脱敏日志、ISO 时间校验 |
| `naming.py` | L1 | Windows 安全文件名、目录名规范化与防重名策略 |
| `retry.py` | L1 | `RetryPolicy` 与 `request_json`（429 `Retry-After`、5xx 退避、401/404 零重试） |
| `metadata.py` | L1 | 三层系列识别（API 系列字段 → 标题模式 → 兜底分类）与输出子目录映射 |
| `db.py` | L2 | 单库 `.natslive-data/app.sqlite`：预约、任务、录制记录、设置与状态迁移 |
| `credential.py` | L2 | `TokenManager` 单飞 + CAS 刷新、错误分类、凭据导入解析与 `setup_auth_state` |
| `auth.py` | L2 | 账号接入状态、校验与凭据文件读/写封装 |
| `api.py` | L3 | NATSLIVE GraphQL/REST 客户端、在播/排期查询、机位与权威边界解析 |
| `hls.py` | L3 | 原生 `urllib3` HLS 下载引擎（直播/VOD、分片重试、并发抓取、进度回调） |
| `remux.py` | L3 | 调用 FFmpeg 单遍无损封装交付 MP4/TS，结合 FFprobe 核验音视频轨与时长 |
| `orchestrator.py` | L3 | 录制生命周期编排：并发调度、完整性裁决、Live→VOD 自动自愈与画质回退守卫 |
| `diagnostics.py` | L3 | 分级环境诊断（凭据状态/ACL、FFmpeg/FFprobe、输出目录与磁盘空间及本地数据库读写探测） |
| `commands.py` | L4 | CLI 命令实现（与桌面端共用同一核心，无重复状态机） |
| `cli.py` | L4 | 极薄命令行入口（`cli.main is commands.main`） |

### 3.2 `desktop/` —— PySide6 桌面端

| 模块 | 层级 | 职责 |
|---|---|---|
| `services.py` | L4 | 桌面端唯一 `recorder.*` 网关：统一封装预约、录制、账号、诊断、设置与事件流 |
| `app.py` | L5 | 单实例锁、`--preview` 离线沙盒与正式模式启动 |
| `window.py` / `dialogs.py` | L5 | 主窗口壳层（任务中心 4 分段 / 成片库 / 单按钮关注）与独立业务弹窗（零内部路径暴露） |
| `chrome.py` | L5 | `FramelessMainWindow` / `FramelessDialog` 原生 Win32 DWM 无边框壳层、标题栏控件与离屏回退 |
| `live_watch.py` / `watch_bridge.py` | L5 | 只读本地回环（`127.0.0.1`）实时观看服务与 UI 桥接控制器 |
| `widgets.py` / `theme.py` / `icons.py` | L5 | Fluent 3 浅/深色 Design Tokens、表格组件、状态胶囊与动态 DPR 图标缓存 |
| `windows.py` | L5 | Windows DWM 窗口属性/命中测试、当前用户开机自启注册表与录制期防休眠电源请求 |

### 3.3 `scripts/` 与 `tests/`

- **`scripts/`**：`run_acceptance.py`（端到端五维度实证验收 runner，含 Playwright MCP 与实机 Win32 DWM 门禁，见 [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)）与 `benchmark_tests.py`（耗时与 Qt 残留检查）。
- **`tests/`**：全离线 `unittest` 套件，包含 `test_architecture_boundaries.py`（AST 分层门禁）、`test_acceptance_harness.py`（验收框架契约）、`test_v2_security_and_retry.py`（ACL、单飞刷新、重试、并发锁、故障安全写盘）及各 `test_v2_*.py` 回归测试。

## 4. 核心数据流与控制流

```text
[用户 / 桌面端 window.py & dialogs.py (L5)]
        │  预约 / 立即录制 / 设置（零内部路径 UX）
        ▼
[desktop/services.py (L4 唯一网关)] ◄──────► [recorder/commands.py & cli.py (L4)]
        │                                              │
        └──────────────────┬───────────────────────────┘
                           ▼
             [recorder/orchestrator.py (L3)]
              ├─► api.py        (取址、双机位、权威起止边界)
              ├─► db.py         (.natslive-data/app.sqlite 统一状态)
              ├─► hls.py        (原生 urllib3 分片下载，实时事件)
              ├─► remux.py      (FFmpeg 单遍 MP4/TS 交付 + FFprobe 核验)
              ├─► metadata.py   (三层系列识别 → <输出目录>/<系列名>/)
              └─► 完整性裁决: COMPLETE / USABLE / FAILED
                    └─ 直播未达 COMPLETE 且存在回放 → Live→VOD 自动自愈（含画质回退守卫）

[只读旁路] desktop/live_watch.py (127.0.0.1) ──(短时只读拷贝，零锁冲突)──► 浏览器 / 外部播放器
```

## 5. 完整性分档与自愈策略

| 终态 | 判定条件 | 后续行为 |
|---|---|---|
| `COMPLETE` | 音视频轨齐全、边界与时长满足要求、无关键缺口 | 交付为 `<输出目录>/<系列名>/` 正式成品，无需补录 |
| `USABLE` | 可正常播放，但存在轻度缺口、中断或画质降级 | 保留可用成品；直播场景下若检测到可用回放则触发 Live→VOD 自愈 |
| `FAILED` | 未产出可用成品或封装/探测失败 | 保留脱敏错误摘要；若存在可用回放则自动尝试补录 |

画质与覆盖时长回退守卫约束：Live→VOD 自愈仅在新回放完整性更高、覆盖时长不明显短于直播版且未发生非预期画质劣化时替换/晋升主成品，绝不静默用低画质或截断回放覆盖直播版；分片缺口时间轴与脱敏 TS 对照记录持久化在 `artifacts.continuity_json`。

## 6. 关键架构不变量

1. **单向分层与零环依赖**：由 `tests/test_architecture_boundaries.py` 以 AST 静态扫描强制守护——`recorder.*` 永不导入 `desktop.*`，L5 表现层零 `recorder.*` 直接导入，全包零循环依赖、零跨模块私有符号导入、零函数内延迟内部导入。
2. **单库唯一事实源**：预约、任务、录制状态、设置与元数据统一存于 `.natslive-data/app.sqlite`，消除多文件双脑状态失配。
3. **零外部下载器依赖**：全链路使用原生 `urllib3` HLS 引擎，仅依赖系统 `FFmpeg` / `FFprobe` 完成封装与探测。
4. **单遍 MP4/TS 交付**：直播与回放均以单遍封装输出至 `<输出目录>/<系列名>/`，避免冗余多倍拷贝占用磁盘。
5. **三档完整性与自愈守卫**：输出状态统一归为 `COMPLETE`（完整）、`USABLE`（可用但有缺口或降级）与 `FAILED`（失败）。直播结果若不完整且检测到可用 VOD，自动触发 Live→VOD 自愈，并执行画质回退守卫，绝不静默用低画质覆盖高画质成品。
6. **零内部路径 UX**：桌面端向用户展示系列目录、成片状态与可读操作提示，屏蔽内部数据库表、临时文件名与凭据路径细节。
7. **凭据与写盘安全**：`.natslive-data/` 及 `auth.json` 在 Windows 上强制收紧用户级 DACL，并在读取时支持自愈；共享父目录不锁死但文件本体必锁；日志自动脱敏签名 URL 与令牌；原子写盘故障时保留旧文件且清理临时文件。

## 7. 维护约定

- **篇幅控制**：保持在 **100–150 行**，仅记录模块职责、分层契约与主链路，不堆砌函数级细节。
- **同步触发**：增删模块、调整依赖方向、变更数据目录或新增架构级不变量时，须在同一变更中同步更新本文件。
- **边界回归**：涉及 `recorder.*` / `desktop.*` 导入关系调整后，必须运行 `tests/test_architecture_boundaries.py` 与 `tests/test_v2_security_and_retry.py`。
