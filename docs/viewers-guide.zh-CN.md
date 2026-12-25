> 🌐 Language: [English](./viewers-guide.md) | **简体中文**

# Skydive Observe Helper — Viewers 与回放工具使用指南

本文汇总了 `skydive-observe-helper` 仓库中当前所有可用的可视化 Viewer、自动录屏归档与命令行观测工具，说明**今天即可在 macOS 上直接体验的启动步骤**，并明确区分已上线的 `skydive-trace` 网页 Viewer 与刚完成设计评审的下一代 **Skydive Trace Explorer**。

---

## 现有工具与 Viewer 一览

| 工具 / Viewer | 当前状态 | 适用对象 | 核心启动命令 | 适用场景 |
| --- | --- | --- | --- | --- |
| **`skydive-trace` 网页回放 Viewer**（`skydive-trace/skydive_trace.py`） | **现成可用，随时体验** | ChatGPT Skydive（macOS） | `python3 skydive-trace/skydive_trace.py serve --name test-run` → 打开 `http://127.0.0.1:8765` | 实时录制与交互式网页时间线回放（点击、按键、截帧、推理/编码/网络多泳道） |
| **`skydive-auto-record` 自动录屏归档**（`bin/skydive-auto-record`） | **现成可用，已常驻运行** | Copilot Skydive & ChatGPT Skydive（macOS & Windows） | `skydive-auto-record start` → 查看 `~/Desktop/copilot-skydive-logs/` | 零人工介入自动录制音画零漂移 HEVC/AAC 视频（`recording.mov`）、切片 `events.jsonl`、模型输入帧 `frames/*.jpg` 与 `summary.md` |
| **`skydive-observe` 命令行 + Wireshark 套件**（`skydive-observe/sd.sh`） | **现成可用** | ChatGPT Skydive（macOS） | `./skydive-observe/sd.sh all` / `./skydive-observe/sd.sh explain <pcap>` | 深度 HTTP / WebRTC / TLS 抓包与系统统一日志分析，自动产出 `report.md` 和 `timeline.csv` |
| **下一代 `Skydive Trace Explorer`**（`docs/skydive-trace-explorer-design.md`） | **设计文档已合入（PR #6），代码待实现** | Copilot Skydive（`copilot-auto-*` 归档） | *（规划中的零构建单页工作台）* | 视频主时钟联动、`frames/*.jpg` 坐标准星 Wire X-Ray、Prompt Cache / 滚动 TPM 与 429 诊断视图 |

---

## 1. 立刻体验本地网页 Viewer（`skydive-trace`）

`skydive-trace` 是一个纯本地运行的 Python HTTP 服务 + 静态网页前端（`skydive-trace/web/`），可将 Skydive 的每一步操作与鼠标点击、按键、前台切换、截屏画面及系统泳道对齐展示，所有数据 100% 留在本机不上传。

### 第一步：编译原生探针（首次运行前执行一次）

```bash
cd ~/repos/skydive-observe-helper
make install
```

该命令会编译 `skydive-trace/probe/sdprobe`（鼠标/按键/前台应用探针）与 `skydive-trace/probe/sdoverlay`（浮层窗口与 OCR 探针），同时编译 macOS 15+ 原生录制器 `.build/skydive-capture` 并建立 CLI 软链。

> **macOS 权限提示（按需授予给运行命令的终端，如 `iTerm2` / `Terminal`）**：
> - **屏幕录制**：用于录制同步缩放帧（`frames/`）。
> - **辅助功能**（及可选**输入监控**）：让点击步骤带上被点控件的无障碍名称、并捕获字母按键。未授权时仍可正常运行，仅缺失控件名和字母键明细。

### 第二步：启动本地网页服务

```bash
cd ~/repos/skydive-observe-helper/skydive-trace
python3 skydive_trace.py serve --name my-demo
```

常用启动参数：
- `--port 8765`：指定监听端口（默认 `8765`）
- `--no-record`：**仅浏览/回放历史记录**，启动时不立即开始新录制
- `--no-frames`：关闭截图帧采集（长时间跑测时降低磁盘与 CPU 占用）
- `--name <名称>`：为本次录制命名，数据保存在 `skydive-trace/runs/`

### 第三步：在浏览器中打开并操作

浏览器访问 **[http://127.0.0.1:8765](http://127.0.0.1:8765)**：

- **右上角控制栏**：
  - 开始 / 停止实时录制
  - 在实时运行中手动打点（书签标记）
  - **回溯导入**过去某个时间段（即使忘记提前开录，也能从 Skydive 本地任务库 + macOS 系统日志拉出时间线）
- **左侧步骤列表 & 截帧预览**：按步骤查看每条模型指令对应的鼠标点击坐标、按键、前台 App 切换与屏幕画面。
- **底部多泳道时间线**：同步呈现推理块、执行结果、截屏时机、视频编码帧率与每秒网络吞吐。
- **常用快捷键**：
  - `←` / `→`：切换上一步 / 下一步
  - `空格`：播放 / 暂停回放
  - 时间线上滚轮：放大 / 缩小时间尺度
  - 时间线上拖动：左右平移
  - 点击时间线任意位置：快速跳转播放头

### 第四步：命令行回溯导入历史时段（可选）

如果想把刚刚发生过的一段时间导入到同一个网页 Viewer 中查看：

```bash
cd ~/repos/skydive-observe-helper/skydive-trace
python3 skydive_trace.py import \
  --start "2026-12-25 11:45:00" \
  --end   "2026-12-25 11:50:00" \
  --name  backfill-demo

# 随后以纯回放模式打开网页浏览所有已录制与已导入记录：
python3 skydive_trace.py serve --no-record
```

> **数据说明**：ChatGPT Skydive 在本地 SQLite 中会对指令正文与推理内容加密，因此 `skydive-trace` 展示的是任务库元数据（类型、时间、体积、结果数量）与外部原生探针观测到的物理界面效果的关联视图。

---

## 2. 查看 `Copilot Skydive` 自动录屏归档（`skydive-auto-record`）

**双击 `replay.html` 即可离线查看。** macOS 录制器在写完归档摘要后自动生成回放，
即使生成失败也会保留录屏。旧归档、macOS 和 Windows 的 JSONL 可以用同一工具生成：

```bash
# 仅需 Python 3.9+ 标准库。make install 后可省略 bin/ 前缀。
bin/skydive-replay ./copilot-auto-example --open
bin/skydive-replay ./events-20260101.jsonl --sid example --out example.html
bin/skydive-replay ./copilot-auto-example --portable --out share.html
bin/skydive-replay --all ~/Desktop/copilot-skydive-logs
```

默认输出到日志同目录的 `replay.html`。每日混合日志默认选择最后活跃的 SID；
需要保留多份报告时，分别指定 SID 和输出名。`--all` 逐个更新 `copilot-auto-*` 归档。
报告包含所选会话的事件、文本和 Wire。普通报告通过相对路径引用截图和可选的
`recording.mov` 或 `recording.mp4`，移动时请保留目录结构。`--portable` 将截图嵌入
单文件，不包含视频。若相对链接会暴露用户主目录，工具也会内嵌图片或省略视频。

从会话目录搜索或筛选用户轮次，再逐个查看独立的 **LLM Round**。语音泳道可切换
“触发 Turn”和“最后发声”两个时间零点。按键、笔画、原始 Wire 和事件列表均可展开。
点击截图放大或对比后续画面；打开录屏抽屉后，点击轮次可跳转。**实测**是直接记录，
**≈推算**是根据已有时间计算，**◇推断**表示按事件顺序或文件名关联的候选证据。
没有视频时钟锚点时，以首条事件近似对齐。没有收到模型回复的用户轮次也会保留。

针对 **Copilot Skydive**，后台守护进程 `skydive-auto-record` 会在每次语音或桌面任务启动时自动调用 macOS 原生 `ScreenCaptureKit` 录制音画 0 漂移的 HEVC + AAC 视频，并自动切片完整遥测：

```bash
skydive-auto-record start      # 启动后台自动录屏守护进程
skydive-auto-record status     # 查看守护进程状态与当前录制会话
skydive-auto-record stop       # 优雅结束录制并停止守护进程
```

每次完整会话会自动归档到：
```text
~/Desktop/copilot-skydive-logs/copilot-auto-<sid>-<YYYYMMDD-HHMMSS>/
├── recording.mov        # 原生 ScreenCaptureKit HEVC + 麦克风/系统音混合 AAC（0ms 音画偏移）
├── events.jsonl         # 完整遥测事件流（VAD、Smart-Turn、原始 DSL、工具耗时、Token/缓存用量）
├── replay.html          # 会话总览、用户轮次与每次模型决策的离线回放
├── frames/              # 每一轮实际发给模型的 JPEG 截图（t001-s000-input.jpg 等）
├── summary.md           # 人类可读的本轮提示词与统计摘要
└── summary.meta.json    # 结构化录制健康元数据（后端、音频峰值、丢包统计等）
```

日常快速查看最新一次真机录屏：

```bash
# 在访达中打开最新一次归档目录
LATEST=$(ls -dt ~/Desktop/copilot-skydive-logs/copilot-auto-* | head -n 1)
open "$LATEST"

# 直接用 QuickTime 播放音画同步的录屏视频
open "$LATEST/recording.mov"

# 查看结构化摘要
cat "$LATEST/summary.md"
```

---

## 3. 命令行抓包与深度观测（`skydive-observe`）

需要深入排查 WebRTC（STUN / DTLS / SRTP / RTCP / DataChannel）、TLS SNI、HTTP 请求周期或 macOS 系统媒体日志时，可使用 `skydive-observe`：

```bash
cd ~/repos/skydive-observe-helper
./skydive-observe/sd.sh all                  # 全量采集（网络 + HTTP + DB + 探针 + 浮层 + pcap）
SD_NO_CAPTURE=1 ./skydive-observe/sd.sh all  # 跳过 tcpdump 抓包（无需 sudo）
./skydive-observe/sd.sh explain <file.pcap>  # 离线解析已保存的 pcap 协议明细
```

按 `Ctrl+C` 停止采集后会自动调用 `sd_analyze.py` 生成 `report.md` 与 `timeline.csv`。更多细节见 [`skydive-observe/README.md`](../skydive-observe/README.md)，也可执行 `make install-wireshark-profile` 安装 Wireshark 快捷过滤按钮。

---

## 4. 路线图：下一代 `Skydive Trace Explorer`（面向 `copilot-auto-*` 归档）

由于现有的 `skydive-trace` 网页 Viewer 最初是面向 ChatGPT Skydive 的本地 SQLite 任务库构建的，我们已在以下两份设计文档中完成了专门面向 **Copilot Skydive `copilot-auto-*` 归档**的下一代浏览器工作台设计：

- [Skydive Trace Explorer 设计方案（中文）](./skydive-trace-explorer-design.md) | [English Design Doc](./skydive-trace-explorer-design.en.md)
- [Observe Helper 能力审计与下一代信号设计（中文）](./observe-helper-audit-and-nextgen-signals.md) | [English Audit Doc](./observe-helper-audit-and-nextgen-signals.en.md)

**当前进度**：架构与 UI 设计文档已评审合入（`PR #6`），可直接在浏览器中加载 `~/Desktop/copilot-skydive-logs/copilot-auto-*` 目录并联动 `<video>` 播放头、在模型输入图上叠画坐标准星（Wire X-Ray）及展示 Prompt Cache / 60s 滚动 TPM / HTTP 429 曲线的交互式页面（`explore/index.html`）为下一阶段待实现的交付项。
