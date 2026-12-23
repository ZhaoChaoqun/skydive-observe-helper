# 用命令行和抓包看懂 Skydive

这套小工具帮你亲手观察 Skydive 客户端在做什么：它和远端服务器之间收发了哪些请求和数据流，又和你这台 Mac 上的哪些进程、系统服务、文件打交道。所有命令都只读，不修改 Skydive。

先记住一张图，后面每个练习都在验证图里的一条线。

```mermaid
flowchart LR
  subgraph Mac["你的 Mac"]
    SD["Skydive.app"]
    GPT["ChatGPT 桌面端\n(codex app-server)"]
    SCK["ScreenCaptureKit\n截屏 / 屏幕视频流 / 麦克风"]
    VT["VideoToolbox\nH.264 编码"]
    IN["鼠标键盘事件\n覆盖层窗口"]
    DB[("任务库 primary.sqlite3")]
  end
  subgraph Cloud["OpenAI"]
    API["chatgpt.com HTTPS\n信令 / 配置 / 遥测"]
    RTC["WebRTC 媒体服务器\n模型在这里看画面、听声音"]
  end
  SD <-->|"Unix 套接字 settings.sock"| GPT
  SD --> SCK --> VT
  SD --> IN
  SD --> DB
  SD <-->|"HTTPS (TCP 443, 走代理 utun5)"| API
  SD <-->|"UDP (en0)：STUN → DTLS → SRTP 音视频 + DataChannel 事件"| RTC
```

## 准备

```bash
cd skydive-observe
./sd.sh help
```

在“终端”里运行。`net`、`http`、`media`、`db` 不需要 sudo；`capture`、`tls`、`files` 需要输入一次 sudo 密码，因为 macOS 只允许 root 抓包和跟踪文件读写。抓包只保存包头，内容本来就是加密的。

每条命令都会把输出同时存到桌面的 `skydive-logs` 文件夹：`net-20261218-163025.log` 是屏幕上看到的内容，`net-20261218-163025.raw.csv` 是 nettop 的原始数据（`http`、`media` 是原始日志行 `.raw.log`，`capture`、`tls` 是抓包文件 `.raw.pcap`）。想换目录就在命令前加 `SD_LOG_DIR=/某个目录`。

最好开三个终端窗口并排放：一个跑 `./sd.sh net`，一个跑 `./sd.sh http`，一个跑 `./sd.sh db`，然后对 Skydive 说一句话，例如“打开计算器算 12 乘 34”。三个窗口会在同一秒一起动起来，这就是一次完整交互。

也可以用一条命令同时记录这三路：

```bash
./sd.sh all
```

先运行它，再去和 Skydive 交互，结束后回到终端按 Ctrl-C。所有数据存进桌面 `skydive-logs/session-<时间>/`：`net.raw.csv`、`http.raw.log`、`db.jsonl` 是原始数据，`net.log`、`http.log`、`db.log` 是整理后的文字，`report.md` 是自动生成的分析报告（会话起止、任务、每条命令和结果、每个 HTTPS 请求的推测类型、合并时间线），`timeline.csv` 是同一条时间线的表格版。之后想重新生成报告，运行 `./sd.sh analyze ~/Desktop/skydive-logs/session-<时间>`。

除了网络、HTTPS 和任务库，`all` 还会同时运行两个原生小工具（在 `../skydive-trace/probe/`）：

- `sdprobe` 记录 Skydive 在屏幕上的动作：点击位置、功能键、切换应用，存进 `probe.jsonl`。报告的命令表会多一列“屏幕上的动作”，例如“点击 8 次 · 计算器（命令后 -16 ms）”，并排除你自己的鼠标和键盘操作。
- `sdoverlay` 记录 Skydive 显示的结果浮窗。浮窗是画在一块透明全屏画布上的，不是单独的窗口；它每秒只截这块画布一次，发现新内容就用 macOS 自带的文字识别读出文字，存进 `overlay.jsonl`，截图存在 `overlays/`。报告里会多一节“Skydive 显示的浮窗”。

另外，`all` 默认会抓包：如果装了 Wireshark（它的 ChmodBPF 组件让你的账户可以直接抓包），不需要密码；否则开始时要求输入一次开机密码（sudo）。之后把 WebRTC 的 UDP 包存成 `media.pcap`（每个包只存前 200 字节）、HTTPS 握手包存成 `tls.pcap`。报告里只列出包数和文件大小，不做解析；需要时用 `./sd.sh explain <文件>` 或 Wireshark 打开。不想抓包就这样运行：`SD_NO_CAPTURE=1 ./sd.sh all`。

`sdoverlay` 需要“终端”有“屏幕录制”权限（系统设置 → 隐私与安全性 → 屏幕录制）。没有权限时截不到图，浮窗一节就是空的。

## 练习 0：Skydive 空闲时开着哪些门

```bash
./sd.sh ps
./sd.sh sockets
```

实测输出（节选）：

```text
TCP 10.18.200.22:58540 (LISTEN)
UDP 10.18.200.22:56304
UDP 10.10.10.10:53328
== 本地 Unix 套接字，以及另一端是哪个进程
  Skydive <-> ChatGPT (pid 30341)  /tmp/codex-skydive-24s6i9/settings.sock
== 网卡：en0 = 10.18.200.22；chatgpt.com 当前解析为 6.6.0.88，走网卡 utun5
```

怎么理解：

- 没在说话时，Skydive 已经在每块网卡上开好了 UDP 端口和 TCP 监听端口。它们是 WebRTC 的 ICE 候选地址，是提前“预热”的，下一次会话可以马上开始打洞。会话结束后大约 1 秒，你会看到这些端口号换成一组新的。
- `settings.sock` 是 Skydive 和 ChatGPT 桌面端之间的本地通道。Skydive 本身不保存你的 ChatGPT 登录，它通过 ChatGPT 桌面端里的 `codex app-server` 拿身份和设置。
- `chatgpt.com` 解析成 `6.6.0.88` 并走 `utun5`，说明 HTTPS 经过了你本机的代理（假 IP 模式）；WebRTC 的 UDP 则直接走 `en0`，绕开了代理。

小实验：开始一次语音会话，再跑一次 `./sd.sh sockets`，对比 UDP 端口有没有变。

## 练习 1：流量什么时候涨

```bash
./sd.sh net
```

每秒一行上行和下行。空闲时是 0；会话开始后上行立刻到几百 kbps，因为屏幕视频和麦克风开始持续上传；屏幕静止时大约 100 kbps，Skydive 点点击击、画面变化时到 150–540 kbps，切换窗口的一瞬间能冲到 2–4 Mbps（视频编码器要发一个完整的关键帧）。下行一直很小，大约 30 kbps，因为服务器回传的只有 DataChannel 里的命令和少量音频。

kbps 是每秒千比特，1 kbps = 125 字节/秒，400 kbps ≈ 50 KB/秒 ≈ 3 MB/分钟。

小实验：让 Skydive 什么都不做、你也不动屏幕，看上行降到多少；然后你自己滚动一个网页，看上行怎么变。你会发现上行几乎只跟“屏幕变化多少”有关，和 Skydive 是否在思考无关。

## 练习 2：HTTPS 请求和响应

```bash
./sd.sh http
```

这条命令读取 macOS 系统日志里 Skydive 的网络库（CFNetwork）记录，每个请求一行“请求”，完成后一行“响应”。实测会话开始时的输出：

```text
15:10:37.357  -> 请求  task 4AFA.77   请求体      0 B
15:10:37.461  <- 响应  task 4AFA.77   HTTP 200  h2  发 129 B / 收 752 B  用时 241 ms  conn#39 新连接 TCP 133ms TLS 68ms
15:10:37.940  -> 请求  task 7013.1    请求体    841 B
15:10:38.094  <- 响应  task 7013.1    HTTP 200  h2  发 2537 B / 收 12584 B  用时 343 ms  conn#40 新连接 TCP 136ms TLS 69ms
15:10:38.340  -> 请求  task 736D.162  请求体    786 B
15:10:38.430  <- 响应  task 736D.162  HTTP 202  h2  发 2410 B / 收 1147 B  用时 224 ms  conn#41 新连接 TCP 133ms TLS 67ms
15:10:38.658  -> 请求  task 90D9.163  请求体    839 B
15:10:38.746  <- 响应  task 90D9.163  HTTP 202  h2  发 886 B / 收 659 B  用时 88 ms  conn#41 复用连接
```

怎么理解：

- 一次会话启动时，Skydive 会新建 3 条 HTTP/2 连接（conn#39、#40、#41），每条连接的 TCP 握手约 133 ms、TLS 握手约 68 ms，之后的请求都复用这些连接。
- “请求体 0 B”的是 GET，有请求体的是 POST。状态码 200 是正常返回数据；202 Accepted 表示“收到了，稍后处理”，常见于遥测和事件上报，它们在会话里每隔几十秒就会出现一次。
- 系统日志把 URL 和域名记成 `<private>` 或哈希，所以这里看不出路径。根据之前的二进制分析，会话建立用的是 `chatgpt.com/realtime/sd`：客户端 POST 一个 offer（WebRTC 的 SDP 加上任务状态快照），服务器回 answer。把具体某一行对应到哪个接口，目前是推断，还没有用明文验证过。

小实验：开着 `http` 窗口，点 Skydive 的 Start Voice，再点 Stop。数一数开始和结束各有几次请求。

## 练习 3：看 HTTPS 连到了哪些域名（sudo）

```bash
./sd.sh tls 20
```

在这 20 秒内开始一次 Skydive 会话。TLS 握手的第一个包（ClientHello）里，要访问的域名（SNI）是明文的，所以抓包能看出“连的是谁”，但看不到请求内容。注意这里会抓到本机所有应用的 HTTPS 握手，你要根据时间点判断哪些属于 Skydive。

## 练习 4：抓 WebRTC 包，看实时通道的“握手 → 媒体 → 命令”（sudo）

```bash
./sd.sh capture 30
```

在这 30 秒里开始会话、说一句让 Skydive 动手的话。脚本先用 `tcpdump` 抓 en0 上的 UDP 包，再用 `pcap_explain.py` 按 WebRTC 的规则（RFC 7983：看每个 UDP 包的第一个字节）逐个解释。下面是用构造样例跑出来的输出格式，真实数据的数字会不同：

```text
== 2. WebRTC 会话 :56304 ⇄ 20.1.2.3:3478
   15:10:00.000  +      0 ms  → Binding Request USERNAME=abcd:… USE-CANDIDATE（选定这条路径）
   15:10:00.039  +     40 ms  ← Binding Success XOR-MAPPED-ADDRESS=203.0.113.9:56304（对方看到的我的公网地址）
   15:10:00.049  +     50 ms  → DTLS Handshake ClientHello
   15:10:00.099  +    100 ms  ← DTLS Handshake ServerHello
   RTP 媒体流（SRTP：包头可读，内容加密）：
     → SSRC 00002222  PT=96   …  128.0 kbps，约 8.4 帧/秒  → 视频（每帧以 marker 位结束）
     → SSRC 00001111  PT=111  …   49.3 包/秒  52.9 kbps  → 音频（Opus，约 50 包/秒）
   DataChannel（JSON 事件，经 SCTP/DTLS 加密）：→ 5 个包 0.9 KB，← 5 个包 1.7 KB
```

怎么理解，按时间顺序：

1. **STUN**：先打洞。Skydive 发 Binding Request，服务器回 Binding Success，并告诉它“我看到你的公网地址是多少”。带 USE-CANDIDATE 的那次表示选定了这条路径。
2. **DTLS**：在 UDP 上做一次 TLS 握手，协商出加密密钥。
3. **SRTP（RTP）**：之后的音视频都用这个密钥加密。包头仍是明文，所以能数出有几路流、每秒多少包、多少 kbps，视频还能从 marker 位数出帧率。上行有一路约 50 包/秒的 Opus 音频（麦克风）和一路约 30 帧/秒的 H.264 视频（屏幕）。
4. **RTCP**：双方互相报告丢包和带宽，服务器靠它让客户端调整码率。
5. **DataChannel**：DTLS 的 “ApplicationData” 包，里面是 SCTP，再里面是 JSON 事件，比如 `computer.commands`（服务器让客户端点击、输入、画标注）和 `computer.command.results`（客户端回报执行结果）。内容加密，但包的大小和时间可以对上：下行出现一小串包后，紧接着屏幕上就会有一次点击。

小实验：同时开着 `./sd.sh db`，把 capture 报告里“最活跃的秒”和 db 窗口里“模型命令”的时间对一下。

## 练习 5：本地任务库，应用层的“请求 / 响应”

```bash
./sd.sh db --last 300
```

Skydive 把会话历史写在本地 SQLite 里。实测（计算器任务）：

```text
15:11:57.018  >> 模型命令    item000269   412 B  task 42
15:11:57.128  << 执行结果    item000270   471 B  task 42
15:11:57.164  << 执行结果    item000271   431 B  task 42
15:11:57.226  << 执行结果    item000272   471 B  task 42
…（一共 16 条结果，对应一次批量点击 8 个按钮）
[任务 42] done/success  请求「Open Calculator, clear it, and use its buttons to compute the requested expression.」  标题「Compute 345 + 678」
```

这就是模型和客户端之间的“请求 / 响应”：服务器下发一条命令（可以一次包含多步），客户端每执行一步回结果，结果通常两条一组出现（大小约 470 B 和 430 B，具体各是什么还看不到）。命令和推理在库里是密文，只能看大小和节奏；任务摘要是明文，它是服务器对你说的话做的总结。

## 练习 6：本机媒体管线

```bash
./sd.sh media
```

实测：

```text
15:11:46.288  H.264 编码器 4a14 1056x532   30.4 fps  实际   158.6 kbps / 目标 2247.0 kbps  单帧编码 1.92 ms
15:11:46      截屏调用 9 次/秒
15:11:50.288  H.264 编码器 4a14 1056x532   30.0 fps  实际   912.7 kbps / 目标 2247.0 kbps  单帧编码 1.92 ms
```

Skydive 用 ScreenCaptureKit 持续抓当前屏幕，缩到约 1056×532，用硬件 H.264 每秒编 30 帧，每帧只要约 2 ms。“实际 kbps”就是练习 1 里上行的主要来源。截屏调用（每秒几次到十几次）是另一条路径：抓完整分辨率的截图，不写入磁盘，它的频率和模型命令没有明显关联，具体用途还没确认。切换应用或窗口时会看到“屏幕视频流停止 / 开始”，编码器也会换一个新的。

## 练习 7：文件读写（sudo）

```bash
./sd.sh files
```

会话进行时，你会看到 Skydive 不断写 `primary.sqlite3-wal`，这就是练习 5 里那些记录落盘的过程。

## 想看到明文的请求和响应，有两条路

上面的方法都只能看到结构、大小和时间，因为 Skydive 的所有远程通信都加密了。如果你想看真正的 JSON：

1. **Skydive 自带的开发者日志窗口。** 二进制里有一个隐藏开关 `skydive.showDeveloperSettings`，打开后应该会出现一个 WebSocket 日志窗口和 “Show raw messages” 选项，能直接显示 DataChannel 里的事件。这是未公开的内部功能，我还没有实际打开验证过；要不要开由你决定。开关命令是 `defaults write com.openai.sky.dive skydive.showDeveloperSettings -bool true`，重启 Skydive 后生效；关闭用 `defaults delete com.openai.sky.dive skydive.showDeveloperSettings`。
2. **mitmproxy**（本机已安装）。它能解密 HTTPS，但需要让系统信任它的根证书，还要把 Skydive 的流量导进去，Skydive 也可能做了证书校验而拒绝连接。即使成功，也只能看到 HTTPS 那部分（信令、配置、遥测），WebRTC 的音视频和 DataChannel 不走 HTTP，看不到。不建议作为第一步。

## 各命令看到什么

| 命令 | 观察的是 | 数据来源 | 能看到内容吗 |
| --- | --- | --- | --- |
| `sockets` | 连接、端口、本地对端进程 | lsof | 只有地址 |
| `net` / `flows` | 每秒字节数 | nettop | 只有字节数 |
| `http` | 每个 HTTPS 请求的大小、状态码、耗时 | 系统日志 CFNetwork | URL 被隐藏 |
| `tls` | 连到哪个域名 | tcpdump + TLS SNI | 只有域名 |
| `capture` | STUN / DTLS / 音视频流 / DataChannel 节奏 | tcpdump + RTP 包头 | 包头可读，内容加密 |
| `db` | 任务、命令、结果、推理块 | 本地任务库 | 任务摘要明文，命令和推理是密文 |
| `media` | 截屏、视频流、编码器 | 系统日志 | 统计数字 |
| `files` | 文件读写 | fs_usage | 文件路径 |

网页版的 Skydive Trace（`../skydive-trace`）把这些来源合在一起，按“每条模型命令一步”展示；这套命令行工具是它的拆开版，方便你一层一层看。

## 用 Wireshark 看抓包

Wireshark 里已经准备了一个名为 **Skydive** 的配置文件（`~/.config/wireshark/profiles/Skydive`），它打开了 RTP 识别（Wireshark 默认不把 UDP 识别为 RTP），并在过滤栏右侧加了 7 个按钮：STUN 打洞、DTLS 握手、DataChannel、音频 Opus、视频、RTCP 反馈、HTTPS 域名。

1. 打开 Wireshark，点窗口右下角状态栏的 “Profile: Default”，选 **Skydive**。
2. File → Open，选记录文件夹里的 `media.pcap`（或 `tls.pcap`）。
3. 点过滤按钮看不同类型的包。区分上下行可以在过滤栏加 `ip.src == 你的 en0 地址`（上行）或 `ip.dst == …`（下行），en0 地址用 `ipconfig getifaddr en0` 查。
4. Telephony → RTP → RTP Streams：每一路音视频流的包数、码率、丢包、抖动。
5. Statistics → I/O Graphs：点 + 新增几条曲线，Display filter 分别填 `rtp.p_type == 111 && ip.dst == 你的地址`（Skydive 说话）、`rtp && rtp.p_type != 111`（屏幕视频）、`dtls.record.content_type == 23`（DataChannel 命令和结果），Y 轴选 Bytes/s，就能在一张图上看三者的节奏。
