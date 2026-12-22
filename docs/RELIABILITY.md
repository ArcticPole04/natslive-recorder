# 录制、验收和恢复

**先看 SQLite 的批次状态再取片。** 只有 `VERIFIED` 的 `verified/<run_id>.ts` 是本版认可的完整归档。能打开、退出码 0、有清单或存在旧报告都不够。历史目录只保留，不导入、不接管、不删除，也不从中选本轮产物。

## 调用与部署

从项目根运行，使用 Windows、本地支持硬链接的 NTFS 卷、Python 3.11+、配置指定的 Streamlink 8.6.3 模块目录、N_m3u8DL-RE 0.6.0（上游仅发布 beta 构建），以及 PATH 中的 FFmpeg/ffprobe。引擎的确切版本、下载地址与 SHA-256 以仓库根的 `tools.lock.json` 为准，`python -B scripts/check_tools_lock.py` 可校验本地 `tools/` 是否与之一致。配置路径相对项目根，绝对路径也可。所有调用端必须用同一 `paths.media_root` 和相同的并发配置。不要并行运行绕过账本的旧录制器。新工作树不会自动携带私有配置、账号、外部引擎、运行目录或切换已有定时任务。

Python 依赖见 `requirements.txt`（PySide6-Essentials 6.12.0、psutil 7.2.2）。Streamlink、N_m3u8DL-RE 与 FFmpeg/FFprobe 需另行获取并核对版本。`recorder/config.toml` 的 `paths.auth_state` 默认是 `private_inputs/auth_state.json`，须由使用者在合法授权范围内自备；本工具不收集密码、不代跑自动登录，仅支持用户本人在浏览器完成官方登录后通过 `auth-setup` 或桌面端「账号接入」导入本人续期凭据。

`NATSLIVE_TOOLS_ROOT` 是 `recorder/config.toml` 中**相对工具路径的根**：不设置时为仓库根，设置后解析为 `<$NATSLIVE_TOOLS_ROOT>/tools/...`（默认配置的 `tools/...` 前缀需保留）。测试用的 `NATSLIVE_TEST_TOOLS`（兼容旧名 `P1_TEST_TOOLS`）则直接指向包含 `streamlink-8.6.3/` 与 `nm3u8dl-0.6.0/` 的 `tools/` 目录，两者不是同一含义。`tools/` 不纳入版本库。

账号接入（`python -m recorder.cli auth-setup`，或桌面端「账号接入」向导）只接受用户本人在系统浏览器完成官方登录后导入的本地续期凭据；不接受 `--refresh-token` / `--api-key` 明文参数，交互输入不回显，验证失败不会覆盖已有有效凭据。`--from-file` 默认联网做一次安全校验，`--no-verify` 仅离线落盘，覆盖已有有效凭据需加 `--force`。`doctor --deep` 会在 `media_root` 或其最近已存在上级目录短暂创建并立即清理两个 `.natslive_doctor_*` 探测文件，用于确认写盘与同卷硬链接能力。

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
```

以上 ID 仅演示格式。自检分为三层边界：基础 `doctor` 严格只读，仅检查工具/目录/凭据文件存在性、字段结构与文件/目录 ACL 权限，不写盘也不验证桌面依赖或硬链接；`doctor --deep` 会额外探测工具可执行性、桌面依赖（`PySide6`/`psutil`），并在 `media_root` 或其最近已存在上级目录短暂创建并立即清理两个 `.natslive_doctor_*` 探测文件以验证写盘与同卷硬链接能力；上述两项均**不联网**，不能证明真实账号仍有效（需通过 `auth-setup` 联网校验或实际调用接口确认）。`monitor-once` 在当前在播列表与显式白名单的交集上派单；按目标持久去重，首次接单即占用自动派单资格。失败、部分成功、被杀后均不因下一次轮询重置重试预算。被拦截的既有无产物 `FATAL` 记录最多允许自动重试 1 次；已有产物或重试后仍失败时不自动再试。根据 `ALREADY_MONITORED` 中的既有批次人工判断，确定要重录再执行 `record-live`。容量不足、目标忙时未接单，可以下次轮询再试。监控命令同步等本次派出的任务结束，不是常驻队列；超过容量的任务不保证本轮执行。

`scripts/` 随本树保留的工具包括：`live_window_probe.py`（默认只巡检，显式 `--record --episode-id N` 才走同一生产监控入口）、`live_acceptance_driver.py`（直接调用生产派单，自动模式同样去重）、`dual_window_runner.py`、`run_watch.py`、`cross_attempt_audit.py`、`resource_sampler.py`、`segment_speed_probe.py`，以及离线测试用 `_dual_selftest.py`、`legacy_isolation.py`。旧研究验收脚本不随公开树提供，其历史记录和成功断言不适用于本版；不要把它们当作现行验收入口。

## 一次录制留下什么

- `<media_root>/.natslive/recorder.sqlite` 是权威账本。目标键绑定节目、直播/回放、机位和画质；跨进程锁和 SQLite 事务防止同一目标同时运行。对账先检查所有未结束批次，活跃锁不抢占。默认最多两路，录制、验收到提交期间都持有目标锁。
- `runs/<run_id>/a000/` 起每次尝试使用新目录，显式记录 `capture.ts`、脱敏日志和尝试结果。即使最后一次没写出文件，也不会把早先尝试当这一次的成片。多次尝试的素材和证据分别保留，不硬拼。
- 起流（含取址及计划）和停写默认各 90 秒，总录制预算 14,400 秒，可用 `--max-runtime` 覆盖，最多重启 10 次。超时、非零退出和重启不获得完整资格。后续逐轨探测与全片解码各有独立超时，不包含在录制预算内。Windows 下载子进程先加入随属主退出而终止的 Job，再通过 stdin 下发任务；VOD 原生工具由已入 Job 的受控进程启动。
- 直播复用 Streamlink 的解析、重试、缓冲和排序。`events.jsonl` 记录观察到的序号、时间、URI 指纹、写入缓冲的字节指纹和结束标志，复读落盘文件核对。`coverage.json` 标出每段是否写入及时间缺口。必须有同一节目实际起止时间、PDT 锚点和 ENDLIST，且无漏段、冲突、时间跳变或已知中断。第一次看到的滑动窗口不能当节目开头；平台若没有提供可信边界就不自动认定录全。
- VOD 只把一次选出的有限播放清单固化给 N_m3u8DL-RE，`--playlist` 仅作附加一致性检查；验收核对该计划、引擎实际选择的有序分片、逐个落盘编号和拼接后的字节。元数据段数本身不是收片凭证。仅支持无加密、音视频复用的单路 MPEG-TS；不支持的分轨、字节范围、初始化段、开放式回放等不作完整归档。临时含签名链接的清单和元数据在尝试结束时移除；异常退出后须先执行 `reconcile`，不要把运行目录直接发给他人。分片和原片保留，请预留足够空间。
- 对两种模式都要求音视频轨存在、各轨 DTS 有样本且未回退、全片逐音视频轨 FFmpeg 解码、清单时长与实际时长相符。`decode=PASS` 不代表 `coverage=COMPLETE`。VOD 复用还需重新取址核对相同目标、清单指纹以及已发布文件的字节数和 SHA-256；URL 参数改变时保守重新下载。
- `PUBLISHING` 是持久化发布意图。对本轮素材重新验哈希，在本批次暂存复制并刷盘，硬链接原子发布且不覆盖既有文件，再核对并提交 `VERIFIED`。原始录制与成片不是同一 inode。`manifest.json`、`verify.json`、`index.jsonl` 按批次从数据库导出。`reconcile` 可重做中断发布、重建缺失索引及复核全部成片；丢失或被改动标为 `LOST`，不把外来文件覆盖掉。注意完整对账会读取全盘归档，平时启动只补未结束和导出失败的批次。

### 看结果

`0`：`VERIFIED`，或 VOD 在重核后 `ALREADY_COMPLETE`。`2`：`UNKNOWN`（边界或机位未证实）、`PARTIAL`（存在缺口、异常或技术检查失败）；监控时也可表示无匹配或已派单。`1`：无可用素材、录制失败、忙、存储或对账错误（`reconcile` 在存在 `faults`、`LOST` 或孤立 `REUSE_INVALIDATED` 回执时均返回 `1`，仅存在 `busy` 时返回 `2`，其余返回 `0`）。`INTERRUPTED` 是属主异常退出（或对账确认属主已退出）；先保留素材，再决定是否重录。手动 `verify` 只做诊断，无法凭一份事后清单签发归档资格；`recorder/config.toml` 的 `[verify] duration_tolerance_factor` 仅用于手动 `verify`，生产归档证据（`recorder/evidence.py`）固定使用 `0.5`，不可通过配置调宽。

并发上限与安全回收：所有入口（含桌面端动态准入与 CLI）统一受 `recorder/config.toml` 的 `[supervisor] max_concurrent` 硬上限约束，动态准入只能向下收紧。`python -m recorder.cli storage` 可只读查看空间分布与可回收原片/分片；`python -m recorder.cli reclaim --run-id <rid> [--execute]` 默认仅干跑预览，显式加 `--execute` 后仅将安全终态的 `runs/<run_id>/aNNN/` 移入系统回收站（绝不降级为永久删除，始终保留 `verified/` 成片、`verify.json` 与账本）。可回收范围仅限成片大小/哈希/独立性复核通过的 `VERIFIED`，以及 `FATAL`、`INTERRUPTED`；`PARTIAL`、`UNKNOWN`、`LOST` 与活跃任务一律排除。实际可恢复性取决于目标卷的 Windows 回收站策略与配额。401 强刷后重放走有界瞬时重试（强刷严格限 1 次，若重放遇 404/429 将按 `RetryError` 抛出）。

## 离线验收与开放项

```powershell
# 从项目根运行。NATSLIVE_TEST_TOOLS（兼容 P1_TEST_TOOLS）指向含 streamlink-8.6.3 与 nm3u8dl-0.6.0 的工具目录。
$env:NATSLIVE_TEST_TOOLS = '<工具目录>'
$env:PATH = '<FFmpeg bin 目录>;' + $env:PATH
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
python -B -m unittest discover -s tests -v
```

测试仅用本地回环、合成凭据、`tests/fixtures/` 中的最小合成媒体、真实 Streamlink/FFmpeg 及受控的 VOD 测试进程。覆盖串批、伪完整、错误选流、卡死、并发、强退、发布中断和索引重建。Windows 测试包含父进程强退后原生后代退出与清单回收。测试不访问生产凭据、生产账本或真实外部服务；模拟成功的路径不替代真实 N_m3u8DL-RE 验收。当前没有 18304 历史运行产物时，只允许相关两项用例跳过；其余测试应正常执行，Windows Job Object 测试不得被替代跳过。

**已知边界与未验证事项**：真实直播连续录制（A1）按用户 2026-12-17 决定人工授权免测，不是技术通过；A2 未运行；A3、A4、A5、A7、A8、A9、A10、A11 为 `PARTIAL`，A6/A6b 为 `NOT RUN`；正式验收表缺 A12 行。真实平台的长时直播、30 秒断网恢复、真实 VOD 与回放工具的写盘、双路连续并发、桌面状态持久化与系统唤醒/登录项，仍须在另行授权的真实环境由使用者复测。约 2 倍/3 倍的存储倍数是特定成功路径估算，实际占用随素材与保留策略变化，清理前须确认。不要将本地回环或合成测试结果当作平台稳定性证据。
