> 🌐 Language: [English](./skydive-trace-explorer-design.en.md) | [简体中文](./skydive-trace-explorer-design.md)

# Skydive Trace Explorer 可视化诊断平台设计与 Copilot 遥测深度体检

> **核验基线**：`ZhaoChaoqun/skydive-observe-helper` @ `origin/main` (`24db85d`)  
> **实证样本（Golden Fixture #1）**：`~/Desktop/copilot-skydive-logs/copilot-auto-5f1ef3af-20261224-214343/`（`events.jsonl` 1,254 行 / 29 种事件、`recording.mov` 600,351,724 B、`frames/` 46 张、`summary.meta.json`、`summary.md`）  
> **圆桌共识来源**：**Copilot + Claude + Codex + Grok** 四方联合实证审计与架构设计，所有 `skydive-observe-helper` 路径与行号均已在 `origin/main` (`24db85d`) 上交叉复核；上游 `Copilot-Skydive` Swift 路径与行号引自圆桌同日只读源码审计记录。  
> **参与声明**：本轮多方圆桌中，**Gemini 会话被循环保护中断（`[The previous response was interrupted before it completed.]`）**，未产出有效设计稿，本文内容不包含任何对 Gemini 观点的揣测。  
> **关联文档**：本设计为 [`docs/observe-helper-audit-and-nextgen-signals.md`](./observe-helper-audit-and-nextgen-signals.md)（采集底座与信号完备度审计）的下游姊妹篇，聚焦**离线归档遥测体检、最小无破坏埋点补丁与人类可读的多视图可视化诊断平台**。

---

## 执行摘要（Executive Summary）

`skydive-observe-helper` 在主干已完成硬件 HEVC 压缩（`d08aa44`）与 macOS 15+ 单进程零漂移录制器 `macos/skydive-capture/`（`12d0f4b`），但日常排查 Copilot Skydive 体验退化时，开发者仍被迫在几百 MB 的 `.mov`、1,200+ 行 JSONL 和几十张孤立 JPG 之间肉眼对齐。

通过对真实归档 `copilot-auto-5f1ef3af-20261224-214343` 的逐行实证审计，我们发现四个决定性的根因事实：

1. **时间戳严重整秒量化**：`events.jsonl` 中 **0 / 1,254 条**包含小数秒，全部挤在 133 个整秒桶内；**89.47%（1,121 / 1,253 对）**相邻事件同秒，单秒最高堆积 **38 条**（`13:45:15Z`），且与 `recording.mov` 缺失首帧时钟锚点（本地 naive `started_at` 与 UTC `Z` 日志相差 8 小时表示，时长偏差 **386 ms**）。
2. **坐标空间存在致命几何错配**：19 条 `ws.event(out, turn.input)` 全部声明 `picture_w=1056, picture_h=594`，但磁盘上 **21 / 46 张 JPG 实际像素为 `1056×714`**（底部被 `MultiDisplayComposition.swift:201` 拼入 `120px` 多屏缩略图条），而另 25 张续轮截图又变回 `1056×594`。若前端直接按图像总高度映射准星，**Y 轴将系统性偏移 ~20%（约 120px）**。
3. **高比例冗余与关键因果断裂并存**：`tool.call` 占 49.0% 行数（614 条，其中 `press` 506 条占 82.4%）和 59.9% 字节，`raw_line == args.rawLine` 与 `tool == args.kind` 100% 重复；`assistant.reply` 88.1%（37 / 42）在无散文时直接抄回整段 `raw_wire`；而另一方面，`tool.call.screenshot` 非空为 **0 / 614**，**27 / 46 张截帧成孤儿**，`AppState.phase` 为 **0 条**，14 次投机 Miss（87.5% Miss 率）无一记录 `partial` vs `final` 文本差异。
4. **现有静态回放无法承载百 MB 视频**：双击 `file://` 打开单页 HTML 无法可靠拖动 600 MB `.mov`（缺少 HTTP `Range` / `206 Partial Content`），而现有 `skydive-trace/skydive_trace.py:578-581` 用 `path.read_bytes()` 一次性读入整文件会直接打爆内存，且实时进程会侵入式拉起探针/数据库轮询。

为此，本文提出 **Skydive Trace Explorer**——一套**纯只读、零外部依赖（Python 标准库 + 原生 HTML/SVG/Canvas）、统一播放头 `t_ms` 驱动的五视图可视化诊断平台**，并给出最小非破坏性 `TelemetryLogger.swift` 补丁方案与 **3 文件 2 天可交付 MVP**（`explore/build_index.py`、`explore/serve.py`、`explore/index.html`）。

---

## Part 1 — `5f1ef3af` 实证遥测体检（Empirical Telemetry Audit）

### 1.1 实证样本基线：`copilot-auto-5f1ef3af-20261224-214343`

| 维度 | 实测数值 | 关键事实与排障意义 |
| --- | --- | --- |
| `recording.mov` | `600,351,724 B`（`572.54 MiB`） | `4096×2304` H.264 Main L6.0 VFR（10,315 帧、`avg=50.85 fps`、175 个关键帧、IDR 间距 `1.00s–2.00s`）+ AAC LC 48kHz Stereo，时长 **`202.833–202.834s`**；`moov` 位于文件头（offset `20 B` / `258 KB`，已具备 `+faststart`），原生支持 HTTP Range 拖动 |
| `summary.meta.json` | `duration_sec = 203.22` | `started_at = 2026-12-24T21:43:43.889682` → `ended_at = 2026-12-24T21:47:07.110585`（本地无时区 naive ISO）；`prompts` 记录 **20 条**（实际仅 19 Turn，见 D1） |
| `events.jsonl` | `325,406 B`，**`1,254` 行 / `29` 种事件** | UTC 整秒时间 `13:43:43Z` → `13:47:04Z`（跨度 201s），**`0 / 1,254` 条含小数秒**，仅 `133` 个独立秒时间戳，**`89.47%`（1,121 / 1,253）**相邻事件同秒，单秒峰值 **`38` 条**（`13:45:15Z`） |
| `frames/` | **`46` 张 JPG**（`44` 张内容唯一） | 仅 **`19` 张**被 `events.jsonl` 引用，**`27` 张为孤儿截帧**；像素尺寸分裂为 `1056×594`（25 张）与 `1056×714`（21 张）；存在 2 组内容逐字节重复 |
| Turn 与 LLM 响应 | **`19` Turns**（12 `completed` / 7 `interrupted`） | `ws.event` 共 `105` 条：`44` `in/response.created`、`42` `in/response.done`（**T06、T08 存在 2 次未闭环孤儿响应**）、`19` `out/turn.input`（缺失 23+ 次续轮请求事件） |
| Token 与缓存负载 | **`42` 次 `terra.usage`** | 累计 `input = 786,210`、`cached = 709,229`（**`90.21%`**）、`uncached = 76,981`、`output = 2,891`、`reasoning = 0`；**观测 60s 滚动峰值**（`13:46:00Z–13:46:59Z`, `@+196s`, 13 calls）：`input 344,018 + output 1,614` = **`345,632` tokens/60s**（其中 `uncached+out = 35,912`） |
| Tool 执行账本 | **`614` 次 `tool.call`**（`ok=false`: 0） | 占全文件行数 **49.0%**、字节 **59.9%**（`194,426 B` 净内容 / `195,040 B` 含换行）；`press` 占 **`506` 条（82.4%）**，其余 `ink(49)`、`sleep(14)`、`stop(12)`、`move(9)`、`click(9)`、`text(5)`、`hotkey(3)`、`annotations.clear(3)`、`canvas(2)`、`circle(2)` |
| 投机执行（Speculation） | **`16` 次 `speculative.outcome`** | **`2` 次 Hit**（T10 `L660` `head_start_ms=1147.2`、T16 `L1158` `head_start_ms=346.8`，但 `buffered_chars=0`），**`14` 次失败（87.5% Miss）**：13 次 `text_mismatch` + 1 次 `cancelled` |

> **为什么 `5f1ef3af` 是极佳的 Golden Fixture #1**：单份 3.4 分钟录屏同时覆盖了正常多步执行（T01 Teams）、空画布提前收口（T02）、前台切换保护性中止（T05 `rapid_press_burst.aborted`）、2048 极速连按洪水（T05 204 次 / T13 276 次 `press`）、越界取消事件（T07）、未执行语音合并（T12→T13）、两次水位裁剪触发的 Prompt Cache 断崖（T06→T07、T16→T17）以及视觉误清除未恢复（T18）。

---

### 1.2 记重与高噪字段清单（Duplicated / Redundant Fields）

**核心原则**：原始事件保持不可变、不在未拆清语义前粗暴删字段；**先澄清语义边界，再在写入侧消除纯冗余、在索引/展示侧做折叠**。

| 编号 | 重复 / 噪音对 | `5f1ef3af` 实测数据 | 根因与语义辨析 | 整治策略 |
| --- | --- | --- | --- | --- |
| **D1** | `turn.start` vs `user.input` | **19 / 19** 对；**18 / 19** 正文完全一致；仅 T13 (`L729–L731`) 因 `voice.unacted_coalesced` 不同 | `DesktopSession.swift:1024-1025` 连续双写。T13 中 `turn.start.prompt` 是合并后的 `[Earlier unexecuted voice]... [Latest voice]: as soon as possible.`，而 `user.input.text` 仅是原始终稿 `as soon as possible.`。两者**语义不同**，但 `bin/skydive-auto-record:206-232` 的 `extract_deduplicated_prompts()` 用 `(sid, turn, text)` 去重，反而把 T13 拆成两条导致 19 轮变 20 条 `prompts` | 显式拆分字段语义：`user.input` 存 `utterance_final_text`，`turn.start` 存 `effective_prompt` + `coalesced_utterance_ids`（无合并时可省略正文或仅引用）；修复 `bin/skydive-auto-record:206` 按 `(sid, turn)` 优先取 `turn.start` 归并 |
| **D2** | `assistant.raw_wire` vs `assistant.reply` | **42 / 42** 对；**37 / 42（88.1%）** 逐字节完全相等 | `DesktopSession.swift:1948-1955` 在 `proseReply` 为空时直接把整段 `rawOutput` 回退写入 `assistant.reply`（例如 T01 的 `ink text1 …\nstop` 双写两次）。仅 5 条存在独立旁白（如 T02 `L130` vs `L131` `"给你画一朵花。"`）。这会误导诊断器把命令行当成用户旁白 | **无散文时禁止把 `raw_wire` 回退写入 `assistant.reply`**（留空或不发，或在 `assistant.raw_wire` 上增设可选 `prose_text` 字段合二为一） |
| **D3** | `assistant.first_token` vs `protocol.ab_timing(stage="first_token")` | **44 / 44** 严格相邻双发（含在 88 条 `protocol.ab_timing` 内） | `DesktopSession.swift:1328-1331` 在同一回调处连写两行：前者只有 120 字 `preview`，后者携带 `first_token_ms`、常量 `schema_prompt_chars=8723` 及过期 `command_protocol="skydive_31"`。另需注意：`protocol.ab_timing(first_command_dispatch)`（44 条）与 `turn.ttf_action`（12 条）**并非重复**——前者是协议层派发钟，后者是 OS 动作落地钟，只是命名缺乏区分度 | 合并前两者为单条 `llm.first_token`（含 `call_id`、`ttft_ms`、`preview`）；展示层对 `first_command_dispatch` 与 `turn.ttf_action` 显式区分「派发 vs 落地」 |
| **D4** | `speculative.outcome` 连续重复 Miss 行 | 共 **16** 条；`L117` & `L119`（T1 `13:44:14Z`）、`L679` & `L681`（T10 `13:45:43Z`）同秒连写两行同 `reason="text_mismatch"` | 夹在 `voice.partial_shadow_eval`（`L118` / `L680`）两侧重复记账，且缺失 `speculation_id`，无法分辨是同一候选写了两遍还是多个 partial 修订分别作废 | 为每笔投机生成单调 `speculation_id` 与 `candidate_revision`，仅在候选终态写一次 `speculative.outcome` |
| **D5** | `smart_turn.probe` 刷屏 + 同行字段自重复 | 共 **64** 条：`43` `hold`、`19` `commit`、`2` `max_silence_commit`；**62 / 64** 条内 `prob == smart_turn_prob` | `hold` 探针约每 150ms 写一行，且保留了历史重命名兼容字段 `smart_turn_prob` | 写入侧废弃 `smart_turn_prob` 仅留 `prob`；Explorer 默认主轨仅渲染 `commit` / `max_silence_commit` 与末次 `hold`，展开时可看完整探针序列 |
| **D6** | `tool.call` 洪水与内层 JSON 冗余 | **614** 条（506 `press` 占 82.4%，T05=204、T13=276）；**614 / 614** 重复 `raw_line == args.rawLine` 与 `tool == args.kind` | `args` 是二次序列化的 JSON 字符串，重复内嵌顶层字段；开放循环连按逐条写盘使 `tool.call` 吞掉近 60% 日志体积 | 去除 `args` 内重复 `rawLine`/`kind` 并改存结构化对象；增加 `burst_id`，Explorer 默认将连按折叠成 `press ×40` 胶囊，点击再展开原子明细 |
| **D7** | 次级双写与零值噪音 | `sleep.executed`(15) vs `tool.call(sleep)`(14)；`terra.kv_warmup_done`(22/22 `status_code=0`)；`wire.parse_error` + `command_parse_error`（源码 `DesktopSession.swift:1387-1388`，本包 0 错未触发） | `sleep` 内外双写且被取消时外层跳出（导致 `L588` 越界幽灵行）；warmup 跳过每次写满零值 token；解析失败在异常时必双写 | `sleep` 元数据并入 `tool.call`（取消亦记 `ok: false, cancelled: true`）；`kv_warmup` 跳过改为计数器或折叠展示；删除旧 `command_parse_error` |

---

### 1.3 漏记的关键诊断信号与致命错配（Missing Critical Signals & Mismatches）

| 优先级 | 编号 | 缺失 / 错配项 | `5f1ef3af` 实证铁证 | 造成的排障盲区 |
| --- | --- | --- | --- | --- |
| **P0** | **M1** | **缺亚秒时间精度、`mono_ns` 与单调 `seq`** | `TelemetryLogger.swift:267-273` 每次调用新建默认 `ISO8601DateFormatter()`（无 `.withFractionalSeconds`）。**0 / 1,254** 条有毫秒；**89.47%** 相邻同秒；`13:45:15Z` 单秒挤入 **38 条事件** | 墙钟无法排序，文件行序成为唯一次序；无法真实绘制毫秒瀑布图；多线程异步写盘存在乱序风险 |
| **P0** | **M2** | **缺视频第 0 帧 ↔ 事件时钟锚点** | `summary.meta.json` `started_at` 为本地无时区微秒（`21:43:43.889682`），`events.jsonl` 为 UTC 整秒（`13:43:43Z`）；`recording.mov` 时长 `202.834s` vs `duration_sec = 203.22s`（差 **386 ms**），末条日志更早 3s | 无字段记录「视频 PTS = 0 对应哪个 `mono_ns` / 哪一行事件」，拖动进度条时视频与时间轴存在 0.4–3s 漂移，且跨时区极易错位 8 小时 |
| **P0** | **M3** | **图像几何声明与真实像素错配（最隐蔽坑）** | 全部 19 条 `ws.event(out, turn.input)` 声明 `picture_w=1056, picture_h=594`，但磁盘上全部 19 张 `tNNN-s000-input.jpg` + `t001-s015-click.jpg` + `t013-s240-press.jpg` 共 **21 张实际为 `1056×714`**（底部 `120px` = `8px gap + 112px` 多屏缩略图条，`MultiDisplayComposition.swift:201`），另 25 张续轮图又为 `1056×594` | 遥测只记主操作区未记完整图像布局。若前端直接按 `714` 高度映射模型坐标，**所有 `1056×714` 图的点击准星 Y 坐标都会下偏 ~20%（压缩主屏 16.8%）** |
| **P0** | **M4** | **缺 `tool.call` ↔ 截帧绑定与全量双坐标** | 614 次 `tool.call` 中 **`screenshot` 非空为 `0 / 614`**、`screen_changed` 为 **`0 / 614`**；仅 `move(9)+click(9)` 有 `screen_x/y`（`18 / 614`），`ink(49)/circle(2)/canvas(2)` 全部缺屏坐标；`DesktopSession.swift:2064` 直接 `_ = telemetry.saveScreenshot(...)` 丢弃文件名致 **27 / 46 张续轮帧成孤儿**，且缺失 `continuation.input` 事件 | 无法把 `click`（`raw_line` 仅 `"click"`）或 `ink/circle` 严格绑定到「模型决策时看到的图」与「执行后的结果图」，无法自动判定无效点击（no-op） |
| **P0** | **M5** | **缺 `AppState.phase` / `BlossomStatusPill` 状态迁移** | `DesktopSession.swift` 有 18 处 `state.phase = ...`（`.idle/.listening/.muted/.thinking/.responding/.working`），`events.jsonl` 中为 **0 条** | 录屏里花瓣/胶囊何时切入 Listening/Thinking/Working、卡在 Thinking 多久，时间轴上完全空白，只能启发式推断 |
| **P0** | **M6** | **缺投机 Miss 原文 Diff 与成本账** | 16 次 `speculative.outcome` 有 14 次 Miss（87.5%），19 条 `voice.partial_shadow_eval` 仅记 `exact_match`/`prefix_match`/`speculative_lead_ms`，**0 条记录 `speculative_text` vs `final_text` 或编辑距离** | 87.5% 投机失效却看不出差在标点、语气词还是中英混排，也无法量化取消请求浪费的延迟与 token |
| **P1** | **M7** | **缺单步图片增删清单、`call_id` 血缘与异步归属** | `terra.usage` 有 `active_image_count` 但不知本步新增/裁剪了哪张图（`terra.image_watermark_pruned` 仅出现 2 次：`L534`、`L1182`）；`response.created(44) ≠ response.done(42)` 无 `call_id` 配对；`TelemetryLogger` 读取动态 `currentTurn` 导致 T07 `turn.end`(`L587`) 后冒出 `sleep.executed`(`L588`) | 无法画出精准的「每张图进出上下文刀口」；T06/T08 孤儿响应与跨 Turn 异步取消事件在按 `turn` 硬切时丢失或产生负时长 |
| **P1** | **M8** | **缺 429 `Retry-After` / 恢复时刻与会话头部上下文** | 本包未发生 429（无 `terra.rate_limited`），但现有 schema 缺乏 `http_status`、`retry_after_ms`、`x-ratelimit-remaining-tokens` 及恢复时间戳；另因切片起点在 `voice_session_started`，`session.start` / `ws.connected` / `build_sha` / `screen_bounds_pt` 均为 **0 条** | 一旦触发 429 链式重试或回滚，无法核对退避等待是否符合服务端 `Retry-After`；旧录屏与新规则易因缺 `build_sha`/`schema_version` 产生版本误判 |

---

### 1.4 最小非破坏性遥测 Schema 补丁（Minimal Non-Breaking Patch）

设计目标：**不动现有字段名与解析兼容性**，在 `TelemetryLogger.swift` 与 `DesktopSession.swift` 做 **6 处外科手术式增量补丁**（并在 `skydive-observe-helper` 侧补 1 个录制器时钟锚点），即可让 Trace Explorer 从「启发式猜测」一步升级为「毫秒级零歧义」。

#### 1) `TelemetryLogger.swift`（核心 4 项通用字段注入）
- **静态复用高精度时间格式器 + 单调钟 + 递增序号**：在 `TelemetryLogger` 上预创建 `ISO8601DateFormatter`（含 `.withInternetDateTime, .withFractionalSeconds`），每条事件统一附加：
  - `ts`: `"2026-12-24T13:43:57.142Z"`（向后兼容 ISO8601，补齐毫秒）
  - `ts_ms`: `Int64`（UTC epoch ms）
  - `mono_ns`: `String`（`String(DispatchTime.now().uptimeNanoseconds)`，**用十进制字符串避免 JS `Number` 53 位精度丢失**）
  - `seq`: `Int`（会话内严格单调递增，彻底消除并发写盘乱序）
- **不可变 `TraceContext` 透传**：允许 `logEvent` 接收显式 `turn` / `call_id` / `speculation_id` 覆盖当前可变 `currentTurn`，根治异步取消事件（如 T07 `L588`）串归到错误 Turn。

#### 2) `DesktopSession.swift`（5 处精准补齐）
1. **消除 `assistant.reply` 回退双写**：`proseReply` 为空时不写入（或写 `reply_kind: "none"` 且省略 `text`），绝不再抄录整段 `raw_wire`；同时停发旧 `command_parse_error`、废弃 `smart_turn_prob` 冗余键。
2. **帧几何与动作双向绑定**：
   - `saveScreenshot(...)` 返回并写入 `frame.captured`（`frame_id`, `file`, `encoded_px: [w, h]`, `main_view_px: [0, 0, picture_w, picture_h]`, `filmstrip_h`, `screen_bounds_pt`, `backing_scale`, `pointer_annotation`）；
   - `sendContinuationTurn` 补发 `ws.event(direction: "out", event_type: "continuation.input")`，绑定 `call_id`、`screenshot`、`images_added`、`images_pruned`；
   - `tool.call` 补写 `call_id`、`decision_frame`（输入图文件名）、`result_frame`（动作后截图，如有）、`screen_changed` 及 `ink`/`circle`/`canvas` 的 `screen_point`。
3. **`AppState.phase` / `BlossomStatusPill` 迁移事件**：在状态机统一 setter 打 `ui.phase_changed`（`from`, `to`, `pill_mode`, `reason`），仅在变更时发一条，零帧率开销。
4. **投机 Miss 可解释性**：`speculative.outcome` 补写 `speculation_id`、`candidate_revision`、`norm_edit_dist`、`common_prefix_chars`、`wasted_ms`，本地诊断模式附带截断的 `speculative_text` 与 `final_text`（默认上限 160 字，支持脱敏开关）。
5. **限流与请求账本闭环**：为每次请求分配 `call_id`（`t001-c01`）贯穿 `turn.input`/`continuation.input` → `response.created` → `first_token` → `tool.call` → `terra.usage` → `response.done`；遇到 HTTP 429 时写 `terra.rate_limited`（`call_id`, `http_status: 429`, `retry_after_ms`, `x_ratelimit_remaining_tokens`, `recovered_mono_ns`）。

#### 3) `skydive-observe-helper` 录制器侧配套（PR #4 顺手补齐）
- `macos/skydive-capture/Recorder.swift` / `Movie.swift` 已经使用 `CMClockGetHostTimeClock()` 对齐音视频；在首帧写入时把 `video_epoch_host_ns`（首个有效视频帧 Host PTS 对应 `uptimeNanoseconds`）与 `first_audio_host_ns` 输出到 `summary.meta.json`（或旁路 `clock-map.json`），即可用单一公式实现跨进程毫秒级对齐：
  ```text
  t_video_ms = (event_mono_ns - video_epoch_host_ns) / 1_000_000
  ```
- `bin/skydive-auto-record`：在 `CopilotAutoSession.stop()`（`:1787-1865`）写盘时补充 `started_at_utc_ms`、`video_duration_sec`（`ffprobe` 校验）、前置注入最近一条 `session.start` 快照，并修复 `extract_deduplicated_prompts()`（`:206-232`）的 T13 合并重复问题。

---

## Part 2 — Human-Friendly 多视图可视化平台（Skydive Trace Explorer）

### 2.1 设计哲学、全局布局与证据置信度分级

**定位**：「**航空黑匣子 + Perfetto 多轨瀑布 + Chrome DevTools Wire X-Ray + 视频剪辑工作台**」。  
**核心原则**：
- **唯一状态真理：统一播放头 `t_ms`**——拖动视频进度条、点选时间线任意轨道、点选某步 DSL 指令或异常红标，全部写入同一个 `t_ms`，其余 4 个视图自动订阅并联动定位，三次点击内从用户体感问题直达原始证据行。
- **默认面向人，展开面向工程**：左侧按 19 个「人类任务故事卡（Story）」组织，默认将 506 次 `press` 折叠成 `press ×40` 胶囊，避免普通用户一打开就面对 614 行原始工具调用。
- **诚实呈现证据等级（绝不伪造精度）**：

| 证据等级 | 触发条件 | 前端视觉编码 |
| --- | --- | --- |
| `exact` | 具备 `mono_ns` + `video_epoch_host_ns` 锚点 | 实线边界、精确毫秒坐标 |
| `measured` | 虽缺 `mono_ns`，但同口径实测相对耗时（如 `first_token_ms`、`first_command_dispatch_ms`、`duration_ms`） | 实心条块，标注局部相对跨度 |
| `estimated` | 旧日志整秒量化（`has_subsecond_ts=false`），按文件序 + `duration_ms` 保序微展开 | 虚线边界 + `≈est` / `order-only` 角标 |
| `inferred / N/A` | 缺失字段（如旧日志 `AppState.phase`、启发式文件名回绑截图、原版密文内部 TTFT） | 斜纹/虚线标注 `inferred` 或明确显示 `N/A`，绝不脑补 |

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ ◉ Skydive Trace Explorer   5f1ef3af ▾   [A 瀑布] [B X-Ray] [C TPM] [D 赛马] [E 诊断] │
│ KPI: 19 Turns · 614 Actions · 90.21% Cache · Peak 345.6K/60s · 87.5% SpecMiss · ⚑ 8 │
├──────────────────┬──────────────────────────────────────┬────────────────────┤
│ STORY 导航树      │ 中央主舞台（随顶部 A–E 视图切换）      │ 上下文检视抽屉      │
│ 01 打开 Teams     │ • View A/B: 4K 录屏 / 模型输入帧      │ T18 · Step 02      │
│ 02 画一朵花    🔴 │   + 坐标准星 / y=594 多屏隔离线       │ circle 350,330,115 │
│ 05 2048 连玩   🟠 │   + Before/After 卷帘 Diff           │ ✓ 6.3ms · Chrome   │
│ 13 合并+276键  🔵 │ • View C: TPM & Cache 悬崖曲线        │ ─────────────────  │
│ 17 缓存悬崖    🔴 │ • View D: 原版 vs Copilot 双屏赛马    │ [Wire DSL] [Diff]  │
│ 18 清空未恢复  🔴 │   ◀◀  ▶  03:08.700 / 03:22.833  Δt 0ms│ [Raw JSONL L1208]  │
├──────────────────┴──────────────────────────────────────┴────────────────────┤
│ 底部全局 Perfetto 多轨同步瀑布（滚轮缩放 0.5s–300s · 统一 Playhead t_ms）      │
│ AUDIO    ▁▂▄▆█▆▅▁▁▁▂▃▄█▇▂▁                                                  │
│ VAD/ST         ▰▰▰▰▰ ◆ commit                                               │
│ ASR/SPEC         [final] ╳ miss (-544ms)                                    │
│ LLM SSE           ░░░░░TTFT░░░░███████gen███████                            │
│ TOOLS                          ▪move ▪click [press ×40 (1.32s)]             │
│ PHASE/UI ──listening──┤──thinking──┤──working (inferred)──┤──idle──         │
│ CACHE/⚑  ▇▇▇▇▇▇▇▇▇▇▇▇▇┃prune 24→8┃▂▂▃▄▅▇▇                  ▲红标            │
└──────────────────────────────────────────────────────────────────────────────┘
```

---

### 2.2 View A · 音视频同步 Scrubber + Perfetto 风格多轨瀑布

- **双向视频锁定**：播放时以 `<video>.currentTime` 为唯一主时钟（`requestVideoFrameCallback` 驱动叠加层，不支持时回退至 `requestAnimationFrame`）；拖动时间线实时 seek `<video>`（拖动中先切 `frames/` 或雪碧图预览，松手后精确 seek `.mov` 避免卡顿）。
- **时钟偏置微调轮（`Δt` ±2000 ms）**：历史归档缺 `video_epoch_host_ns` 时，第 1 轨绘制离线抽取的 20–100 Hz 声波包络，开发者对照语音尾音与 `vad.utterance_metrics` 块肉眼微调 `Δt`，一键持久化到 `trace_index.json`（不改原始 `events.jsonl`）。
- **同秒拥挤保序微展开**：针对 `5f1ef3af` 单秒 38 条事件，Phase 1 默认按文件序 `t_ord` 排布并明确标注「`order-only`（非真实毫秒）」；具备 `duration_ms`/`first_token_ms` 时仅在同一秒桶内做因果微展开并标 `≈est`，一旦日志出现 `mono_ns` 自动切为真实毫秒坐标。
- **核心泳道设计（从上到下）**：

| 轨道 | 数据源 | 可视化编码与交互 |
| --- | --- | --- |
| **1. Audio Waveform** | `recording.mov` 离线抽取 20–100 Hz RMS/Peak 包络（`audio_peaks.json`） | 青绿色包络波形，80/110/150ms 提示音呈窄尖峰，便于肉眼核对音画同步 |
| **2. VAD & Smart-Turn** | `vad.utterance_metrics` + `smart_turn.probe` | 语音区间块 + `commit`/`max_silence_commit` 菱形（默认折叠 150ms `hold` 刷屏，放大可展开） |
| **3. ASR** | `user.input` + `voice.unacted_coalesced` | 说话结束到终稿的短条；存在合并时标蓝徽章展示合并来源 |
| **4. Speculative Lane** | `voice.partial_shadow_eval` + `speculative.outcome` | Hit 翡翠绿（标 `head_start_ms`）、Miss 灰色/红叉（标 `reason` 与 `speculative_lead_ms`），点击弹出原文/编辑距离 Diff |
| **5. LLM SSE Spans** | `ws.event(turn.input/response.created/done)` + `assistant.first_token` + `protocol.ab_timing` | 三段式甘特条 `[等待 TTFT | 流式生成 | 续轮间隔]`；无 `response.done` 的孤儿请求（T06、T08）画虚线断尾警示 |
| **6. Tool Execution** | `tool.call` + `rapid_press_burst.aborted` | 连续同类按键自动折叠成 **`press ×40 (1.32s)`** 胶囊（点击原地展开原子步）；`move/click/ink/circle/canvas/hotkey/sleep` 分色块；高亮保护性中止点 |
| **7. HUD Phase Ribbon** | `ui.phase_changed`（新）或 `turn.start..turn.end`（旧） | `.listening`(青) → `.thinking`(紫) → `.responding`(蓝) → `.working`(琥珀) → `.idle`(灰)；旧日志强制打 **`inferred`** 标签 |
| **8. Frames & Focus** | `frames/*.jpg` + `frontmost_app` + `capture.motion_stabilized_settle` | 胶片刻度（区分 `1056×594` 与 `1056×714`），悬停秒弹缩略图；下方附前台应用焦点色带 |
| **9. Cache & Findings** | `terra.usage` + `terra.image_watermark_pruned` + 诊断规则 | 迷你命中率柱 + 水位裁剪猩红竖线 + 置顶异常红旗（支持 `N`/`P` 快捷键巡检跳转） |

---

### 2.3 View B · LLM Wire X-Ray（模型视野 × 坐标准星 × DSL 透视）

一步一张聚焦卡片，直接回答「**模型当时看到了什么、输出了什么、客户端实际点在了哪里**」：

- **左侧：多视角视觉画布 + 防漂移准星叠加层**
  - **三视角切换**：`[Model View]`（发给模型的输入 JPEG）、`[Human View]`（同一 `t_ms` 的 4K 录屏帧，含 Blossom/Overlay）、`[Before/After Wipe Diff]`（拖动卷帘对比本轮输入图与下张续轮图，高亮像素变化区；若缺动作后截图则明确标注「动作后画面未存」）。
  - **`1056×714` 多屏缩略图防错位硬保护**：自动读取 JPEG 头宽高；检测到 `height > picture_h`（如 `1056×714` vs `594`）时，在 **`y = 594`** 处画出虚线隔离带 **`▼ Multi-Display Thumbnail Strip (120px，非主屏坐标区)`**，所有模型 picture 坐标 `(x, y)` 严格投影在主屏有效区 `[0, 0, 1056, 594]`，彻底消除 20% 准星漂移。
  - **双坐标精准叠加与换算**：从 `tool.call.args` 解析 `move` / `click` / `ink` / `circle(cx,cy,r)` / `canvas(x1,y1,x2,y2)`，用**黄色十字**绘模型 picture 目标点、**蓝色十字**绘实际执行 `screen_x/y`（有值时）、虚线连接上一指针位置，并提供局部 4× 放大镜与实时坐标换算条（例如 T01 `L42–L43`：`Picture(1042, 28) ↔ Screen(2020.8, 54.3) ↔ 4K(4042, 109)`）。旧归档通过文件名启发式回绑的截帧，必须标注 `frame_bind_source: heuristic_step_filename`。
- **右侧：语法高亮 Raw DSL + 关键延迟胶囊**
  - 顶部固定 3 枚高密度指标胶囊：**`first_token_ms`** · **`first_command_dispatch_ms`** · **`output_tokens`**（如 Turn 2：`1860.5 ms` / `2377.8 ms` / `37 tok`），右侧附 `model` 与 `active_image_count`。
  - 直接消费 `assistant.raw_wire` 按协议行规则语法着色（不再重跑解析执行）：
    - **Command 动词行**（`move`/`click`/`press`/`hotkey`/`sleep`/`canvas`/`circle`/`stop` 等小写动词）：青色，坐标参数金色；
    - **Prose 旁白**（其余自然语言文本，与 `assistant.reply` 对照校验）：浅灰白；
    - **`ink text1` 冒号后答案体**：琥珀高亮标注答案内容；
    - **VFS Patch**（`*** Begin Patch` → `*** End Patch`）：红绿行级 Diff；
    - **Parse Error**（匹配 `wire.parse_error`）：猩红底纹 + 错误说明；
    - **Cancelled / Unexecuted**：灰色删除线。
  - **行级双向联动 & 生成/执行进度条**：点击任意 DSL 行 → 左侧准星闪烁并放大、底部时间线自动缩放到前后 2s；对流式批量派发（如 T13 首响应生成 40 条 `press`，其中 28 条在 `response.done` 前已执行、12 条在之后执行），展示「**模型生成 vs 响应内执行 vs 响应后执行/中止**」三段进度条。

---

### 2.4 View C · TPM & Prompt Cache X-Ray（成本与缓存悬崖透视）

- **X 轴与核心曲线**：以 `terra.usage` 的 **42 个实际 LLM 调用点**（而非 614 个工具动作）为离散横轴，也可切换至时间轴对齐视频。
  - **主图（双轴堆叠）**：左 Y 轴堆叠展示 `cached_tokens`（翡翠绿）+ `uncached_tokens`（炽橙）构成 `input_tokens`，叠加 `cache_hit_rate = cached / input` 折线；右 Y 轴绘制 **`active_image_count`** 阶梯线；底部副柱绘制 `output_tokens`（让 124–126 token 的 40 连按与 27 token 的 `ink` 一眼区分）。
  - **刀口竖线标注**：
    - `terra.image_watermark_pruned` 画猩红竖刀并悬停显示裁剪代价——在 `5f1ef3af` 中精准标出两次**缓存悬崖**：
      1. **T06 `L534`（`24→8` 剪 16 张）→ T07 `L568`**：命中率从 **`95.32%`（T05 `L494` `25,343/26,588`）骤降至 `15.49%`（`2,340/15,106`）**，一次性重算 **`12,766` uncached tokens**；
      2. **T17 `L1182`（`24→8` 剪 16 张）→ T17 `L1189`**：命中率从 **`95.80%`（T16 `L1172` `32,038/33,441`, `imgs=23`）骤降至 `10.87%`（`2,340/21,537`, `imgs=8`）**，总输入下降 35.6%，但单步 uncached 暴涨 **13.7 倍（`19,197` tokens）**。
    - 若日志存在 `compactAfterCompletedTurn` 或 `terra.aborted_turn_rollback`（本包 4 次），以紫色/琥珀虚竖线标出上下文截断/回滚点。
  - **60s 滚动观测用量曲线 & 429 红线策略**：
    - 绘制 **Observed 60s Rolling Token Usage** 曲线与参考警戒线（如 `333K`），在 `5f1ef3af` 的 `+196s`（`13:46:00Z–13:46:59Z`, 13 calls）标出峰值 **`345,632`（input `344,018` + output `1,614`；uncached+out `35,912`）**。界面**明确标注「观测完成口径，不等同于 Azure 服务端准入/预占 TPM 配额」**。
    - **仅当日志真实存在 `terra.rate_limited`（HTTP 429）时才绘制 429 红线与 `Retry-After` 冷却带**；`5f1ef3af` 未发生 429，不画假警报红线。
- **可选下钻（Phase 2）**：Turn / LLM Call 交互式火焰图，支持按 `Input Tokens` / `Uncached Tokens` / `Wall Duration` 一键切权重，快速定位预算黑洞 Turn（如 T05、T13）。

---

### 2.5 View D · 原版 ChatGPT Skydive vs Copilot Skydive 双屏并排赛马

- **双源加载**：左/右槽分别载入已落盘的 `copilot-auto-*` 与原版 `auto-s*`（`~/Desktop/skydive-logs/`）或 `skydive-trace/runs/*` 归档，共用同一套播放控制条驱动双路 `<video>` 原速同步播放（**禁止时间伸缩美化**）。
- **三种起跑线对齐模式**（偏移量 `align_ms` 持久化至 `trace_index.json`）：
  1. **Voice / Last Voiced Sample 对齐**：对齐双方用户说完最后一个字的声波尾沿（端到端公平对标）；
  2. **First Action (TTFA) 对齐**：对齐双方首个真实屏幕动作（纯执行循环对比）；
  3. **Manual Checkpoint 打点对齐**：由人手在两段视频上各点同一句开场白或同一业务节点，自动计算并保存 `align_ms`。
- **诚实的观测边界（绝不跨界伪造）**：
  - 正如 `skydive-trace/README.md` 明确记载，原版 ChatGPT Skydive 本地任务库中的**模型命令与推理正文均为密文**，且没有 `events.jsonl`。
  - 因此原版侧下轨**只挂其自身已落盘的合法观测轨**：`timeline.csv`（来自 `skydive-observe/sd_analyze.py`）、`sdprobe` 鼠标/点击/应用切换轨、`sdoverlay` 浮窗轨、VCP 编码 `fps` 与 `nettop` 上下行 `kbps`。
  - 赛马对比表只用双方都有独立观测证据的里程碑（First visual/audio feedback、First correct OS action、Verified task completion）；原版侧的 `TTFT` / `Prompt Cache` / `DSL Wire` 统一显式标注 **`N/A (encrypted black-box)`**，绝不从网络流量反猜虚构。

---

### 2.6 View E · 自动化诊断卡 & 一键 GitHub Issue 证据导出

内置确定性诊断规则引擎，严格区分四类徽章：**🔴 已确认体验缺陷** / **🟠 性能或遥测完整性异常** / **🔵 正常保护性行为或关键事件** / **⚪ 证据缺失**。

| 徽章 | 规则 ID | 触发条件 | 在 `5f1ef3af` 的实测命中 |
| --- | --- | --- | --- |
| 🟠 | `TS_QUANTIZED_1S` | 0% 小数秒或单秒事件数 `≥ 20` | **命中**：`0 / 1,254` 小数秒，`13:45:15Z` 单秒 **38 条**，89.47% 相邻同秒 |
| 🟠 | `REPLY_EQUALS_WIRE` | `assistant.reply.text == assistant.raw_wire.raw` | **命中**：**37 / 42（88.1%）**无散文时回退抄录 raw wire |
| 🔴 | `PREMATURE_CANVAS_DONE` | `canvas open` 后直接 `turn.end(completed)` 且无绘制/`stop` | **命中**：**Turn 2（`L129–L134`）**打开 `"一朵花"` 空画布后直接收口 |
| 🔴 | `CLEAR_WITHOUT_RESTORE` | `annotations.clear` 后未恢复被要求保留的先前图形 | **命中**：**Turn 18（`L1207–L1214`）**`clear` 后仅画蓝圈，花朵被清掉 |
| 🟠 | `TOOL_SCREENSHOT_UNBOUND` | `tool.call.screenshot` 为空且 `frames/` 存在孤儿截帧 | **命中**：`0 / 614` 绑定截图，**27 / 46** 孤儿截帧 |
| 🟠 | `GEOMETRY_MISMATCH` | JPG 实际宽高 ≠ `turn.input` 声明的 `picture_w/h` | **命中**：**21 / 46 张**为 `1056×714` vs 声明 `1056×594`（多屏底条） |
| 🟠 | `SPECULATIVE_MISS_DUP_OR_STORM` | 同秒连写同 `reason` Miss 或会话 Miss 率 `> 50%`（样本 ≥3） | **命中**：**14 / 16（87.5%）Miss**，含 `L117/L119`、`L679/L681` 连续重复 |
| 🔴 | `CACHE_CLIFF` | 单步缓存命中率骤降 `> 40pp` 且 `< 50%` | **命中 2 次**：T07（`95.32%→15.49%`）、T17（`95.80%→10.87%`） |
| 🟠 | `ROLLING_USAGE_HIGH` / `RATE_LIMITED_429` | 观测 60s 滚动用量 `> 300K`；或存在 `terra.rate_limited`（429 链重置） | 滚动峰值命中 **`345,632`**（@+196s）；**429 未命中**（不报假警） |
| 🟠 | `AV_DRIFT_OR_ORPHAN` | 视频与 `summary.meta.json` 时长差 `> 300ms`；或 `response.created` 缺 `done` / 越界幽灵事件 | **全部命中**：时长差 **`386 ms`**；2 次孤儿响应（T06、T08）；T07 `L588` 越界 `sleep.executed` |
| 🔵 | `BURST_ABORTED` / `VOICE_COALESCED` | `rapid_press_burst.aborted` 或 `voice.unacted_coalesced` | **书签记录**：T05 `L415` 切应用保护中止（4 步执行 / 11 步中止）；T12→T13 `L729` 合并成功 |

- **一键导出紧凑 GitHub Issue 证据包（`.zip`，< 2 MB，不含 600 MB 原始 `.mov`）**：
  ```text
  issue-5f1ef3af-t002.zip
  ├── issue.md                 # 可直接粘贴/提交的 Markdown（环境、KPI、±10s 精简事件表、DSL、视频时间码 00:30.1–00:33.1）
  ├── diagnostics.json         # 命中的诊断卡 JSON 与证据行号
  ├── events.slice.jsonl       # 脱敏后的前后窗口原始事件切片
  ├── frame-before.jpg         # 带坐标准星、y=594 标线与可选一键高斯隐私打码的输入帧
  └── frame-after.jpg          # 下一张对照帧（若存在）
  ```
  默认生成本地脱敏包与剪贴板 Markdown（提供一键复制 `gh issue create --title ... --body-file ...` 命令），原始录像分享与公开 Issue 发布严格隔离。

---

## Part 3 — 极简零框架架构与 `trace_index.json` Schema

### 3.1 为什么不能双击 `file://`，也不应耦合进实时 `skydive-trace`

1. **为什么 `file://report.html` 对 600 MB `.mov` 必然失败**：
   - 浏览器 `<video>` 拖动大体积本地视频依赖 **RFC 7233 `HTTP 206 Partial Content`（`Range: bytes=start-end`）** 按需跳读 `moov` 与目标 IDR 关键帧；`file://` 协议不提供可控 Range 分片与异步 `fetch("trace_index.json")`（受跨文件同源策略拦截），且无法按字节偏移懒加载大日志切片。
2. **为什么不能直接复用现有 `skydive-trace/skydive_trace.py` 的服务进程**：
   - `skydive-trace/skydive_trace.py` 是**面向原版 Skydive 的实时采集器**，启动后会读取正在运行的 Skydive 进程、轮询 SQLite 任务库、`log stream` 与 `nettop`；而 Trace Explorer 的设计边界是**严格只读、离线消费已落盘归档目录**，绝不启动新采集。
   - 现有 `skydive-trace/skydive_trace.py:578-581` 的 `Handler.file()` 直接调用 `self.send(200, path.read_bytes(), ...)`，对 600 MB `.mov` 会瞬间吞掉 >1.2 GB Python 内存并阻塞响应。
   - **正确复用姿势**：保留 `skydive-trace/web/app.js` 已验证的原生前端工程模式（HiDPI `fitCanvas` `:436-441`、Canvas 2D 多轨时间线 `:501-535`、二分查找定位），同时将 `app.js:749-770` 的 `RAF` 累加时间 + 每帧线性反查，升级为 **`<video>.currentTime` 主时钟 + 预排序二分查找**。

### 3.2 极简零依赖技术栈与数据流

- **零 npm / 零 pip / 零打包器**：纯 Python 3 标准库 + 单页 Vanilla HTML/SVG/Canvas（原生 ES Modules 或单文件内联），彻底规避公司网络包源与前端构建工具链负担。
- **入口命令与停录集成**：
  ```bash
  # 交互式打开任意已落盘归档目录（自动生成/复用 trace_index.json 并启动本地 Range 服务）
  skydive-explore ~/Desktop/copilot-skydive-logs/copilot-auto-5f1ef3af-20261224-214343
  # 或扫描整个归档根目录，提供下拉选择器与双屏赛马
  skydive-explore --root ~/Desktop/copilot-skydive-logs --orig-root ~/Desktop/skydive-logs --port 8766
  ```
  - `bin/skydive-auto-record` 在 `CopilotAutoSession.stop()`（`:1787-1865`）末尾**静默生成 `trace_index.json`**（纯 Python `< 80 ms`，不自动弹出浏览器）；开发者需要复盘时再执行 `skydive-explore` 秒开。
- **高性能本地媒体流服务（`ThreadingHTTPServer`）**：
  - 严格实现 `GET` / `HEAD`、`Accept-Ranges: bytes`、`206 Partial Content`（单段、开放尾段、尾部字节 Range）、非法区间返回 `416 Range Not Satisfiable`；
  - `seek()` + **1 MB 分块流式吐出**，服务端常驻内存 `< 40 MB`；
  - 因 `recording.mov` 已自带 `+faststart`（`moov` 258 KB 在文件头）且 IDR 间距 `1–2s`，浏览器拖动 `< 150 ms` 出帧，**无需转码**；对 H.264/HEVC QuickTime 容器提供 `video/mp4` MIME 兼容开关以规避部分 Chromium 版本拒播 `video/quicktime`。

```mermaid
flowchart LR
    subgraph Bundles[已落盘归档目录（只读）]
        C[Copilot: events.jsonl + frames/ + recording.mov + summary.meta.json]
        O[Original: timeline.csv + recording.mov + probe/overlay]
    end

    C --> B[explore/build_index.py<br/>Schema 归一化 · 几何探测 · 诊断规则]
    O --> B
    B --> IDX[trace_index.json<br/>file_order / mono_ns 双模 + 字节偏移索引]

    IDX --> S[explore/serve.py<br/>stdlib ThreadingHTTPServer + RFC 7233 206 Range]
    C -->|1MB Chunked Range| S
    O -->|1MB Chunked Range| S

    S --> UI[explore/index.html<br/>零框架单页 HTML/SVG/Canvas 工作台]
    UI --> VA[View A: 同步视频 + 瀑布]
    UI --> VB[View B: Wire X-Ray + 准星]
    UI --> VC[View C: TPM & Cache 悬崖]
    UI --> VD[View D: 双屏赛马]
    UI --> VE[View E: 诊断卡 & Issue Zip]
```

### 3.3 `trace_index.json`（v1）统一 Schema

支持**历史整秒日志（`clock.mode = "file_order"` / `"legacy_wall_estimate"`）**与**未来高精度日志（`clock.mode = "mono_ns"`）**无缝平滑升级——当日志出现 `mono_ns` 时只增填 `t_ms`，前端轨道名与视图代码零改动；所有原始证据保留 `line` + `byte_offset` + `byte_length`，无需扫全文件即可按需弹出原始 JSONL。

```jsonc
{
  "schema_version": "1.0",
  "bundle": {
    "id": "copilot-auto-5f1ef3af-20261224-214343",
    "source_kind": "copilot_skydive",         // "copilot_skydive" | "original_skydive"
    "sid": "5f1ef3af",
    "build_sha": null,
    "event_count": 1254,
    "event_names": 29
  },
  "clock": {
    "mode": "file_order",                     // "file_order" | "legacy_wall_estimate" | "mono_ns"
    "has_subsecond_ts": false,
    "event_resolution_ms": 1000,
    "wall_start_local": "2026-12-24T21:43:43.889682",
    "started_at_utc_ms": 1798119823890,
    "video_epoch_host_ns": null,              // 新版录制器写十进制字符串，避免 JS 53-bit 精度损失
    "av_offset_ms": 0.0,                      // 用户微调偏置；对原版赛马另有 align_ms
    "align_ms": 0.0,
    "offset_source": "estimated_from_meta"    // "mono_anchor" | "user_calibrated" | "estimated_from_meta"
  },
  "media": {
    "video_file": "recording.mov",
    "size_bytes": 600351724,
    "codec": "h264",
    "width": 4096,
    "height": 2304,
    "duration_ms": 202833.021,
    "vfr": true,
    "faststart": true,
    "audio_peaks_file": null                  // Phase 2: "audio_peaks.json" (20–100Hz)
  },
  "display": {
    "picture_w": 1056,
    "picture_h": 594,
    "logical_w": 2048,
    "logical_h": 1152,
    "backing_scale": 2.0
  },
  "kpis": {
    "turns": 19,
    "completed_turns": 12,
    "interrupted_turns": 7,
    "response_created": 44,
    "response_done": 42,
    "tool_calls": 614,
    "speculative_hits": 2,
    "speculative_misses": 14,
    "input_tokens": 786210,
    "cached_tokens": 709229,
    "uncached_tokens": 76981,
    "output_tokens": 2891,
    "cache_hit_rate": 0.9021,
    "observed_peak_60s_tokens": 345632,
    "observed_peak_60s_at_rel_s": 196.0
  },
  "frames": [
    {
      "file": "frames/t001-s000-input.jpg",
      "turn": 1,
      "step": 0,
      "encoded_px": [1056, 714],
      "main_view_px": [0, 0, 1056, 594],      // 自动识别 120px 多屏缩略图条，锁定主屏坐标区
      "filmstrip_h": 120,
      "referenced_in_events": true
    }
  ],
  "turns": [
    {
      "turn": 2,
      "t_ord_range": [120, 134],
      "t0_ms": 30110.0,                       // legacy 模式为秒级估算 (13:44:14Z - 13:43:43.890Z)；mono_ns 模式为精确相对毫秒
      "t1_ms": 32608.5,                       // t0_ms + elapsed_ms (2498.5)
      "time_confidence": "estimated",         // "exact" | "measured" | "estimated"
      "status": "completed",
      "interrupted": false,
      "prompt": "请帮我画一个很漂亮的花儿好吗？",
      "raw_user_text": "请帮我画一个很漂亮的花儿好吗？",
      "input_frame": "frames/t002-s000-input.jpg",
      "phase_spans": [
        { "phase": "working", "t0_ms": 30110.0, "t1_ms": 32608.5, "inferred": true }
      ],
      "llm_calls": [
        {
          "call_id": "t002-c01",
          "first_token_ms": 1860.5,
          "first_command_dispatch_ms": 2377.8,
          "output_tokens": 37,
          "raw_wire": "给你画一朵花。canvas open title \"一朵花\" 270,80,790,530",
          "prose_reply": "给你画一朵花。",
          "reply_equals_wire": false,
          "source": { "line": 130, "byte_offset": 25830, "byte_length": 170 }
        }
      ]
    }
  ],
  "spans": [
    {
      "id": "t1.a7",
      "track": "tool",                        // "vad" | "asr" | "speculative" | "sse" | "tool" | "phase"
      "turn": 1,
      "t_ord": 43,
      "t_ms": 14110.0,
      "duration_ms": 71.3,
      "label": "click",
      "collapsed_count": 1,                   // >1 时表示折叠后的连按胶囊，如 40× press
      "picture_point": [1042, 28],
      "screen_point": [2020.8, 54.3],
      "frame_file": "frames/t001-s000-input.jpg",
      "frame_bind": "heuristic_turn_input",   // "explicit" | "heuristic_step_filename" | "heuristic_turn_input"
      "source": { "line": 43, "byte_offset": 8277, "byte_length": 351 }
    }
  ],
  "usage": [
    {
      "call_index": 40,
      "turn": 17,
      "t_ord": 1189,
      "t_ms": 181110.0,
      "input_tokens": 21537,
      "cached_tokens": 2340,
      "uncached_tokens": 19197,
      "output_tokens": 18,
      "active_image_count": 8,
      "cache_hit_rate": 0.1087,
      "rolling_60s_total": 319480,
      "pruned_before": { "line": 1182, "threshold": 24, "retain_target": 8, "pruned_count": 16 },
      "rate_limited": null
    }
  ],
  "findings": [
    {
      "id": "f-001",
      "severity": "error",                    // "error" | "warn" | "info" | "missing"
      "rule": "PREMATURE_CANVAS_DONE",
      "turn": 2,
      "t_ord": 134,
      "t_ms": 33110.0,
      "title": "Turn 2 打开空画布后未绘制即结束",
      "evidence_lines": [129, 130, 133, 134]
    }
  ]
}
```

---

## Part 4 — 分阶段交付路线图（2 天 MVP → V2）

### 4.1 Phase 1：2 天可交付 MVP（仅 3 个核心文件，零外部依赖）

以 `copilot-auto-5f1ef3af-20261224-214343` 作为唯一验收 Golden Fixture，**严格控制范围为 3 个自包含文件**，拒绝过度设计：

| 文件路径 | 职责与核心实现边界 | 规模预算 |
| --- | --- | --- |
| **`explore/build_index.py`** | 读取 `events.jsonl`、`summary.meta.json`、`frames/*.jpg`（直接解析 JPEG SOF 头获取真实像素宽高，零 Pillow 依赖）；计算 `source` 字节偏移、按 `file_order` + 估算毫秒生成 `turns`/`spans`/`usage`（自动识别 `1056×714` `filmstrip_h=120`）；运行核心 6 条诊断规则（`TS_QUANTIZED_1S`、`REPLY_EQUALS_WIRE`、`PREMATURE_CANVAS_DONE`、`TOOL_SCREENSHOT_UNBOUND`、`GEOMETRY_MISMATCH`、`CACHE_CLIFF`）并写出 `trace_index.json` | ~300–400 行 |
| **`explore/serve.py`** | CLI 入口（支持 `python3 explore/serve.py <bundle_dir>`，后续可软链 `bin/skydive-explore`）：启动前若 `trace_index.json` 缺失则调用 `build_index.py` 构建；基于 stdlib `ThreadingHTTPServer` 托管 `index.html`、`trace_index.json`、`frames/*.jpg`、按字节偏移切片的 `/api/event?offset=&len=`，并对 `recording.mov` 实现严格 **RFC 7233 `206 Partial Content` 1 MB 分块流式 Range**（含 `HEAD` 与 `416`） | ~180–220 行 |
| **`explore/index.html`** | 零构建单页工作台（内联 CSS + 原生 ES JS + SVG/Canvas）：<br>• **上区**：4K `<video>` 播放器（`<video>.currentTime` 主时钟）+ 统一播放头；<br>• **中左**：19 张 Turn Story 卡与 6 条诊断红标筛选；<br>• **中右（View B 最小可用版）**：Wire X-Ray 卡片——左侧展示当轮输入 JPEG、绘制 `y=594` 多屏底条虚线与 `move`/`click`/`circle`/`canvas` 准星，右侧语法高亮 `raw_wire` 并显示 `first_token_ms` / `first_command_dispatch_ms` / `output_tokens` 三枚胶囊；<br>• **下区（View A + View C 最小可用版）**：按 `t_ord` 排列的轻量多轨瀑布（明确标 `order-only`）+ 42 个 `terra.usage` 点的 SVG 缓存命中率折线与两道 `image_watermark_pruned` 竖刀 | ~600–750 行 |

- **2 天节奏与硬验收门禁**：
  - **Day 1**：交付 `explore/build_index.py` + `explore/serve.py` + 单元测试。门禁：`trace_index.json` 构建耗时 `< 80 ms`，准确输出 `19 turns`、`42 usage`、`614 tools`、`21` 张 `1056×714`、`27` 张孤儿帧；`curl -I` / `curl -r 0-1048575` 返回 `206`，播放 600 MB `.mov` 时 Python 常驻内存 `< 40 MB`。
  - **Day 2**：交付 `explore/index.html`。门禁：
    1. 打开 `5f1ef3af`，任意拖动 600 MB 4K `.mov` `< 150 ms` 出帧；
    2. 点选 T01 `move 1042,28` → `click`，准星零偏移落在 `1056×714` 主屏区的 Teams 头像中心；
    3. 一眼在 Turn 2 卡片看到空画布提前收口红标、在 SVG 折线看到 T07（15.49%）与 T17（10.87%）两道缓存悬崖。
- **Phase 1 明确不做（防范围蔓延）**：离线声波波形、原版双屏赛马、火焰图动画、实时 SSE 录制接入、自动提 GitHub Issue。

---

### 4.2 Phase 2（V1.5）：遥测 P0 补丁 + 完整 X-Ray / 诊断 / 导出

1. **上游遥测 P0 补丁落地**：合入 Part 1.4 的 `TelemetryLogger.swift`（`ts_ms`、`mono_ns`、`seq`）与 `DesktopSession.swift`（去 `reply` 回退、补 `ui.phase_changed`、`continuation.input`、`frame.captured`、投机 Miss Diff、`call_id` 与 429 字段）；`build_index.py` 检测到 `mono_ns` 后自动切换 `clock.mode = "mono_ns"`，解锁真毫秒瀑布。
2. **录制器零漂移锚点与自动索引**：
   - `macos/skydive-capture/Recorder.swift` 导出 `video_epoch_host_ns` / `clock-map.json`；
   - `bin/skydive-auto-record` 修复 `extract_deduplicated_prompts()`（`:206-232`），在 `CopilotAutoSession.stop()` 末尾自动静默跑 `build_index.py`，并后台用 `ffmpeg` 生成 `audio_peaks.json`（20–100 Hz，`< 1.2s`）。
3. **视图增强**：
   - View A 接入音频波形轨、`Δt` 偏置微调持久化、连续 `press` 自动折叠为 `press ×40` 胶囊；
   - View B 增加 Before/After 卷帘 Diff、4K 实况画中画与生成/执行对比条；
   - View C 增加 60s 滚动观测用量曲线、Turn/Call 交互式火焰图与条件触发的 429 冷却红带；
   - View E 补齐全部 11 条诊断规则及一键隐私打码 + 紧凑 Issue `.zip` 导出。

---

### 4.3 Phase 3（V2）：双屏赛马、实时流与跨会话回归看板

1. **View D 原版 vs Copilot 双屏赛马**：接入 `~/Desktop/skydive-logs/auto-s*` 适配器，读取原版 `recording.mov` + `timeline.csv` + `sdprobe`/`sdoverlay` 轨道，支持 3 种起跑线对齐并将 `align_ms` 写入 `trace_index.json`，对不可观测的原版内部 LLM 指标严守 `N/A` 边界。
2. **可选实时双模（Live Tail Bridge）**：为正在进行的 Copilot Skydive 会话提供只读 `tail -f` SSE 端点，边跑边看准星、Phase 色带与滚动 TPM 曲线（不耦合原版探针采集）。
3. **跨归档回归趋势板**：扫描历史归档目录中的 `trace_index.json`，按 `build_sha` / 日期绘出 P50 TTFA、P50 TTFT、Prompt Cache 命中率、投机命中率与异常红标数的长期演进趋势，直接服务自动化 QA 回归门禁。
