# 可重复执行的实证验收流程（真实交付产物 + Playwright MCP）

本文档定义 `natslive-recorder` 的端到端实证验收标准：**不以 Mock 单测替代真实交付运行**，强制覆盖浏览器 DOM/无障碍树（ARIA）闭环、真实媒体录制与转封装、CLI 只读排障与脱敏、桌面端离屏与实机 Win32 DWM 校验，以及主动注入失败场景的负面验收，并生成可供第三方独立复核的脱敏证据包。

---

## 1. 运行前提与浏览器验收依赖

- **快速模式（`--mode quick`）**：仅需 Python 3.11+（已安装 `requirements.txt`）与 PATH 中可用的 `ffmpeg` / `ffprobe`，无需 Node.js 或外网。
- **全量模式（`--mode full`，默认）**：除上述基础依赖外，浏览器维度（`web`）会通过 `npx -y @playwright/mcp@latest --browser msedge --headless --isolated` 启动无头 Microsoft Edge 执行真实 MSE 播放与无障碍树校验，因此额外需要：
  - 已安装 **Node.js / npm（`npx` 可用）**；
  - Windows 已安装 **Microsoft Edge**；
  - 首次拉取 `@playwright/mcp@latest` 时具备可用网络环境。
- **关键防呆参数**（由 `scripts/run_acceptance.py` 自动注入）：
  - `--isolated`：纯内存浏览器配置，零磁盘污染；
  - `--output-dir` 指向 `%TEMP%` 临时目录：禁止在仓库根目录生成临时文件；
  - `--redact-url-params`：自动脱敏 URL 敏感查询参数。

---

## 2. 一键可重复执行命令

所有运行产物默认输出至 `%TEMP%\natslive-acceptance-<UTC时间戳>`，**绝不写入仓库目录、不触碰 `recordings/` 或 `.natslive-data/`**，并在运行前后自动比对 `git status --porcelain=v1 -uall` 校验仓库零污染。

> **注意**：若当前 PowerShell 刚跑过离屏单测并设置了 `QT_QPA_PLATFORM=offscreen`，运行实证验收前请先清除该变量，否则实机 Win32 DWM 场景会自动 `SKIP`；另外，150% DPI 回归门禁（`desktop.win32_frameless_chrome_and_geometry`）在非 150% 缩放显示器上会在完成全部几何/黑边硬断言后显式标记 `SKIP`，避免 100% DPI 假通过。

```powershell
# 如同一终端曾设置过 offscreen，先清除
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue

# 全量实证验收（含 Playwright MCP 无头 Edge DOM/无障碍树闭环 + 实机 Win32 DWM + 全部失败探针）
python -B -O scripts/run_acceptance.py --mode full

# 快速离线验收（跳过浏览器拉起，适用于无 Node/Edge 或无外网环境）与机器可读 JSON 输出
python -B -O scripts/run_acceptance.py --mode quick --json

# 仅跑单个维度（web / security / media / cli / desktop）
python -B -O scripts/run_acceptance.py --suite web
python -B -O scripts/run_acceptance.py --suite media

# 指定证据包输出目录（必须位于仓库根目录之外且为空目录，防止污染 Git 或混入历史残留）
python -B -O scripts/run_acceptance.py --out-dir "$env:TEMP\natslive-acceptance-audit"
```

退出码契约：`0` = 所有已执行场景全部通过且 Git 校验确认仓库零改动；`1` = 存在失败场景、Git 快照不可用或仓库发生意外污染。

---

## 3. 五大交付维度与主动失败探针矩阵

| 维度 (`--suite`) | 正向交付验证 | 主动失败场景探针 (`failure_hunt`) |
|---|---|---|
| `web` (Playwright MCP + Edge) | `LiveWatchServer` + 真实 FFmpeg 合成 H.264/AAC 流；空态/双镜头 MSE 解码 (`320x180`)；布局/互换/防回声/音量控制 `aria-pressed`；浅/深色 `prefers-color-scheme` 与 `800x600` 响应式无溢出；**0 控制台错误**、**0 未命名交互控件** | ① 0 分片实测 `live.m3u8` HTTP `503 + Retry-After: 1` 及等待态提示；② 手动选镜 → 断流清零 → 新流到达自动恢复（防永久黑屏）；③ 注入瞬断 `503` → `role="alert"` 断连横幅、清除虚假 `LIVE`、锁定控件/快捷键防重建 HLS → 自动重连恢复播放 → 停服硬断连检测 |
| `security` (LiveWatch HTTP) | 正常令牌访问与 `CSP` / `X-Content-Type-Options: nosniff` / `Cache-Control: no-store` 响应头 | 缺令牌/错令牌 `403`；伪造 `Host: evil.example` 防 DNS 重绑定 `403`；`/assets/../live_watch.py` 路径穿越 `404`；陈旧 `run_gen` 与越界 `.natslive_staging` 文件 `404` |
| `media` (FFmpeg + HLS + Remux) | 真实回环 HTTP HLS + VOD 中途取消 → 签名 URL 轮换后高并发续传 → 单遍无损 `.mp4` 转封装 + `ffprobe` 校验音视频流/分辨率/时长与字节 SHA-256 | ① 篡改 `.ts` 尾部 64B 触发断点续传 SHA-256 校验失败，安全丢弃并从头重下；② 注入分片 HTTP `404` 隔离缺口且不崩溃，核验成片评级自动降级（非 `COMPLETE`） |
| `cli` (`recorder.cli` 子进程) | `--json status` 与 `--json doctor --read-only --bundle` 真实子进程调用；核验只读模式不产生 `-wal`/`-shm` 且 `app.sqlite` SHA-256 位一致 | `socks5://` 与全角 NFKC 代理凭据在解析器与真实 `recorder.cli doctor --read-only --bundle` / `record` 子进程全链路被拦截，断言明文密码在异常文本、stdout、stderr 与诊断报告中零泄露 |
| `desktop` (离屏 GUI + 实机 Win32 DWM) | ① **离屏基线**：5 个 Tab 切换零残留、全部可键盘 Tab 聚焦、任务中心 4 分段、默认双机位、无冗余 `dialog_header` / `active_streams_bar` / `unfollow_btn`、`QDialog` 无 `border-radius`、深/浅主题 WCAG AA 对比度 `>= 4.5`；② **实机 Win32 DWM（1.5x DPR）**：首帧精确 `1240x780`、`WS_POPUP` 清除与原生样式完备、`SendMessageW(WM_NCHITTEST)` 精确有限 `HTMAXBUTTON` 边界、`940x620` 最大化→还原→重启零漂移、`PrintWindow` 浅色弹窗四角零黑边 | 缺失路径通知优雅降级；设置页输入含明文密码的非法 `socks5://` 代理被拦截并显示友好中文提示，UI 文本与 Tooltip 零泄露密码 |

---

## 4. 交互式 Playwright MCP 浏览器复核参考

若使用支持 Playwright MCP 的客户端对本地「边录边看」页面进行人工探索性复核：

1. 在临时目录启动只读 `LiveWatchServer`（切勿指向生产 `.natslive-data/` 或 `recordings/`）。
2. 使用 `browser_navigate` 打开 `http://127.0.0.1:<port>/<token>/watch`。
3. 使用 `browser_snapshot` 采集无障碍树（核查所有 `button` / `combobox` / `slider` 均有清晰可读名称，切状态按钮具备 `[pressed]`，遮罩开启时底层播放器不进入焦点树）。
4. 使用 `browser_console_messages(level="warning")` 与 `browser_network_requests()` 核查 **0 Console Error** 及无 4xx/5xx 泄漏（例如 `/favicon.ico` 403）。
5. 主动制造故障（停止本地服务 / 清空流 / 切换 `browser_emulate_media` / 缩小 `browser_resize`），再次采集无障碍树验证故障提示明确且无假状态。
6. 验收完毕调用 `browser_close` 释放无头浏览器。

---

## 5. 独立复核证据包规范

每次执行均会在 `--out-dir` 生成以下可直接独立核验的文件：

- `acceptance_report.json`：机器可读总报告（含 Git `HEAD`、运行前后 `git status` 哈希、`repo_unchanged`、环境版本、每个场景的断言明细、耗时与本次产物 SHA-256；报告内仅记录相对目录名且自动脱敏系统用户路径，不泄露本机用户名）。
- `ACCEPTANCE_EVIDENCE.md`：可读摘要与复核清单。
- `playwright/aria_empty.yml`、`playwright/aria_dual_live.yml`、`playwright/aria_disconnected.yml`：Playwright MCP 实采的无障碍树快照（会话令牌已脱敏为 `<REDACTED_TOKEN>`）。
- `playwright/network_dual_live.log`：真实浏览器网络请求记录（已脱敏）。
- `cli_doctor_bundle.txt`：`recorder.cli --json doctor --read-only --bundle` 产出的真实脱敏排障报告。
