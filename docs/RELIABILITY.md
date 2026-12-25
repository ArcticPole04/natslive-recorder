# 录制、完整性与恢复（V2）

本项目使用单核 V2 架构，统一将预约、任务、录制历史与设置保存在便携目录 **`.natslive-data/app.sqlite`** 中，成品按三层系列识别直接交付至 **`<输出目录>/<系列名>/`**。

## 运行环境与凭据安全

- **外部依赖**：仅需 Python 3.11+（`requirements.txt` 含 `PySide6-Essentials`、`psutil`、`urllib3`）与 PATH 中可用的 `ffmpeg` / `ffprobe`。
- **凭据存储**：`.natslive-data/auth.json` 保存用户自行导入的续期凭据（`refresh_token` 与公开 `api_key`）。本工具不收集密码、不代跑自动登录。
- **Windows DACL 收紧与自愈**：创建或刷新专属 `.natslive-data/` 目录与 `auth.json` 时，自动将权限收紧为仅当前用户、SYSTEM 与 Administrators 可访问；加载已有宽权限文件时默认自动自愈收紧（共享父目录不会锁死，仅锁紧凭据文件本体）。
- **单飞刷新与重试**：`TokenManager` 使用条件变量 + 跨进程 `FileLock` 实现单飞刷新与 CAS（`stale_token`），并在 600s 安全边距内自动续期。控制面请求通过 `RetryPolicy` 处理 `429 Retry-After` 与 5xx 退避重试，`401`/`404` 零重试。
- **日志脱敏与写盘安全**：日志自动脱敏 URL 查询参数、签名与令牌；关键 JSON 状态使用 `write_json_atomic` 原子写入，故障时保留旧文件并清理临时文件。

## 录制与单遍交付流程

1. **取址与权威边界**：`recorder/api.py` 获取播放列表、机位信息与节目起止边界。
2. **原生 HLS 抓取**：`recorder/hls.py` 使用 `urllib3` 进行分片抓取、有界重试与实时进度上报，支持直播与回放（VOD）。
3. **单遍 MP4 / TS 封装**：`recorder/remux.py` 调用 FFmpeg 执行单遍无损封装交付，并通过 FFprobe 校验音视频轨与实际时长，避免多份副本造成磁盘膨胀。
4. **系列分类输出**：`recorder/metadata.py` 通过三层系列识别确定子目录，将成品落盘至 `<输出目录>/<系列名>/`。

## 三档完整性与自动自愈

| 状态 | 含义 |
|---|---|
| `COMPLETE` | 音视频完整，满足边界与时长要求，无关键缺口 |
| `USABLE` | 成品可正常播放，但存在边界缺口、轻度中断或画质降级 |
| `FAILED` | 未产出可用成品或校验失败 |

### Live→VOD 自动自愈与画质回退守卫

- 当一场直播结束时结果未达到 `COMPLETE`，编排器会检查该场次是否已上架可用回放（VOD）。
- 若存在可用 VOD，自动触发 **Live→VOD 自愈录制**，以完整回放补齐缺失内容。
- 自愈过程中执行**画质回退守卫**：仅在新成品完整性更高且满足画质要求时才替换/晋升主成品，避免低画质回放静默覆盖已有高画质素材。

## 桌面端只读实时观看

- `desktop/live_watch.py` 仅绑定 `127.0.0.1` 提供只读回环观看服务。
- 切片读取采用短时拷贝模式，读取后立即释放文件句柄，不阻塞录制写入与封装交付。

## 离线验证

```powershell
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
$env:QT_QPA_PLATFORM = 'offscreen'
python -B -m unittest discover -s tests -v
```

离线测试覆盖分层边界、Windows ACL 收紧与自愈、单飞刷新、重试策略、并发文件锁、故障安全原子写盘及核心 V2 模块契约。离线通过不代表真实平台网络波动、长期稳定性或账号有效性已验证；如遇异常，请先运行 `python -m recorder.cli doctor` 并提供脱敏后的错误类型与时间。

## GraphQL 查询格式兼容性（2026-12-25 更新）

### 官方客户端查询格式

自 2026-12-25 起，服务端启用了基于查询结构的白名单校验。旧版简化查询会返回：

```json
{"errors": [{"message": "Operation is not allowed"}]}
```

本项目的 `recorder/api.py` 已更新为官方 Android 客户端（v26.12.5）的查询格式：

- **必须包含 `viewer` 字段**：所有查询必须请求 `viewer { __typename ...userFields }`
- **必须包含 `__typename`**：所有节点必须包含 `__typename` 元字段
- **使用 fragment 定义**：字段通过 fragment 定义，而非内联展开
- **固定字段顺序**：查询字段顺序需与官方客户端一致

### 诊断 400 错误

当 GraphQL 请求返回 400 时，日志会记录以下诊断信息：

```
GraphQL 400 (operation rejected): message='Operation is not allowed',
  operationName=TopPage, query_hash=abc123...,
  hint='Query structure may not match server allowlist'
```

- `query_hash`：查询内容的 SHA256 前 16 位，用于追踪问题查询
- 若官方客户端更新导致查询格式变化，需重新反编译 APK 提取新查询

### 验证工具

可使用探针脚本验证新旧查询格式：

```powershell
python $env:TEMP\natslive_query_probe.py --token <firebase_id_token>
```

该脚本会同时测试旧格式和新格式，并报告哪个被服务端接受。
