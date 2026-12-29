# 可重复执行的实证验收流程（Playwright MCP + 真实交付产物）

本文档定义 `natslive-recorder` 的端到端实证验收标准：**不以 Mock 单测替代真实交付运行**，强制覆盖浏览器 DOM/无障碍树（ARIA）闭环、真实媒体录制与转封装、CLI 只读排障与脱敏、桌面端 GUI 交互，以及主动注入失败场景的负面验收，并生成可供第三方独立复核的脱敏证据包。

---

## 1. T3 Code 中的 Playwright MCP 接入配置

Windows 本机已安装 Microsoft Edge（无 Chrome），T3 Code 通过 `t3_mcp_server_update` 注册了名为 `playwright` 的 MCP 服务器（勿直接手改 `settings.json`）：

- **名称**：`playwright`
- **命令**：`cmd.exe`
- **参数**：
  ```json
  [
    "/c", "npx", "-y", "@playwright/mcp@latest",
    "--browser", "msedge",
    "--headless",
    "--isolated",
    "--viewport-size", "1280x720",
    "--output-dir", "%TEMP%\\playwright-mcp",
    "--redact-url-params", "access_token,token,password,key"
  ]
  ```
- **关键防呆参数**：
  - `--browser msedge`：绑定系统自带 Edge，避免因缺少 Chrome 启动失败；
  - `--isolated`：纯内存浏览器配置，零磁盘污染；
  - `--output-dir` 指向临时目录：禁止在仓库根目录生成 `.playwright-mcp/`；
  - `--redact-url-params`：自动脱敏 URL 敏感参数。

---

## 2. 一键可重复执行命令

所有运行产物默认输出至 `%TEMP%\natslive-acceptance-<UTC时间戳>`，**绝不写入仓库目录、不触碰 `media/` 或 `.natslive-data/`**，并在运行前后自动比对 `git status --porcelain=v1 -uall` 校验仓库零污染。

```powershell
# 全量实证验收（含 Playwright MCP 无头 Edge DOM/无障碍树闭环 + 全部失败探针）
python -B scripts/run_acceptance.py

# 仅跑单个维度（web / security / media / cli / desktop）
python -B scripts/run_acceptance.py --suite web
python -B scripts/run_acceptance.py --suite media

# 快速离线验收（跳过浏览器拉起，适用于无 Node/Edge 的 CI 环境）与机器可读 JSON 输出
python -B scripts/run_acceptance.py --mode quick --json

# 指定证据包输出目录（必须位于仓库根目录之外且为空目录，防止污染 Git 或混入历史残留）
python -B scripts/run_acceptance.py --out-dir "$env:TEMP\natslive-acceptance-audit"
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
| `desktop` (PySide6 离屏 GUI) | 真实 `Window` 5 个 Tab 切换零选中残留；取消通知跳转文件位置；设置弹窗高度 `<= 600px`；深/浅主题 WCAG AA 对比度 `>= 4.5` | 缺失路径通知优雅降级；设置页输入含明文密码的非法 `socks5://` 代理被拦截并显示友好中文提示，UI 文本与 Tooltip 零泄露密码 |

---

## 4. 在 T3 Code 中进行交互式 Playwright MCP 闭环复核

若需在会话内人工驱动 Playwright MCP 进行探索性 DOM/无障碍树复核：

1. 启动临时本地只读流服务（指向临时目录，勿用生产 `media/`）。
2. 调用 `browser_navigate` 打开 `http://127.0.0.1:<port>/<token>/watch`。
3. 调用 `browser_snapshot` 采集无障碍树（核查所有 `button` / `combobox` / `slider` 均有清晰可读名称，切状态按钮具备 `[pressed]`，遮罩开启时底层播放器不进入焦点树）。
4. 调用 `browser_console_messages(level="warning")` 与 `browser_network_requests()` 核查 **0 Console Error** 及无 4xx/5xx 泄漏（例如 `/favicon.ico` 403）。
5. 主动制造故障（停止本地服务 / 清空流 / 切换 `browser_emulate_media` / 缩小 `browser_resize`），再次调用 `browser_snapshot` 验证故障提示明确且无假状态。
6. 验收完毕调用 `browser_close` 释放无头浏览器。

---

## 5. 独立复核证据包规范

每次执行均会在 `--out-dir` 生成以下可直接独立核验的文件：

- `acceptance_report.json`：机器可读总报告（含 Git `HEAD`、运行前后 `git status` 哈希、`repo_unchanged`、环境版本、每个场景的断言明细、耗时与本次产物 SHA-256；报告内仅记录相对目录名且自动脱敏系统用户路径，不泄露本机用户名）。
- `ACCEPTANCE_EVIDENCE.md`：可读摘要与复核清单。
- `playwright/aria_empty.yml`、`playwright/aria_dual_live.yml`、`playwright/aria_disconnected.yml`：Playwright MCP 实采的无障碍树快照（会话令牌已脱敏为 `<REDACTED_TOKEN>`）。
- `playwright/network_dual_live.log`：真实浏览器网络请求记录（已脱敏）。
- `cli_doctor_bundle.txt`：`recorder.cli --json doctor --read-only --bundle` 产出的真实脱敏排障报告。
