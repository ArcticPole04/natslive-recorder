# NATSLIVE Recorder 架构索引

> 本文档为仓库根目录架构速查索引，目标长度 **100–150 行**。详细可靠性契约、退出码与恢复规则见 [docs/RELIABILITY.md](docs/RELIABILITY.md)；用户使用说明见 [README.md](README.md)。

## 1. 架构分层总览

本项目采用**双层单向依赖**架构，运行于 Windows 10/11（x64，NTFS 硬链接卷）：

- **`recorder/`（权威内核与 CLI）**：独立无 UI 依赖。负责账号凭据续期、GraphQL/REST 节目取址、子进程托管录制、证据核验、SQLite 账本裁决与空间回收。
- **`desktop/`（PySide6 桌面端）**：单向调用 `recorder/`。负责节目表轮询、单写入者预约状态机、单 UI 线程并发调度、双机位预约、只读本地实时观看桥接与 Fluent 3 界面。
- **`scripts/` & `tests/`**：运维诊断脚本、离线回环夹具与全离线自动化回归测试套件（不访问真实平台或生产数据）。

## 2. 根目录与运行期布局

| 路径 | 角色 |
|---|---|
| `NATSLIVE.pyw` / `NATSLIVE.cmd` | Windows 桌面端启动入口（支持 `--preview` 隔离演示模式） |
| `recorder/config.toml` | 默认运行配置（路径、API 端点、超时、并发上限、线程数） |
| `tools.lock.json` | 外部引擎锁定清单（Streamlink 8.6.3、N_m3u8DL-RE 0.6.0、FFmpeg/FFprobe） |
| `pyproject.toml` / `requirements.txt` | Ruff 静态检查规则与最小运行时依赖（`PySide6-Essentials`、`psutil`） |
| `docs/RELIABILITY.md` | 录制状态机、账本真理、退出码、恢复与验收基线文档 |
| `private_inputs/` *(忽略)* | 用户本地续期凭据 `auth_state.json` 及刷新锁（Windows 严格 ACL 收紧） |
| `state/` *(忽略)* | 桌面端状态：`plan.json`（预约计划）、`alert.json`、`desktop.log` |
| `media/` *(忽略)* | 权威媒体根目录：`ledger.sqlite`、`runs/<run_id>/`、`verified/<run_id>.ts` |
| `tools/` *(忽略)* | 用户自行放置的外部录制引擎目录（不纳入版本库） |

## 3. 核心模块索引

### 3.1 `recorder/` —— 录制、取址与账本内核

| 模块 | 职责与核心入口 |
|---|---|
| `service.py` | 可编程内核应用门面：配置/路径、工厂装配、`numeric_episode`、`record`、`monitor_once`（CLI 与桌面端共用） |
| `cli.py` | 纯命令行入口（`argparse` 参数解析、终端输出与子命令分发，薄委托 `service.py`） |
| `credential.py` | Firebase `refresh_token → ID token` 单飞刷新、跨进程文件锁 + CAS 落盘、凭据校验与导入解析 |
| `source.py` | GraphQL / REST 源取址（`SourceClient`）：在播列表、主/副机位解析、权威边界 `live_bounds()`（REST+GraphQL 合并） |
| `retry.py` / `policy.py` | 控制面有界退避重试（`RetryPolicy`、`request_json`）；纯配置、参数严格校验与三层超时对齐契约（`SupervisorConfig`、`effective_streamlink_timeouts`） |
| `supervisor.py` | 有界重试录制循环（`Supervisor`）与状态收口（重导出 `policy.py` 配置契约） |
| `backend.py` | 外部录制引擎子进程适配：直播托管 `engine_worker.py`、回放先固化计划再调 `N_m3u8DL-RE` |
| `engine_worker.py` | 独立进程运行的 Streamlink 8.6.3 适配层：分段观测、SHA-256 回执与 `events.jsonl` 实时记账 |
| `child_job.py` | Windows Job Object 绑定，确保宿主异常退出时自动回收子进程树 |
| `evidence.py` | 单次捕获证据核验（`live_evidence`、`vod_evidence`、`verdict`）：段序/字节哈希/时长/边界总赤字预算/解码 |
| `verify.py` | HLS 播放列表解析、FFprobe 时长/DTS 检查、后端日志扫描与幂等归档提交 |
| `ledger.py` | 权威 SQLite 账本（`Ledger`、`LedgerReader`）：单次运行锁、幂等防重复、对账恢复（`reconcile`）与 JSON 投影 |
| `storage.py` | 只读磁盘与运行分布巡检（`inspect_storage`）及用户确认的受控空间回收（`reclaim_runs`） |
| `doctor.py` | 分级环境自检（`run_doctor`：只读基础模式 / `--deep` 深度写盘与硬链接探测 / ACL 审计） |
| `naming.py` / `util.py` | Windows 安全路径规范化、标题映射；原子写盘、`FileLock`、ISO 时间校验、临时清理、脱敏日志与 ACL 收紧 |

### 3.2 `desktop/` —— Windows 桌面端与实时观看

| 模块 | 职责与核心入口 |
|---|---|
| `app.py` | 单实例锁（`Instance`）、`--preview` 离线沙盒入口与生产模式启动 |
| `core.py` | 单写入者预约状态机（`Planner`、`Task`、`Episode`）：双机位键（`eid` / `eid::secondary`）、全局与单场画质/时长覆盖、R10 恢复对账、故障退避与回滚 |
| `runtime.py` | 单 UI 线程调度器（`Runtime`、`Meter`）：后台任务派单与配置快照隔离、实时事件流消费（防 403/告警覆盖）、账本只读轮询 |
| `engine.py` | 桌面任务到内核的桥接（`record`、`translate`）：副机位自动解析、结果状态归一化（`ARCHIVE_NOT_READY` / `NO_CAMERA` / `FATAL`） |
| `source.py` | 节目排期拉取（含 `onAirEpisodes` 多机位预知）、公开页面补全与按 ID/URL 手动查询（`lookup_episode`） |
| `live_watch.py` | 只读本地回环实时观看服务（`LiveWatchServer`）：从 `events.jsonl` 与 `capture.ts` 动态构建虚拟 HLS 与连续 HTTP-TS，含外置播放器探测 |
| `assets/` | 浏览器双镜头观看页 `watch.html`、内置 `hls.light.min.js`（Apache-2.0）与 Fluent SVG 图标集 |
| `window.py` | 主窗口与全部弹窗（节目表、Inspector 可折叠高级选项、设置、账号接入、环境自检、存储清理、手动添加场次、实时观看入口） |
| `theme.py` / `widgets.py` / `icons.py` | Fluent 3 浅/深色 Design Tokens 与 QSS 构建、表格 Delegate / 状态胶囊组件、图标着色缓存 |
| `windows.py` | Windows 当前用户开机自启注册表管理与录制期间防休眠电源请求（`Power`） |

### 3.3 `scripts/` 与 `tests/`

- **`scripts/`**：工具锁校验（`check_tools_lock.py`）、跨尝试分片审计（`cross_attempt_audit.py`）、单/双窗口真机探针（`live_window_probe.py`、`dual_window_runner.py`）、本地一键门禁（`verify.ps1`）。
- **`tests/`**：全离线 `unittest` 套件（335+ 项，覆盖内核契约、账本真理、安全 ACL、可靠性恢复、双机位、本地实时观看、桌面 P0/P1 对齐与直播/回放重试）；合成音视频夹具位于 `tests/fixtures/`。

## 4. 核心数据流与控制流

```text
[用户 / 节目表 source.py]
        │  预约 / 手动添加 / 画质与时长覆盖
        ▼
[desktop/core.py: Planner (plan.json)] ◄── 恢复对账 (R10) ──┐
        │  tick() 产出待派单 (mode, task_key)               │
        ▼                                                   │
[desktop/runtime.py: Runtime (单 UI 线程 + Meter)]          │
        │  配置快照隔离 + 后台工作线程                        │
        ▼                                                   │
[desktop/engine.py] ──► [recorder/service.py: record()]     │
                              │                             │
                              ├─► SourceClient (取址/边界)   │
                              ├─► Ledger (ledger.sqlite 锁) ┴── 权威状态裁决
                              ├─► Supervisor + backend.py
                              │     ├─ live: engine_worker.py (Streamlink) ──► runs/<id>/a00x/{events.jsonl, capture.ts}
                              │     └─ vod:  N_m3u8DL-RE (固定计划下载)    ──► runs/<id>/a00x/capture.ts
                              └─► evidence.py + verify.py ──► 硬链接提交 ──► media/verified/<run_id>.ts

[只读旁路] desktop/live_watch.py (127.0.0.1) ──(短时只读拷贝，零句柄常驻)──► 浏览器 watch.html / MPV / VLC
```

## 5. 关键架构不变量

1. **账本唯一真理**：成片完整性仅由 `ledger.sqlite` 与 `verify.json` 决定，**绝不以子进程退出码判成功**；只对 `VERIFIED` 产物创建 `media/verified/<run_id>.ts` 硬链接。
2. **单写入者与 UI 线程边界**：`Planner` 是 `plan.json` 的唯一写入者；后台线程只通过队列向 `Runtime` 回传不可变结果与事件，严禁跨线程直接修改状态或操作 Qt 控件。
3. **双机位隔离与调度公平**：同场主/副机位拆分为独立任务键（`eid`、`eid::secondary`），互不抢占；任一机位取消或完成均同步刷新面板，避免已取消机位被误复活。
4. **三层直播超时对齐**：强制满足 `streamlink_segment_timeout (6s) ≤ stream-timeout (≤75s) ≤ stall_timeout_s (90s)`，确保单分片重试在流超时前完成，避免误杀长直播。
5. **直播边界防假通过**：边界容差封顶 `1.25s`（异常 `TARGETDURATION` 降为 `0.25s`），且要求 `start_deficit + end_deficit < boundary_tol`，兼容 API 整秒截断同时拦住任意单分片缺漏。
6. **VOD 故障精确分流**：区分未上架空归档（`ARCHIVE_NOT_READY`，允许手动补录自动退避重试）、单机位缺副机位（`NO_CAMERA`）与损坏流/复合故障（`FATAL`）。
7. **实时观看零锁冲突**：`live_watch.py` 仅绑定 `127.0.0.1`，切片读取在内存拷贝后立即释放文件句柄，绝不阻塞 `capture.ts` 归档与清理，且不改写 `recorder/` 状态。
8. **安全与恢复模式保护**：凭据目录与文件强制 Windows 用户级 ACL 收紧；日志自动脱敏签名 URL 与令牌；损坏计划恢复模式下严格禁止写盘探测、对账写入与注册表修改。

## 6. 维护约定

- **篇幅控制**：保持在 **100–150 行**，仅记录模块职责、边界契约与主链路，不堆砌函数级细节。
- **同步触发**：增删模块、重构核心状态流、变更运行期目录结构或新增架构级不变量时，必须在同一变更中同步更新本文件。
