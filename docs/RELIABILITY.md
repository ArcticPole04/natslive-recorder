# 录制、完整性与恢复（V2）

本项目使用单核 V2 架构，统一将预约、任务、录制历史与设置保存在便携目录 **`.natslive-data/app.sqlite`**（schema v3）中，成品按三层系列识别直接交付至 **`<输出目录>/<系列名>/`**（未自定义时默认为程序根目录下的 `recordings/`）。

## 运行环境与凭据安全

- **外部依赖**：仅需 Python 3.11+（`requirements.txt` 含 `PySide6-Essentials`、`psutil`、`urllib3`）与 PATH 中可用的 `ffmpeg` / `ffprobe`。
- **凭据存储**：`.natslive-data/auth.json` 保存用户自行导入的续期凭据（`refresh_token` 与公开 `api_key`）。本工具不收集密码、不代跑自动登录。
- **Windows DACL 收紧与自愈**：创建或刷新专属 `.natslive-data/` 目录与 `auth.json` 时，自动将权限收紧为仅当前用户、SYSTEM 与 Administrators 可访问；加载已有宽权限文件时默认自动自愈收紧（共享父目录不会锁死，仅锁紧凭据文件本体）。
- **单飞刷新与重试**：`TokenManager` 使用条件变量 + 跨进程 `FileLock` 实现单飞刷新与 CAS（`stale_token`），并在 600s 安全边距内自动续期。控制面请求通过 `RetryPolicy` 处理 `429 Retry-After` 与 5xx 退避重试，`401`/`404` 零重试。
- **日志脱敏与写盘安全**：日志自动脱敏 URL 查询参数、签名与令牌；关键 JSON 状态使用 `write_json_atomic` 原子写入，故障时保留旧文件并清理临时文件。

## 录制与单遍交付流程

1. **取址与权威边界**：`recorder/api.py` 获取播放列表、机位信息与节目起止边界。
2. **原生 HLS 抓取与断点续传**：`recorder/hls.py` 使用 `urllib3` 进行分片抓取、有界重试与实时进度上报，支持直播与回放（VOD）；VOD 中途中断后可基于尾部 SHA-256 校验安全续传（即使签名 URL 轮换），并精确记录每个缺失分片的播放列表序号、时间轴偏移与脱敏分片文件名。
3. **单遍 MP4 / TS 封装与连续性记录**：`recorder/remux.py` 调用 FFmpeg 执行单遍无损封装交付，结合 FFprobe 校验音视频轨与实际时长，并将连续性摘要与脱敏 TS 对照记录持久化到 `artifacts.continuity_json`。
4. **系列分类输出**：`recorder/metadata.py` 通过三层系列识别确定子目录，将成品落盘至 `<输出目录>/<系列名>/`。

## 三档完整性与自动自愈

| 状态 | 含义 |
|---|---|
| `COMPLETE` | 音视频完整，满足边界与时长要求，无关键缺口 |
| `USABLE` | 成品可正常播放，但存在边界缺口、轻度中断或画质降级 |
| `FAILED` | 未产出可用成品或校验失败 |

### Live→VOD 自动自愈与画质/覆盖时长回退守卫

- 当一场直播结束时结果未达到 `COMPLETE`，编排器会检查该场次是否已上架可用回放（VOD）。
- 若存在可用 VOD，自动触发 **Live→VOD 自愈录制**，以完整回放补齐缺失内容。
- 自愈过程中同时执行**画质回退守卫**与**覆盖时长守卫**：仅在新回放完整性更高、覆盖时长不明显短于直播版且未发生非预期画质劣化时才替换/晋升主成品，避免低画质或被截断的回放静默覆盖直播原版。
- 当成片存在分片缺失（`USABLE`）时，成片库以中文时间轴展示缺失位置与时长，并支持展开已脱敏的「原 TS 分片对照明细」（剔除签名查询参数，防止凭据泄漏）。

## 桌面端只读实时观看

- `desktop/live_watch.py` 仅绑定 `127.0.0.1` 提供只读回环观看服务。
- 切片读取采用短时拷贝模式，读取后立即释放文件句柄，不阻塞录制写入与封装交付。

## 离线验证

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -O -m unittest discover -s tests -v
```

离线测试覆盖分层边界、Windows ACL 收紧与自愈、单飞刷新、重试策略、并发文件锁、故障安全原子写盘及核心 V2 模块契约。如需进一步运行真实交付产物验收（FFmpeg 转封装、CLI 子进程、桌面端与浏览器闭环），请参见 [docs/ACCEPTANCE.md](ACCEPTANCE.md)。离线通过不代表真实平台网络波动、长期稳定性或账号有效性已验证；如遇异常，请先运行 `python -m recorder.cli doctor --bundle` 并提供脱敏后的诊断报告。

## GraphQL 查询格式兼容性（2026-12-25 更新）

### 服务端查询白名单

自 2026-12-25 起，服务端启用了基于精确查询字符串的白名单校验。任何改写字段、参数或空白符的自定义查询都会返回：

```json
{"errors": [{"message": "Operation is not allowed"}]}
```

本项目的 `recorder/api.py` 内置了一组与服务端白名单匹配的固定查询字符串，并按职责组合使用：

- **排期与过往回放刷新（`fetch_schedule`）**：
  1. `TopPage`：获取首页正在直播（含 `liveStreamings` 机位）、即将开播、转换中/免费回放，以及官方分类列表（`categories`）；
  2. `ScheduledEpisodes`：按游标分页补全全部即将开播场次及完整正在直播列表（有界分页 + 重复游标防环）；
  3. `FavoriteEpisodeList`：按游标分页获取当前账号已关注节目的开播、预约与过往场次（未登录时自动跳过）；
  4. `Category`：按首页返回的分类逐一补充各分类下的 Gold / 免费 / 转换中回放与排期场次。
  - 上述补充查询均采用 best-effort 降级策略：单个补充查询遇到临时网络/服务端异常时记录脱敏告警并保留已获取结果；`CredentialError` 与 `ProxyConfigError` 则立即向上抛出。
- **单场详情与流取址**：`EpisodeDetail`（节目详情、边界与直播回退）、`ArchiveDetail`（回放流与机位枚举）。

### 诊断 400 错误

当 GraphQL 请求返回 400 时，日志会记录以下诊断信息：

```
GraphQL 400 (operation rejected): message='Operation is not allowed',
  operationName=TopPage, query_hash=abc123...,
  hint='Query structure may not match server allowlist'
```

- `query_hash`：查询内容的 SHA256 前 16 位，用于追踪问题查询
- 若上游接口升级导致查询白名单变更，可运行 `python -B scripts/check_live_contract.py` 复核接口契约状态，并在 Issue 中附上脱敏后的 `operationName` 与 `query_hash` 诊断日志
