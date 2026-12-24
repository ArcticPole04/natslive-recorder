# 贡献指南

本项目是**非官方、个人留存用途**的 Windows 录制工具。贡献前请先确认改动符合这一定位：不代用户开通账号、不收集密码、不提供绕过平台限制的能力。

## 环境准备

| 组件 | 版本 | 说明 |
|---|---|---|
| 系统 | Windows 10/11 (x64) | 媒体所在卷需支持 NTFS 硬链接 |
| Python | 3.11+（已验证 3.12.10） | |
| Python 依赖 | `requirements.txt` | `PySide6-Essentials==6.12.0`、`psutil==7.2.2` |
| Streamlink | 8.6.3 | 以**模块目录**形式提供，不走 pip 安装到环境 |
| N_m3u8DL-RE | 0.6.0 | 可执行文件 |
| FFmpeg / FFprobe | 任意较新版本 | 需在 PATH 中 |

```powershell
python -m pip install -r requirements.txt
```

### 工具目录布局

外部工具统一放在仓库根的 `tools/`（该目录不纳入版本库），测试通过 `NATSLIVE_TEST_TOOLS` 指向它：

```
tools/
├── streamlink-8.6.3/
│   └── streamlink/          ← 必须是可直接 import 的包目录
└── nm3u8dl-0.6.0/
    └── N_m3u8DL-RE.exe
```

### 工具版本锁定

**`tools.lock.json` 是外部引擎版本的唯一事实来源。** 它钉住了版本、下载地址与 SHA-256，CI 直接从它读取并校验字节。

校验本地 `tools/` 是否与 lock 一致：

```powershell
python -B scripts/check_tools_lock.py
```

全部匹配时退出码为 `0`；哈希或版本不符时退出码为 `1` 并打印期望值与实际值。

**升级引擎的正确顺序**：

1. 更新 `tools.lock.json`（版本、tag、资源名、哈希）
2. 运行 `python -B scripts/check_tools_lock.py` 确认本地与新 lock 一致
3. 同步 `README.md`、`docs/RELIABILITY.md`、`recorder/config.toml` 中的版本描述
4. 跑完整测试后再提交

不要在 CI 或文档里硬编码版本号——CI 会校验 lock 文件的字段完整性，字段缺失会直接失败。

注意 `NATSLIVE_TEST_TOOLS` 与 `NATSLIVE_TOOLS_ROOT` 含义不同：前者直接指向 `tools/` 目录本身，后者是 `recorder/config.toml` 中相对工具路径的根。细节见 [docs/RELIABILITY.md](docs/RELIABILITY.md)。

## 跑测试

测试只使用本机回环与 `tests/fixtures/` 中的合成夹具，不访问真实平台，不使用生产凭据或生产账本。

```powershell
$env:NATSLIVE_TEST_TOOLS = '<包含 streamlink-8.6.3 与 nm3u8dl-0.6.0 的目录>'
$env:PATH = '<FFmpeg bin 目录>;' + $env:PATH
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = '*'
python -B -m unittest discover -s tests -v
```

### 快速反馈模式

设置 `NATSLIVE_FAST_TESTS=1` 会跳过所有 `@slow_integration` 标记的重型用例（真实引擎、子进程、墙钟等待），本地约 20–30 秒内完成：

```powershell
$env:NATSLIVE_FAST_TESTS = '1'
python -B -m unittest discover -s tests
```

> **注意**：fast 模式**仍需要** `tools/` 下的 Streamlink。`recorder/engine_worker.py` 在模块顶层 `import streamlink`，缺少该模块时相关用例会在导入阶段直接报错，而不是被跳过。

### 允许跳过的用例

全量离线套件（默认不设 `NATSLIVE_FAST_TESTS`）应全部通过且 **0 skipped**；仅在显式开启 `NATSLIVE_FAST_TESTS=1` 时允许跳过带有 `@slow_integration` 标记的重型集成用例。Windows Job Object 相关测试（`test_process_owner.py`）与并发回归测试不得以任何理由跳过。

### 性能基准与干净快照验收

使用无第三方依赖的 `scripts/benchmark_tests.py` 记录逐用例耗时、Top-N 慢用例、多轮劣化比与 Qt 顶层窗口残留数（`qt_widgets`，目标为 `0`）：

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$env:NATSLIVE_TEST_TOOLS = '<包含 streamlink-8.6.3 与 nm3u8dl-0.6.0 的目录>'
python -B scripts/benchmark_tests.py --fast --top 15
python -B scripts/benchmark_tests.py --repeat 2 --top 15
```

做可比前后基准或合入前验收时，建议将受控工作树复制到系统临时目录（`%TEMP%` 干净快照），并设置 `PYTHONPATH=""`、`QT_QPA_PLATFORM=offscreen`、`NATSLIVE_TEST_TOOLS=<原仓库 tools 目录>`，以验证不依赖仓库根 ACL 继承或本地缓存残留。

## 代码风格

- 行宽 120，目标版本 py311，配置见 `pyproject.toml` 的 `[tool.ruff]`。
- 提交前跑：

```powershell
ruff check .
ruff format --check .
```

- 换行符由 `.gitattributes` 统一：`*.cmd` / `*.bat` 保持 CRLF，其余 LF。不要手动改写 `tests/fixtures/**`，它们按二进制保存并由 `tests/fixtures/SHA256SUMS` 校验。

## 提交规范

使用 Conventional Commits，作用域用模块名：

```
feat(cli): add --json output to doctor
fix(ledger): reconcile recovered tasks against ledger
docs(readme): trim homepage to essentials
refactor(verify): move spec under scripts/
```

CI 会在每次 push 与 PR 上运行静态检查与 Windows 离线套件，两者都需通过。

## 安全红线

以下内容**永远不要提交、截图或上传**：

- `private_inputs/`、`auth_state*.json`、任何凭据或 token
- 原始 `media/` 目录与运行日志
- 带完整签名参数的 URL
- 未脱敏的日志或错误输出

`.gitignore` 已排除上述路径，但新增文件类型时请同步补充规则。反馈问题时只提供脱敏后的错误类型、时间、运行编号与复现步骤。

## 目录约定

| 路径 | 用途 |
|---|---|
| `recorder/` | 核心库与 CLI 入口 |
| `desktop/` | PySide6 桌面端 |
| `tests/` | 离线测试套件，与源码平级 |
| `scripts/` | 运维与一次性脚本、校验规格 |
| `docs/` | 深入文档（架构、可靠性、恢复规则） |
| `tools/` | 本地外部引擎，**不入库** |

根目录只放「一眼看懂项目是什么」的文件。阶段性的探测输出、草稿、验收记录不要放在根目录——新增此类产物请同时更新 `.gitignore`。
