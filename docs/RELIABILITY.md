# 录制、验收和恢复

**先看 SQLite 的批次状态再取片。** 只有 `VERIFIED` 的 `verified/<run_id>.ts` 是本版认可的完整归档。能打开、退出码 0、有清单或存在旧报告都不够。历史目录只保留，不导入、不接管、不删除，也不从中选本轮产物。

## 调用与部署

从项目根运行，使用 Windows 10/11（x64）、本地支持硬链接的 NTFS 卷、Python 3.11+、配置指定的 Streamlink 8.6.3 模块目录、N_m3u8DL-RE 0.6.0（上游仅发布 beta 构建），以及 PATH 中的 FFmpeg/FFprobe。引擎的确切版本、下载地址与 SHA-256 以仓库根的 `tools.lock.json` 为准，`python -B scripts/check_tools_lock.py` 可校验本地 `tools/` 是否与之一致。配置路径相对项目根，绝对路径也可。所有调用端必须使用同一 `paths.media_root`；不要并行运行绕过账本的旧录制器。新工作树不会自动携带私有配置、账号、外部引擎、运行目录或切换已有定时任务。

Python 依赖见 `requirements.txt`（PySide6-Essentials 6.12.0、psutil 7.2.2）。Streamlink、N_m3u8DL-RE 与 FFmpeg/FFprobe 需另行获取并核对版本。`recorder/config.toml` 的 `paths.auth_state` 默认是 `private_inputs/auth_state.json`，须由使用者在合法授权范围内自备；本工具不收集密码、不代跑自动登录，仅支持用户本人在系统浏览器完成官方登录后通过 `auth-setup` 或桌面端「账号接入」导入本人续期凭据。凭据文件及其专属目录自动执行 Windows 用户级 ACL 收紧，日志自动脱敏签名 URL 与令牌。

`NATSLIVE_TOOLS_ROOT` 是 `recorder/config.toml` 中**相对工具路径的根**：不设置时为仓库根，设置后解析为 `<$NATSLIVE_TOOLS_ROOT>/tools/...`（默认配置的 `tools/...` 前缀需保留）。测试用的 `NATSLIVE_TEST_TOOLS`（兼容旧名 `P1_TEST_TOOLS`）则直接指向包含 `streamlink-8.6.3/` 与 `nm3u8dl-0.6.0/` 的 `tools/` 目录，两者不是同一含义。`tools/` 不纳入版本库。

账号接入（`python -m recorder.cli auth-setup`，或桌面端「账号接入」向导）不接受 `--refresh-token` / `--api-key` 明文参数，交互输入不回显，验证失败不会覆盖已有有效凭据。`--from-file` 默认联网做一次安全校验，`--no-verify` 仅离线落盘，覆盖已有有效凭据需加 `--force`。

```powershell
python -m recorder.cli doctor
python -m recorder.cli doctor --deep
python -m recorder.cli auth-status
python -m recorder.cli auth-setup
python -m recorder.cli list
python -m recorder.cli record-live --episode-id 18286 --preferred main --quality best
python -m recorder.cli record-vod --episode-gid $episodeGid --preferred main --quality 720p
python -m recorder.cli monitor-once --episode-id 18286 --episode-id 18287
python -m recorder.cli reconcile
python -m recorder.cli storage
python -m recorder.cli reclaim --run-id <32-hex-run-id>
```

以上 ID 仅演示格式。自检分为三层边界：基础 `doctor` 严格只读，仅检查工具/目录/凭据文件存在性、字段结构与文件/目录 ACL 权限，不写盘也不验证桌面依赖或硬链接；`doctor --deep` 会额外探测工具可执行性、桌面依赖（`PySide6`/`psutil`），并在 `media_root` 或其最近已存在上级目录短暂创建并立即清理两个 `.natslive_doctor_*` 探测文件以验证写盘与同卷硬链接能力；上述两项均**不联网**，不能证明真实账号仍有效（需通过 `auth-setup` 联网校验或实际调用接口确认）。

`monitor-once` 在当前在播列表与显式白名单的交集上派单；按目标持久去重，首次接单即占用自动派单资格。失败、部分成功、被杀后均不因下一次轮询重置重试预算。被拦截的既有无产物 `FATAL` 记录最多允许自动重试 1 次；已有产物或重试后仍失败时不自动再试。根据 `ALREADY_MONITORED` 中的既有批次人工判断，确定要重录再执行 `record-live`。容量不足、目标忙时未接单，可以下次轮询再试。监控命令同步等本次派出的任务结束，不是常驻队列；超过容量的任务不保证本轮执行。

`scripts/` 随本树保留的工具包括：`check_tools_lock.py`、`live_window_probe.py`（默认只巡检，显式 `--record --episode-id N` 才走同一生产监控入口）、`live_acceptance_driver.py`（直接调用生产派单，自动模式同样去重）、`dual_window_runner.py`、`run_watch.py`、`cross_attempt_audit.py`、`resource_sampler.py`、`segment_speed_probe.py`，以及离线测试用 `_dual_selftest.py`、`legacy_isolation.py`。

## 一次录制留下什么

- **权威账本与双机位隔离**：`<media_root>/.natslive/recorder.sqlite` 是权威账本。目标键绑定节目、直播/回放、机位和画质；跨进程锁与 SQLite 事务防止同一目标同时运行。桌面端支持同场主/副双机位并发（拆分为独立任务键 `eid` 与 `eid::secondary`，互不抢占）。录制、验收到提交期间均持有目标锁；对账先检查所有未结束批次，活跃锁不抢占。
- **尝试隔离**：`runs/<run_id>/a000/` 起每次尝试使用新目录，显式记录 `capture.ts`、脱敏日志和尝试结果。即使最后一次没写出文件，也不会把早先尝试当这一次的成片。多次尝试的素材和证据分别保留，不硬拼。
- **三层超时对齐与录制预算**：直播强制执行 `streamlink_segment_timeout (默认 6.0s) ≤ stream-timeout (≤ 75s) ≤ stall_timeout_s (默认 90s)`，避免单分片抖动拖垮整条直播流；起流（含取址与计划）默认 90 秒，单场总录制预算默认 14,400 秒（CLI 可用 `--max-runtime` 覆盖，桌面端支持全局设置与单场高级选项覆盖，范围 `60–86400s`），最多重启 10 次。单任务分片并发下载线程数支持 `1–10`（默认 `1`），同时作用于直播分片与 VOD 下载。超时、非零退出和重启不获得完整资格；后续逐轨探测与全片解码各有独立超时，不计入录制预算。Windows 下载子进程先加入随属主退出而终止的 Job，再通过 stdin 下发任务；VOD 原生工具由已入 Job 的受控进程启动。
- **直播证据与权威边界核验**：直播复用 Streamlink 8.6.3 的解析、重试、缓冲与排序。`events.jsonl` 记录观察到的序号、时间、URI 指纹、写入缓冲的字节指纹和 `ENDLIST`，复读落盘文件核对；`coverage.json` 标出每段是否写入及时间缺口。权威起止边界支持 REST 与 GraphQL `Episode { id startedAt endedAt }` 合并补齐，并在直播结束瞬间对尚未落库的 `ended_at` 做有界退避重试。边界容差受物理量化上限保护（正常封顶 `1.25s`，异常 `TARGETDURATION` 降为 `0.25s`），且要求**起止总赤字严格小于容差**（`start_deficit + end_deficit < boundary_tol`），兼容平台整秒截断同时拦住任意单分片缺漏。第一次看到的滑动窗口不能当节目开头；无有效权威边界时不自动认定录全。
- **VOD 计划固化与故障分流**：VOD 将单次选出的有限播放清单固化给 N_m3u8DL-RE，`--playlist` 仅作附加一致性检查；验收核对该计划、引擎实际选择的有序分片、逐个落盘编号与拼接后的字节。仅支持无加密、音视频复用的单路 MPEG-TS；不支持分轨、字节范围、初始化段（`EXT-X-MAP`）、加密流或开放式回放。源解析精确区分三类异常：未上架空归档（`ARCHIVE_NOT_READY`，桌面端允许手动补录自动退避重试最多 5 次）、已上架单机位缺失副机位（`NO_CAMERA`）与损坏流/复合故障（`FATAL`）。临时含签名链接的清单和元数据在尝试结束时移除；异常退出后须先执行 `reconcile`，切勿将运行目录直接外发。
- **技术解码与复用复核**：两种模式均要求音视频轨存在、各轨 DTS 有样本且未回退、全片逐音视频轨 FFmpeg 解码、清单时长与实际时长相符（`decode=PASS` 不代表 `coverage=COMPLETE`）。VOD 复用需重新取址核对相同目标、清单指纹以及已发布文件的字节数和 SHA-256；URL 参数或指纹改变时保守重新下载。
- **原子发布与对账恢复**：`PUBLISHING` 是持久化发布意图。对本轮素材重新验哈希，在本批次暂存复制并刷盘，硬链接原子发布且不覆盖既有文件，再核对并提交 `VERIFIED`（原始录制与成片不是同一 inode）。`manifest.json`、`verify.json`、`index.jsonl` 按批次从数据库导出。`reconcile`（CLI 与桌面端异步对账入口共用）可重做中断发布、重建缺失索引及复核全部成片；丢失或被改动标为 `LOST`，不覆盖外来文件。
- **桌面端只读实时观看与恢复模式保护**：桌面端内置只读本地回环服务（仅绑定 `127.0.0.1`），直接读取 `events.jsonl` 与 `capture.ts` 合成虚拟 HLS 及连续 HTTP-TS 供浏览器双屏观看或外置播放器拉起，切片读取拷贝后立即关闭文件句柄，零锁冲突且绝不改写 `recorder/` 状态。当桌面计划文件 `plan.json` 损坏进入恢复模式（`recovery_needed`）时，界面强制禁用写盘探测（自检降级只读 `deep=False`）、禁用对账写入、禁用存储回收与开机自启注册表写入，直至用户显式备份并新建计划。

### 看结果

- `0`：`VERIFIED`，或 VOD 在重核后 `ALREADY_COMPLETE`。
- `2`：`UNKNOWN`（边界或机位未证实）、`PARTIAL`（存在缺口、异常或技术检查失败）；监控时也可表示无匹配或已派单。
- `1`：无可用素材、录制失败、忙、存储或对账错误（`reconcile` 在存在 `faults`、`LOST` 或孤立 `REUSE_INVALIDATED` 回执时返回 `1`，仅存在 `busy` 时返回 `2`，其余返回 `0`）。
- `INTERRUPTED` 表示属主异常退出（或对账确认属主已退出），先保留素材再决定是否重录。手动 `verify` 仅作诊断，无法凭事后清单签发归档资格；`recorder/config.toml` 的 `[verify] duration_tolerance_factor` 仅用于手动 `verify`，生产归档证据（`recorder/evidence.py`）固定使用 `0.5`，不可通过配置调宽。

**并发上限与安全回收**：CLI 受 `recorder/config.toml` 的 `[supervisor] max_concurrent` 约束；桌面端可在「设置 → 录制」配置本地 `max_concurrent`（`1–8`，默认 `2`，保存于 `state/plan.json`），动态资源准入只会在系统资源吃紧时向下收紧。`python -m recorder.cli storage`（及桌面端「设置 → 存储与清理…」）可只读查看空间分布与可回收原片/分片；`reclaim` 默认仅干跑预览，显式确认后仅将安全终态的 `runs/<run_id>/aNNN/` 移入系统回收站（绝不降级为永久删除，始终保留 `verified/` 成片、`verify.json` 与账本）。可回收范围仅限成片大小/哈希/独立性复核通过的 `VERIFIED`，以及 `FATAL`、`INTERRUPTED`；`PARTIAL`、`UNKNOWN`、`LOST` 与活跃任务一律排除。401 强刷后重放走有界瞬时重试（强刷严格限 1 次，若重放遇 404/429 将按 `RetryError` 抛出）。

## 离线验证与真实环境边界

```powershell
# 从项目根运行。NATSLIVE_TEST_TOOLS（兼容 P1_TEST_TOOLS）指向含 streamlink-8.6.3 与 nm3u8dl-0.6.0 的工具目录。
$env:NATSLIVE_TEST_TOOLS = '<工具目录>'
$env:PATH = '<FFmpeg bin 目录>;' + $env:PATH
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
python -B -m unittest discover -s tests -p "test_*.py"
```

离线测试套件（当前 360 项，零跳过通过）仅依赖本地回环、合成凭据、`tests/fixtures/` 中的最小合成媒体、真实 Streamlink/FFmpeg、受控 VOD 测试进程与离屏 PySide6 GUI 点击回归，完整覆盖串批、伪完整、边界量化总赤字、三层超时、双机位并发、只读实时观看、VOD 未上架重试、凭据 ACL、恢复模式隔离、架构分层门禁及按钮接线验证；测试绝不访问生产凭据、生产账本或真实外部服务。

**未验证边界与实机注意事项**：离线回环与合成测试结果**不构成真实平台稳定性证明**。真实平台上的长时间直播、晚高峰网络抖动与 HTTP 403、断网重连、真实 VOD 与回放工具写盘、多路高并发（尤其是双机位叠加多线程）、Windows 系统休眠唤醒定时器与登录自启，以及真实浏览器/托盘交互，仍需由使用者在合法授权环境中自行验证。录制过程同时保留原片与归档会占用约 2–3 倍磁盘空间，实际占用随素材与保留策略变化，清理前请先核对。
