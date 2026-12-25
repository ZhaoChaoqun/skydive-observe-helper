> 🌐 Language: [English](./observe-helper-audit-and-nextgen-signals.en.md) | [简体中文](./observe-helper-audit-and-nextgen-signals.md)

# `skydive-observe-helper` 可观测性完备度审计与下一代 macOS 信号路线图

> **核验基线**：`ZhaoChaoqun/skydive-observe-helper` @ `origin/main` (`12d0f4b`)  
> **审计范围**：全仓库源码静态核验 + 本机历史真实归档实测（共 **115** 份归档：原版 `auto-s*` 33 份、原版手动 `session-*` 7 份、Copilot `copilot-auto-*` 49 份、Copilot 旧版 `session-*` 26 份；含 106 个 `.mov`、40 份原版观测报告、38 份 `media.pcap`、35 份 `media-*.raw.log`）  
> **圆桌共识来源**：**Copilot + Gemini + Codex** 联合审计并交叉核对全部仓库路径与行号。  
> **参与声明**：本轮多方圆桌中，**Grok 明确弃权**，未参与第三方运行时扩展采集审计与路线设计（其认为鼠标轨迹采集及跨应用网络/数据库/进程观测涉及输入监控与受保护运行时数据提取）；**Claude 会话返回 `API Error: 400 invalid request body`**，未产出审计报告。  
> **合规划界**：本文全部审计结论与下一代采集方案**100% 严格限定于 macOS 公开系统观测接口与授权只读本地遥测/元数据**——**不修改或注入任何客户端二进制，不解密 TLS/SRTP/SQLite 密文载荷，不绕过 macOS TCC/SIP 权限机制，不记录用户键盘输入明文字符**。

---

## 执行摘要（Executive Summary）

### 1. `origin/main` 已落地的核心升级

近期主干已完成多媒体录制底座的代际重构，解决了早期录屏体积膨胀与音画漂移两大顽疾：

- **PR #1 (`d08aa44`) — 硬件 HEVC 压缩与磁盘治理**：`bin/skydive-auto-record` 接入硬件加速 HEVC (`hvc1`) 录制、幂等存量压缩命令 `skydive-auto-record compact`（`ffprobe` 校验后原子替换），以及每输出目录 `3.0 GB` 滚动磁盘上限。
- **PR #4 (`12d0f4b`) — 路线 B 单进程原生零漂移录制器 (`macos/skydive-capture/`)**：新增 macOS 15+ 原生 Swift 录制器（`Recorder.swift`、`Microphone.swift`、`Movie.swift`、`AudioTimeline.swift`），单进程整合 ScreenCaptureKit 屏幕/系统声与 AVFoundation 麦克风，通过 `CMClockGetHostTimeClock()` 统一 host-clock 时间基准实现 48 kHz 单声道 AAC 混音与分片 MOV 写入，并支持 CoreAudio 默认输入热切换与编码卡顿恢复。

> **验收边界提示**：桌面现存 106 份历史 `.mov` 均产出于 PR #4 合入之前（缺少 `recorder_backend`、`mic_packets`、`system_packets` 等新字段，且 82 份标注 `with_mic=true` 的旧归档中有 **15 份实际缺失音轨**），因此**不能把历史归档等同于 PR #4 全量验收**，仍需补充录制后健康校验（`capture-health.json`）与跨进程时间锚导出。

### 2. 观测与追踪层仍存在的 5 项高危实测缺陷

尽管录屏底座已升级，外围观测链路（`skydive-observe/`、`skydive-trace/` 与 Copilot 遥测对齐层）仍存在严重的**失效采集、数据丢弃、重复空转与错误归因**：

1. **网络抓包在 IPv6/VPN 下产生 24B 空壳 `media.pcap`，且现有有效包未被利用**
   - `skydive-observe/sd.sh:69-72,107-111` 通过 `ipconfig getifaddr en0` 仅取 IPv4 地址并硬编码 `-i en0`，在 IPv6（实测 `auto-s58` 走 `2404:f801:...`）或 `utun*` VPN 路径下直接录出 **24B 空壳（0 包）** `media.pcap`。
   - `skydive-observe/sd_analyze.py:478,488-496` 一方面声明“抓包文件（先保存，暂不解析）”，另一方面在端口零匹配时**硬编码把责任归因给 `Microsoft Global Secure Access`**。
   - `skydive-observe/pcap_explain.py:145-146` 已经解包出 RFC 3550 明文 RTP Timestamp (`ts`)，却在 `return` 时直接丢弃，丧失帧间隔与变帧率分析能力。
   - **高价值反转发现**：重新核验 38 份历史 `media.pcap`，实际已有 **10 份匹配 Skydive 活跃 UDP 端点（28,916 包）**、**9 份含 RTP 形态媒体流**；在 `auto-s43` 与 `auto-s53` 上，独立 RTP Timestamp 帧率与 VideoToolbox `VCPRateControlSession` `tx_fps` 交叉验证误差仅 **0.8%–1.6%**（`28.09 vs 27.86 fps`、`49.19 vs 48.41 fps`）。
2. **浮窗采集 `sdoverlay.swift` 过滤过严导致 0B 盲区且 fork 开销极高**
   - `skydive-trace/probe/sdoverlay.swift:38` 硬编码 `name.isEmpty && r.width >= 600 && r.height >= 400 && layer < 106`，实测 `auto-s58`、`auto-s50` 的 `overlay.jsonl` 均为 **0 字节**；38 份历史归档中仅 11 份获得过非空 OCR 文本，完全漏掉 Blossom、Narration、小尺寸浮层（实测高频几何 `397×166`、`509×116`、`28×40`）、带标题 Canvas 及 `layer >= 106` 浮窗。
   - `skydive-trace/probe/sdoverlay.swift:41-49` 每次轮询均外部 `fork /usr/sbin/screencapture` 写 PNG 落盘再读回，周期 0.7–1.0s，必然漏掉 67–150ms 瞬态动效。
3. **SQLite 漏读 5+ 张表、高频全库复制空转，且 Command→Result/Task 配对串台**
   - `skydive-observe/sd_db.py:63-67,85,101` 仅读 `tasks` 与 `history_items` 2 张表（漏掉 `primary.sqlite3` 中其余 5+ 张本地元数据表：`files` 及其引用表 `file_task_refs`/`file_item_refs`、`pending`、`history_blobs`、`history_session`、`rtc_reservation`、`state`），且每 0.5s 全量 `shutil.copyfile` 复制整库 + `-wal` + `-shm`；`skydive-trace/skydive_trace.py:150-210`（0.4s 全库复制）与 `bin/skydive-auto-record:289-366`（`mode=ro`）并存形成三套重复轮询。
   - `skydive-observe/sd_analyze.py:290-313` 仅按相邻时间窗口配对 Command→Result，复算 40 份报告显示 208 条有结果命令中出现 **6 条负延迟**，412 对双方均有 `task_ids` 的配对中有 **13 对完全不相交**；`skydive-trace/web/app.js:178-194` 取任务创建后 30s 内全局首条命令算 TTFC，50 个任务中有 **14 个任务首命令 `task_ids` 错配**。
4. **输入探针 `sdprobe.swift` 降采样、无滚轮、无法区分人工与合成事件**
   - `skydive-trace/probe/sdprobe.swift:105-145` 虽然使用 120Hz Timer 轮询，但 L112 限频 50ms（理论上限 20Hz，历史 2,682 对连续移动实测中位间隔 **58.33ms ≈ 17Hz**），抹平速度/加减速曲线；L145 注释明写 `// scroll wheel cannot be polled` 导致滚轮事件彻底缺失。
   - 轮询模式无法读取 `CGEvent` 的 `.eventSourceUnixProcessID` / `.eventSourceStateID`，无法原生分离物理人工操作与 Skydive 合成注入动作，漏抓 `<8.3ms` 短点击、25ms 极速连按、Unicode 文本注入以及 `SkydiveHelper` / `CopilotSkydive` 窗口。
5. **跨源时钟断层、日志字段丢弃与 Copilot `events.jsonl` 精度退化**
   - `skydive-observe/sd_log.py:15,36,56-62` 在 35 份 `media-*.raw.log`（含 **2,107 条**完整 VCP 统计、695 条活跃样本）中丢弃 `tx_fps`/`idr_fps`/`refresh_fps`，且在 CFNetwork 协议缺失时硬编码填 `"h2"`；`skydive-trace/skydive_trace.py:471-527` 导入时寻找旧文件名 `nettop_process.csv`，无法导入 `sd.sh all` 的 `net.raw.csv`。
   - Copilot 新版 `copilot-auto-*`（49 目录、7,983 条事件）丢失了旧版 `session-*` 曾具备的 `t_ms`（0 vs 2,582）、小数秒 `ts`（0 vs 2,579）、`call_id`、`item_id` 与 `clock_video_offsets`，导致 **85.0%（6,741 / 7,934 对）相邻事件共享同一秒级时间戳**，且 `tool.call` 100% 重复存储 `raw_line` 与 `args.rawLine`（2,902 / 2,902）。

---

## Part A — 逐模块完备度审计（Module-by-Module Completeness Audit）

### A.1 全模块完备度体检总表

| 模块 / 代码路径 | 已抓到的有效信息（Captured） | 漏抓 / 盲区（Missing） | 抓重 / 冗余（Duplicated） | 失效 / 过时点（Broken / Outdated） | 优先级裁决 |
|---|---|---|---|---|---|
| **网络抓包与协议解析**<br>`skydive-observe/sd.sh:67-121`<br>`skydive-observe/pcap_explain.py:72-265`<br>`skydive-observe/sd_analyze.py:478-498`<br>`wireshark-profile/dfilter_buttons:1-7` | • `nettop` 进程级 & 单连接 1Hz 上/下行字节<br>• `lsof -iUDP` 3s 端口快照<br>• STUN/DTLS/RTP/RTCP 粗粒度分类与 TLS SNI<br>• 历史 38 份 `media.pcap` 中实际已有 10 份匹配 Skydive 活跃 UDP 端点（28,916 包，9 份含 RTP 流） | • **QUIC / HTTP3 (`udp/443`) 未抓**<br>• `pcap_explain.py:145-146` 丢弃 RTP `ts`（Timestamp）、Sequence 丢包、帧间隔、多包分帧与 Opus DTX 节奏<br>• `pcap_explain.py:72-99` 未支持 macOS `DLT_PKTAP` (258) 链路头<br>• `sd_analyze.py:478` 不自动解析 `media.pcap` | • `sd.sh:117-120` 在 `all` 内同时拉起**两个独立 `nettop`**（进程级 + 单连接），可单进程聚合<br>• `skydive_trace.py:278-303` 与 `sd.sh` 各自维护一套 `nettop` 采集与解析逻辑 | • **🚨 严重失效 (`sd.sh:69,107-111`)**：`ipconfig getifaddr en0` 仅取 IPv4 且写死 `-i en0`，IPv6（`auto-s58`）与 `utun*` VPN 路径下录出 **24B 空壳 `media.pcap`**<br>• **🚨 误归因 (`sd_analyze.py:488-496`)**：0 匹配即硬编码归咎于 `Microsoft Global Secure Access`<br>• `tls.pcap` 抓全机 443 ClientHello 未绑定进程；`wireshark-profile/dfilter_buttons:3-5` 写死 `PT 111`=Opus、`ct=23`=DataChannel（忽略动态 PT 如实测出现的 PT 99、RTX/RED） | **P0** |
| **本地 SQLite 与 `os_log` 系统日志**<br>`skydive-observe/sd_db.py:29-101`<br>`skydive-observe/sd_log.py:15-62`<br>`bin/skydive-auto-record:197-366,1878-2056`<br>`skydive-trace/skydive_trace.py:36-39,147-276` | • `primary.sqlite3` 的 `tasks`（明文摘要/状态）与 `history_items`（密文时间/序号/字节数）<br>• `CFNetwork` 384 条 HTTP transaction summary<br>• 35 份 `media-*.raw.log` 含 **2,107 条** VCP 编码器样本（695 条活跃）与 3,642 条截图日志 | • **`primary.sqlite3` 漏读其余 5+ 张表**（仅读 7+ 张核心表中的 2 张）：`files`（已有 36 行 VFS 记忆/草稿）、`file_task_refs`/`file_item_refs`、`pending`、`history_blobs`、`history_session`（`sd_db.py` 漏）、`rtc_reservation`、`state`<br>• 未采集 `defaults read com.openai.sky.dive` 配置与 Statsig Feature Gates 快照<br>• 漏掉 `SkydiveHelper` (`com.openai.sky.dive.agent`) 与 `com.openai.*` / `ScreenCaptureKit` / `CoreAudio` / `VideoToolbox` / `TCC` 的 `os_log` 日志<br>• `sd_log.py:15,56-62` 丢弃 `tx_fps`/`idr_fps`/`refresh_fps`；`sd_analyze.py:69-78` 丢弃 CFNetwork 建连/上传/等待/下载分阶段耗时 | • **三条并行 DB 轮询**：`sd_db.py`（0.5s 全库复制）、`skydive_trace.py`（0.4s 全库复制）、`bin/skydive-auto-record`（`mode=ro`）重复采集（实测 33 份归档 131 条 Command ID 100% 重叠）<br>• `bin/skydive-auto-record:1906,2020,2037` 同时存在守护进程触发器、`sd.sh media`、`sd.sh all` 三路独立 `log stream` | • **🚨 磁盘空转 (`sd_db.py:63-67,85`)**：每 0.5s 全量 `shutil.copyfile` 复制整库 + `-wal` + `-shm` 并以固定 `since - 3` 重查（含 12,402 行历史表）<br>• **🚨 协议造假 (`sd_log.py:36`)**：缺失 `protocol` 字段时默认填 `"h2"`，将未知伪装成实测<br>• **🚨 配对串台 (`sd_analyze.py:290-313`, `web/app.js:178-194`)**：忽略 `task_ids` 致 6 条负延迟、13/412 跨任务配对、14/50 首命令错配<br>• **🚨 导入断裂 (`skydive_trace.py:471-527`)**：找 `nettop_process.csv` 致无法导入 `sd.sh all` 的 `net.raw.csv` | **P0** |
| **UI 行为探针与多媒体录制**<br>`skydive-trace/probe/sdprobe.swift:76-171`<br>`skydive-trace/probe/sdoverlay.swift:30-128`<br>`macos/skydive-capture/{Recorder,Microphone,Movie,AudioTimeline}.swift` | • **PR #4 `skydive-capture`**：单进程 macOS 15+ 原生 HEVC + 48 kHz 混音零漂移录制，CoreAudio 热切换与卡顿恢复<br>• `sdprobe`：3,194 条鼠标移动、224 次点击（216 次获 AX 元素）、70 次切屏、211 次焦点、180 次窗口出现、275 次窗口几何变化 | • **滚轮完全盲区**（`sdprobe.swift:145`）<br>• 无法区分**人工物理输入 vs 合成 `CGEvent`**（无 `.eventSourceUnixProcessID`）<br>• 漏抓 25ms 极速连按、短点击、Unicode 注入、`SkydiveHelper` 与 `CopilotSkydive` 窗口<br>• `skydive-capture` 缺跨进程 `clock-map.json` 导出、独立音轨诊断、多屏光标跟随与 60fps Benchmark 模式 | • `sdprobe.swift:150` 与 `sdoverlay.swift:31` 重复轮询 `CGWindowListCopyWindowInfo`<br>• `skydive_trace.py:322-403` `FrameSource` 与 `skydive-auto-record` 录屏功能重叠 | • **🚨 严重失效 (`sdoverlay.swift:38,41-49`)**：`name.isEmpty && w>=600 && h>=400 && layer<106` 导致 `auto-s58`/`auto-s50` 为 **0B**，历史 38 份仅 11 份有非空文字，漏掉所有小面板（`397×166`/`509×116`/`28×40`）及高 `layer` 浮窗；且外部 `fork /usr/sbin/screencapture` 写盘再读盘必漏 67–150ms 瞬态动效<br>• **降采样 (`sdprobe.swift:112`)**：50ms 限频使实际轨迹中位间隔 58.33ms（≈17Hz），远低于 120Hz 轮询表象<br>• 历史 82 份标称 `with_mic=true` 归档有 15 份无音轨，缺自动健康验收 | **P0–P1** |
| **Copilot Skydive 遥测与双端对齐**<br>`bin/skydive-auto-record:206-237,438-525`<br>`~/Desktop/copilot-skydive-logs/` | • `events.jsonl` 记录模型、工具调用、`smart_turn.probe`、`speculative.outcome`、`terra.usage`、`turn.end`<br>• 435 个被事件引用的截图文件 100% 存在 | • **物理执行闭环缺失**：Copilot 侧未挂 `sdprobe` 与进程 CPU/内存采样，缺真实点击落点、轨迹曲线与 0-FPS 功耗曲线<br>• 2,902 条 `tool.call` 仅 216 条含 `screen_changed`<br>• `summary.meta.json` 缺自动化对标聚合指标（P50/P95 TTFT、总 TPM、Prompt Cache 命中率、429 次数、投机命中率） | • `tool.call` 中 `raw_line` 与 `args.rawLine` **100% 重复（2,902/2,902）**<br>• 相邻 `turn.start` / `user.input` 正文一致 217/218 对；`assistant.raw_wire` / `assistant.reply` 一致 300/390 对<br>• 638 张自动截图中 203 张未被事件引用、36 张同归档逐字节重复 | • **🚨 严重可观测性退化**：新版 `copilot-auto-*`（49 目录、7,983 事件）丢失旧版 `session-*` 的 `t_ms`（0 vs 2,582）、小数秒 `ts`（0 vs 2,579）、`call_id`、`item_id`、`clock_video_offsets` 与 `generation`，**85.0%（6,741/7,934）相邻事件共享同一秒级时间戳**<br>• 双端目录结构与时间轴 Schema 不统一，无法一键横向对标 | **P0** |

---

### A.2 关键实测证据汇总（Empirical Findings）

#### 1. 历史 WebRTC 抓包与 VideoToolbox 双源交叉验证（黄金样本）

在 `media.pcap` 存在 53,405 个受 200B snaplen 截断的 UDP 包（因此流量必须按 PCAP `origlen` 统计而非 `incllen`）的前提下，通过匹配当场 `nettop` 活跃本地端口，验证到两份极具价值的黄金样本：

| 实测指标 | `auto-s43-20261221-204856` | `auto-s53-20261223-165810` | 说明与证据等级 |
|---|---:|---:|---|
| 候选视频 RTP PT / 匹配包数 | PT 98 / 1,862 包 | PT 98 / 2,767 包 | **Observed** |
| 观测跨度 / 唯一 RTP `ts` / Marker 数 | 53.2s / 1,494 / 1,494 | 30.0s / 1,474 / 1,474 | 推定媒体时钟 `90,006Hz` / `89,825Hz` |
| **RTP Timestamp 推算帧率** | **28.09 fps** | **49.19 fps** | 按完整秒分布：S43 P25/50/75 = `8 / 18 / 52.25 fps`；S53 = `46.5 / 50.0 / 53.5 fps` |
| **同窗 VCP `tx_fps` 均值** | **27.86 fps** | **48.41 fps** | 两独立观测源吻合误差仅 **0.8% / 1.6%**（**Corroborated**） |
| 编码画面分辨率 | `1056×532` | `1056×532` | 全量 695 条活跃 VCP 样本中 `1056×532` 占 485 条、`1024×660` 占 208 条，活跃 `enc_fps` 中位数 **43.91 fps**、`tx_fps` **43.86 fps** |

此外，`auto-s43` 同步存在一条稳定的上行音频候选流：`PT=111`，53.5s 内 2,674 包（≈ `50.02 pkt/s`，推定媒体时钟 ≈ `47,999 Hz`，与 48kHz / 20ms 实时音频分包高度一致）。但应严格保持认知边界：**不能仅凭 PT 号断定编解码器，不能把编码器 `tx_fps` 等同于远端模型实际消费帧率，也不能把 1,412 条 `enc_fps=0` 日志直接等同于 App UI 0-FPS 休眠**。

#### 2. CFNetwork、SQLite 与配对可靠性量化审计

- **CFNetwork 未挖掘字段**：40 份报告共 384 条 transaction summary，其中 302 条 `reused=1`、82 条含建连与协议字段，全部 384 条均含 `request_start_ms`、`request_duration_ms`、`response_start_ms`、`response_duration_ms`——当前 `sd_analyze.py:69-78` 仅用了总耗时与字节数，且 `sd_log.py:36` 对缺失协议硬编码 `"h2"`。
- **SQLite 关联误差**：40 份 `db.jsonl` 共含 1,834 条 `reasoning` 元数据、222 条 `command`、495 条 `command_result`、133 条 `task`、5 条 `user_text`。复算现行启发式窗口算法：
  - `sd_analyze.py:290-313`：208 条有结果命令中 **6 条首结果延迟为负**；412 对双方均带 `task_ids` 的配对中 **13 对 `task_ids` 完全不相交**。
  - `skydive-trace/web/app.js:178-194`：50 个按归档区分的任务中，49 个在 30s 窗口内命中命令，但仅 19 个匹配该任务 ID、16 个无 ID、**14 个明确属于其他任务**，导致 Viewer 的 TTFC/P50 存在系统性失真。

#### 3. 历史录屏健康度与 Copilot 两代事件格式对比

- **106 份历史 `.mov` 体检**：106/106 视频可读（97 HEVC / 9 H.264），72 份有 AAC 音轨（71 份 RMS > −50 dBFS 持续 ≥300ms 非静音），4/72 音视频时长差 >100ms；**82 份标注 `with_mic=true` 且 `screencapture_rc=0` 的自动归档中，有 15 份实际无音轨**。
- **Copilot `events.jsonl` 两代退化**：

| 指标 | 旧版 `session-*`（26 目录） | 新版 `copilot-auto-*`（49 目录） | 影响 |
|---|---:|---:|---|
| 事件总数 | 2,582 | 7,983 | — |
| 含 `t_ms` 事件数 | 2,582 | **0** | 无法精确测量 SSE delta → 首点击、抢话截断延迟 |
| 含小数秒 `ts` 事件数 | 2,579 | **0** | **6,741 / 7,934（85.0%）相邻事件共享同一秒级时间戳** |
| 含 `call_id` / `item_id` | 484 / 111 | **0 / 0** | 同秒并发工具与回复缺乏严格因果链 |
| 含 `clock_video_offsets` | 22 目录 | **0 目录** | 遥测事件与 `recording.mov` 帧级对齐断裂 |

---

## Part B — 高价值合法、非侵入下一代信号排行榜（Ranked by ROI & Feasibility）

### 合规划界与证据分级准则

- **严格合规红线**：全部信号均基于 macOS 公开系统框架（`pktap` BPF、CoreGraphics `.listenOnly` 事件监听、`AXObserver`、ScreenCaptureKit、`kqueue`、SQLite `mode=ro`、Unified Logging、`libproc`）与用户本机授权的公开配置/遥测文件。**严禁**：二进制修改/Hook 注入、TLS/SRTP/SQLite 密文解密、绕过 TCC/SIP、采集用户键盘输入字符内容。
- **四级证据标尺**（后续报告与 Viewer 强制标注，杜绝把推断当实测）：
  - **`A · Observed`**：直接观测到的原始事实（MOV PTS、窗口几何、`VCPRateControlSession` 字段、`CGEvent` 坐标与源 PID）。
  - **`B · Corroborated`**：两套独立观测源交叉印证（如 RTP Timestamp 帧率与 VCP `tx_fps` 在 <2% 误差内吻合）。
  - **`C · Inferred`**：有依据的启发式归因（如窗口几何变化与命令时间关联、鼠标轨迹贝塞尔拟合度）。
  - **`Unknown`**：黑盒不可可靠观测项（如原版远端 LLM 内部 Token/Prompt Cache、未解密载荷语义、缺失协议字段）。

### B.1 下一代信号 ROI × 可行性总榜

| 排名 | 新信号金矿 | ROI | 可行性 | macOS 公开底层机制与采集方法 | 核心工程与竞品情报价值 |
|---|---|---:|---:|---|---|
| **#1** | **macOS `pktap` 按进程抓包 + 无解密 RFC 3550 RTP/RTCP/DTLS 逐帧画像** | **极高 (10/10)** | **高 (10/10)** | 以 `tcpdump -i pktap,any -k -Q proc=Skydive` 取代 `-i en0` IPv4 过滤（天然跨 IPv4/IPv6/`en0`/`utun*` VPN，内核级按进程过滤，并覆盖 `udp port 443` QUIC）；在 `pcap_explain.py` 支持 `DLT_PKTAP` (258) 并保留明文 RTP `ts`/`seq`/`marker`/`SSRC` 与 DTLS `ct=23` 包序，结合 `VCPRateControlSession` `tx_fps`/`idr_fps` 双源交叉验证。 | 彻底终结 24B 空壳抓包；无解密定量还原动态屏幕发送帧率（8–53 fps 升降档条件）、音频 20ms/48kHz 包节律与 DTX 静音→发声跳变、DataChannel 下行包突发节奏、RTCP PLI/FIR 反馈频率；输出显式抓包状态枚举（`MEDIA_CONFIRMED` / `MEDIA_CANDIDATE` / `SOCKET_ONLY` / `CAPTURE_EMPTY` / `ATTRIBUTION_UNKNOWN`），消除错误归因。 |
| **#2** | **统一 `CMClockGetHostTimeClock` 毫秒时间轴 + `.listenOnly` `CGEventTap` + `AXObserver` + 合成源 PID 归因** | **极高 (10/10)** | **高 (9/10)** | 重构 `sdprobe.swift`：以 `CGEvent.tapCreate(..., options: .listenOnly)` 取代 120Hz/50ms 轮询（仅采集指针坐标、按键/滚轮时间戳与物理状态，不记录字符内容），读取 `.eventSourceUnixProcessID` / `.eventSourceStateID`；用 `AXObserver` 推送监听 `kAXFocusedUIElementChanged` / `kAXValueChanged` / `kAXWindowCreated` / `kAXMoved`；与 `skydive-capture` 共享 `CMClockGetHostTimeClock()` 纳秒时间锚。 | 完整捕获 `scrollWheel`（像素/行/惯性）、60–240Hz 原始光标速度/曲率轨迹、25ms 极速连按；**精准分离物理人类干预 vs Skydive/Copilot 合成 `CGEvent`**，区分 **System Cursor vs Agent Cursor**；并用 `AXObserver` + 画面首帧变化闭环验证“每一次点击是否真正有效”。 |
| **#3** | **`primary.sqlite3` 全表 `kqueue` WAL 增量监听 + 可靠关联** | **高 (9/10)** | **高 (9/10)** | 用 `kqueue` (`EVFILT_VNODE`) 监听 `primary.sqlite3-wal` 写入事件唤醒短时 `sqlite3` `mode=ro` 事务，配合 `PRAGMA data_version` 与 ID/时间游标增量读取全部表：**`tasks`、`history_items`、`files`、`file_task_refs`、`file_item_refs`、`pending`、`history_blobs`、`history_session`、`rtc_reservation`、`state`**（仅统计密文公开元数据，不解密）。 | 消除每 0.4s/0.5s 全库拷贝空转；实时看清 VFS 记忆/草稿文件创建与改写节奏、`pending` 确认队列驻留时长、`rtc_reservation` 复用周期与附件落库策略；以 `task_ids` / `session` / `window` / `item` 优先关联修复 Command→Result 与 Task TTFC 串台。 |
| **#4** | **ScreenCaptureKit 内存直采全浮窗（重构 `sdoverlay.swift`）** | **高 (9/10)** | **高 (8/10)** | 移除 `Process("/usr/sbin/screencapture")` 外部 fork 与临时 PNG 磁盘读写，改用 `SCContentFilter(desktopIndependentWindow:)` 以 5–10Hz 在内存抓取目标进程**全部可见浮窗**（放宽 `width`/`height`/`name`/`layer` 限制，覆盖 Blossom、Narration、Ink、Canvas 与小尺寸面板），仅在像素指纹变化时异步触发 Vision OCR。 | 终结 `overlay.jsonl` 0B 盲区；以极低开销还原 Blossom 形态切换、Narration 停留/擦除时长、Ink 文本流式展开与小面板几何演化，同时区分窗口整体位移与内部 Shader 形变。 |
| **#5** | **`com.openai.sky.dive` `UserDefaults` & Statsig 特性门控版本差分** | **高 (8/10)** | **高 (10/10)** | 每次采集启停只读抓取 `defaults read com.openai.sky.dive`（已核实包含明文 `skydive.startupModels`、`skydive.launcherInput`、`skydive.nativeMic`、`SkydiveCommitSHA` 及 `com.Statsig.InternalStore.localStorageKeyV2`），仅落盘结构化字段与跨版本 diff（`defaults_snapshot.json`）。 | 零侵入、近零成本追踪原版每次自动更新后的默认模型变更、实验特性门控（Feature Gates）放量、输入模式与原生麦克风策略演进。 |
| **#6** | **双进程全子系统 Unified Logging (`os_log`: `Skydive` + `SkydiveHelper`) 与 CFNetwork 阶段耗时** | **中-高 (8/10)** | **高 (9/10)** | 扩展 `log stream` 谓词至 `process IN {"Skydive", "SkydiveHelper"}`，按子系统订阅 `com.openai.*`、`com.apple.screencapturekit`、`com.apple.coreaudio`/`AVFAudio`、`com.apple.VideoToolbox`、`com.apple.TCC`；统一保留 VCP 全部字段（`input_fps`/`enc_fps`/`tx_fps`/`idr_fps`/`refresh_fps`/`baselayer_fraction`）与 CFNetwork 全部阶段耗时（DNS/TCP/TLS/request/response/`reused`），缺失协议标记 `unknown`。 | 抓全 SCStream 动态分辨率/帧率重配、蓝牙音频路由切换、AudioUnit 启停、`SkydiveHelper` 后台权限/唤醒协作、VideoToolbox 关键帧（`idr_fps`）触发规律与 HTTP 连接复用质量（明确标注 HTTP 耗时不等同于 LLM TTFT）。 |
| **#7** | **`proc_pidinfo` 2Hz 进程 CPU / 内存 / 唤醒与 0-FPS 休眠曲线** | **中-高 (9/10)** | **中-高 (8/10)** | 在 `sdprobe` 集成 `libproc` (`proc_pidinfo` `PROC_PIDTASKINFO`) 2Hz 零权限采集 `Skydive`、`SkydiveHelper` 与 `CopilotSkydive` 的 CPU%、`phys_footprint`、线程与唤醒指标输出 `perf.jsonl`；受控实验室短测可选叠加 `powermetrics --samplers gpu_power,tasks` 或 Instruments Metal System Trace。 | 定量对比双方在 **Idle Capsule / Composing / Listening（静音 vs 有声）/ Working / Muted-Dormant / Hidden** 六态下的真实 CPU/内存/GPU 成本，严格区分“零编码 FPS / 零画面变化 / 零 DisplayLink / 零 GPU 提交”，为 Copilot 0-FPS 休眠提供硬红线。 |
| **#8** | **同 Audio Fixture 原版 vs Copilot 黄金毫秒对标基准** | **极高 (10/10)** | **高 (9/10)** | 以标准化 24kHz WAV Audio Fixture 的有效语音终点作为共同 `T=0` 锚点，在同一初始桌面状态**交替运行**原版 Skydive 与 Copilot Skydive（避免同屏争抢焦点），复用 `skydive-capture`（Archive 12fps / Benchmark 60fps 双模式）+ 新版 `sdprobe`，输出中立 `timeline.jsonl` 与 `skydive-compare` 并排评分卡。 | 建立公平、可复现的端到端外部体验基线：**语音停止→首次 HUD 反馈、语音停止→首个正确动作、动作→首个有效页面变化、页面稳定→下一动作、抢话停止→旧动作中止、有效动作/分钟、功耗与光标平滑度**；Copilot 侧补充内部指标（ASR Commit、模型 TTFT、Prompt Cache、TPM、429、投机命中率）。 |

### B.2 关键技术设计约束与防误判要点

1. **网络元数据的认知边界**：STUN 主要反映 ICE 打洞与保活，UDP/QUIC 包体积突发不能直接等同于视频 I-Frame（最可靠的关键帧证据是已有的 VCP `idr_fps`），也不能将 QUIC/DTLS 包间隔直接等同于远端模型推理 TTFT。
2. **双光标与轨迹拟合边界**：系统鼠标事件（`CGEventTap`）与原版自绘 Agent Cursor（`CGWindowList` 几何 + 局部画面追踪）需分轨记录，以比较抵达时差与点击光圈偏移；即便轨迹高度拟合贝塞尔曲线，也仅记为 `C · Inferred` 行为拟合，不宣称内部实现代码。
3. **SQLite WAL 语义边界**：`primary.sqlite3-wal` 的 `mtime` 是本地落盘/事务提交时间，不能直接当作服务端命令生成时间；仍需以记录内 `created` 字段结合统一 host-clock 对齐。
4. **双录制档位（Archive vs Benchmark）**：PR #4 默认 12fps（单帧 `83.3ms`）适合长期留档与大规模 QA，但无法分辨 `67ms` 级微动效；受控短会话基准测试需支持 `--fps 60`（单帧 `16.7ms`）Benchmark 档位。

---

## Part C — 分阶段改造路线图（Phase 1 / Phase 2 / Phase 3）

### 统一时钟与事件汇聚目标架构

```mermaid
flowchart TD
    A[skydive-capture 视频/音频 PTS] --> T[统一 CMClockGetHostTimeClock 基准]
    B[sdprobe: CGEventTap .listenOnly + AXObserver + proc_pidinfo] --> T
    C[sdoverlay: ScreenCaptureKit 内存直采 + 增量 OCR] --> T
    D[pktap 按进程抓包 + RTP/DTLS 元数据] --> T
    E[Unified Log: Skydive + SkydiveHelper + CFNetwork + VCP] --> T
    F[SQLite kqueue WAL 增量监听 全表 + UserDefaults diff] --> T
    G[Copilot 原生 events.jsonl 恢复毫秒/单调时钟] --> T

    T --> J[中立 Schema v2: timeline.jsonl + clock-map.json]
    J --> K[因果关联 + 四级证据标注 A/B/C/Unknown]
    K --> L[skydive-trace Viewer 回放]
    K --> M[capture-health.json 完整性验收]
    K --> N[skydive-compare 黄金对标 & autonomous-qa-loop]
```

### Phase 1（P0 · 止血修死与既有数据可信化｜预计 2–3 个工程日）

目标：**先修掉 0B/24B 失效点、消除错误归因与磁盘空转，让已有采集资产 100% 可信、可复算**。

| 编号 | 改造模块 / 文件 | 具体交付物与验收标准 |
|---|---|---|
| **1.1** | `skydive-observe/sd.sh`<br>`skydive-observe/pcap_explain.py`<br>`wireshark-profile/dfilter_buttons` | • `sd.sh` 的 `capture`/`all` 改用 macOS `tcpdump -i pktap,any -k -Q proc=Skydive`（跨 IPv4/IPv6/`en0`/`utun*`，含 `udp port 443` QUIC），单进程 `nettop` 合并 `net` 与 `flows`。<br>• `pcap_explain.py` 支持 `DLT_PKTAP` (258)，保留 RTP `ts`/`seq`/`marker`/`SSRC`，按 `(out, ssrc, pt)` 分组输出动态 FPS 曲线，统计流量严格用 `origlen`。<br>• `wireshark-profile/dfilter_buttons` 将动态 PT / DataChannel 按钮改为候选语义标注；新增单测覆盖合成 `pktap` + RTP timestamp 帧率计算。 |
| **1.2** | `skydive-observe/sd_log.py`<br>`skydive-observe/sd_analyze.py`<br>`skydive-trace/web/app.js`<br>`skydive-trace/skydive_trace.py` | • 统一 `sd_log.py` 与 `skydive_trace.py` 的 VCP 正则与 CFNetwork 解析，保留 `tx_fps`/`idr_fps`/`refresh_fps` 与 DNS/TCP/TLS/请求/响应分阶段耗时；`sd_log.py:36` 缺失协议改为 `"unknown"`。<br>• `sd_analyze.py` 自动调用 `pcap_explain.py` 解析 `media.pcap`，删除 `Microsoft Global Secure Access` 硬编码归因，输出 5 态抓包状态枚举。<br>• 修复 `sd_analyze.py:290-313` 与 `web/app.js:178-194` 的 Command→Result 与 Task TTFC 配对：优先 `task_ids` / `session` / `item` 关联，显式报告未匹配与负延迟样本。<br>• 升级 `skydive_trace.py:471-527` 支持直接导入 `sd.sh all` 目录（读取 `net.raw.csv`/`flows.raw.csv`/`db.jsonl`/`http.raw.log`/`overlay.jsonl`），不再回查已漂移的实时库；消除 `bin/skydive-auto-record` 与 `sd.sh` 重复启动 `log stream`。 |
| **1.3** | `skydive-observe/sd_db.py` | • 以 `kqueue` (`EVFILT_VNODE`) 监听 `primary.sqlite3-wal` + 短时 `mode=ro` 事务 + `PRAGMA data_version` 取代 0.5s 全库复制；覆盖全表（`tasks`、`history_items`、`files`、`file_task_refs`/`file_item_refs`、`pending`、`history_blobs`、`history_session`、`rtc_reservation`、`state`）。<br>• 采集启停只读写入 `defaults_snapshot.json`（含 `SkydiveCommitSHA`、`skydive.startupModels`、Statsig gate 摘要与 diff）。 |
| **1.4** | `skydive-trace/probe/sdoverlay.swift` | • 移除 `/usr/sbin/screencapture` 外部 fork，改为 `SCContentFilter(desktopIndependentWindow:)` 5–10Hz 内存抓帧 + 像素指纹变化触发异步 Vision OCR；放宽窗口宽高、命名与 `layer` 过滤，覆盖 Blossom/Narration/Ink/小面板，验证 `overlay.jsonl` 非空产出。 |
| **1.5** | `bin/skydive-auto-record`（+ Copilot 端遥测契约） | • 新增归档后自动健康检查落盘 `capture-health.json`（校验视频编码/时长、AAC 音轨存在与非静音 RMS、音画时长差、事件完整性、截图引用覆盖率）。<br>• 协同 Copilot Skydive 端在 `events.jsonl` 恢复 `t_ms`、单调 `host_time_ns`、`event_id`、`seq`、`turn_id`、`call_id`、`response_generation` 并去重 `tool.call` 的 `raw_line`/`args.rawLine`；在 `summary.meta.json` 补齐 P50/P95 TTFT、总 TPM、Prompt Cache 命中率、429 计数与投机命中率。 |

### Phase 2（P1 · 统一 Host Clock、推送式探针与功耗/双进程画像｜预计 4–5 个工程日）

目标：**打通音视频 PTS 与多源事件的毫秒级共同时间基准，补齐动作有效性因果链与功耗基线**。

| 编号 | 改造模块 / 文件 | 具体交付物与验收标准 |
|---|---|---|
| **2.1** | `macos/skydive-capture/{Recorder,Movie,Microphone}.swift`<br>`bin/skydive-auto-record` | • 录制结束同步导出 `clock-map.json`（记录首帧 `epoch` 的 `CMClockGetHostTimeClock()` 纳秒值、墙钟对应关系与帧率映射），打通 `recording.mov` 与全链路事件帧级对齐。<br>• 新增 `--preset benchmark`（60fps、16.7ms/帧）与可选独立音源诊断开关（保留 system/mic 干声排查回声与抢话）。 |
| **2.2** | `skydive-trace/probe/sdprobe.swift` | • 升级为真 `CGEventTap (.listenOnly)` + `AXObserver` 推送式探针：完整捕获 `scrollWheel`、60–240Hz 指针几何（不记录输入字符）、`.eventSourceUnixProcessID`/`.eventSourceStateID` 合成归因，并支持 `--target-processes Skydive,SkydiveHelper,CopilotSkydive` 同时观测两端。<br>• 集成 `libproc` (`proc_pidinfo` `PROC_PIDTASKINFO`) 2Hz 输出 `perf.jsonl`（CPU%、`phys_footprint`、线程数与唤醒），输出 `action-effects.jsonl`（点击→AX 变化→窗口首帧变化）。 |
| **2.3** | `skydive-observe/sd.sh`<br>`skydive-observe/sd_log.py` | • 扩展 Unified Logging 至双进程（`Skydive` + `SkydiveHelper`）及 `com.openai.*`、`com.apple.screencapturekit`、`com.apple.coreaudio`/`AVFAudio`、`com.apple.VideoToolbox`、`com.apple.TCC` 子系统。<br>• 落地统一 **Event Journal Schema v2**（强制分离 `host_time_ns`、`observed_host_time_ns`、`video_pts_ms`、`confidence`、`timing_uncertainty_ms`）： |

```json
{
  "schema_version": 2,
  "run_id": "run-42",
  "source": "window",
  "event": "panel.geometry_changed",
  "seq": 184,
  "host_time_ns": 839181231000,
  "observed_host_time_ns": 839181245000,
  "video_pts_ms": 1234.5,
  "display_id": 1,
  "confidence": "observed",
  "timing_uncertainty_ms": 16.7
}
```

### Phase 3（P2 · 双端黄金对标平台与自动化 QA 闭环融合｜预计 1 周）

目标：**将黑盒观测与白盒遥测收敛为统一标准包，直接驱动 `skydive-autonomous-qa-loop` 与产品迭代验收**。

1. **标准化双端归档目录布局**：原版与 Copilot 统一收敛为同构输出目录：
   ```text
   run/
   ├── manifest.json          # 运行环境、App 版本、defaults_snapshot、录制档位 (archive/benchmark)
   ├── recording.mov          # PR #4 原生 HEVC + 48kHz AAC
   ├── clock-map.json         # CMClockGetHostTimeClock ↔ MOV PTS 精确映射
   ├── timeline.jsonl         # 中立 Schema v2 合并时间线（含 A/B/C/Unknown 证据等级）
   ├── capture-health.json    # 自动音视频与遥测完整性验收结果
   ├── network-summary.json   # pktap 抓包状态 + RTP 动态 FPS / DataChannel / CFNetwork 汇总
   ├── encoder-stats.jsonl    # VCP 全字段逐条统计（含 tx_fps / idr_fps）
   ├── action-effects.jsonl   # CGEventTap + AXObserver 动作因果验证链
   ├── perf.jsonl             # 2Hz CPU / 内存 / 0-FPS 休眠画像
   ├── metrics.json           # 标准化外部体验指标（+ Copilot 内部指标）
   └── report.html            # 交互式时间线与证据分级报告
   ```
2. **上线 `skydive-compare <orig_dir> <copilot_dir>` 一键黄金对标工具**：以标准化 24kHz WAV Audio Fixture 的语音结束时刻 `T=0` 对齐双端时间轴，输出并排量化评分卡（语音止→HUD 反馈、语音止→首有效动作、单步间隔、有效动作/分钟、抢话截断延迟、动态视频帧率与带宽、光标平滑度、Idle/Active 功耗），并接入 `skydive-autonomous-qa-loop` 的本地基准场景实现每次版本发布的自动回归门禁。

---

## 附录：已核验仓库文件路径索引（`origin/main@12d0f4b`）

| 仓库相对路径 | 本文引用位置与审计角色 |
|---|---|
| `bin/skydive-auto-record` | 守护进程触发器、`mode=ro` DB 监听、双拉 `sd.sh media`/`all`、HEVC `compact` 与 `summary.meta.json` |
| `macos/skydive-capture/Recorder.swift` | PR #4 原生 ScreenCaptureKit + AVFoundation 单进程录制入口 |
| `macos/skydive-capture/Microphone.swift` | CoreAudio 默认输入热切换与 `CMSyncConvertTime` host-clock 转换 |
| `macos/skydive-capture/Movie.swift` | 视频首帧 `epoch`、48kHz 混音放置、卡顿处理与包/峰值统计 |
| `macos/skydive-capture/AudioTimeline.swift` | 48kHz 单声道零漂移混音时间线 |
| `skydive-observe/sd.sh` | `capture`/`tls`/`all` 抓包（IPv4/`en0` 失效点）、双 `nettop`、探针与日志调度 |
| `skydive-observe/pcap_explain.py` | RFC 7983/3550 包头解析（L145-146 丢弃 RTP `ts`、缺 `DLT_PKTAP`） |
| `skydive-observe/sd_db.py` | `primary.sqlite3` 0.5s 全库复制轮询（仅读 2 表、漏 5+ 表） |
| `skydive-observe/sd_log.py` | `CFNetwork`（L36 硬编码 `"h2"`）与 `VCPRateControlSession`（L15 丢弃 `tx_fps`/`idr_fps`）解析 |
| `skydive-observe/sd_analyze.py` | 报告生成（L290-313 时间窗误配对、L478 不解析 `media.pcap`、L488-496 硬编码 GSA 归因） |
| `skydive-trace/probe/sdprobe.swift` | 120Hz 轮询探针（L112 50ms 降采样、L145 无滚轮、无合成源 PID） |
| `skydive-trace/probe/sdoverlay.swift` | 浮窗 OCR 探针（L38 严格过滤致 0B、L41-49 外部 fork `screencapture`） |
| `skydive-trace/skydive_trace.py` | Web Trace 服务端（L147-216 0.4s 全库复制、L471-527 导入不兼容 `sd.sh all`） |
| `skydive-trace/web/app.js` | 前端指标推导（L178-194 任务首命令 30s 全局匹配错配） |
| `wireshark-profile/dfilter_buttons` | Wireshark 快捷过滤按钮（L3-5 写死动态 RTP PT 与 DataChannel） |
