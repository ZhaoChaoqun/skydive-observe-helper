#!/bin/bash
# sd.sh - small toolbox for watching what the Skydive client does.
# Usage: ./sd.sh <command>      (run ./sd.sh help for the list)
# Every command also saves its output to ~/Desktop/skydive-logs (override with SD_LOG_DIR):
#   <command>-<time>.log      what you see on screen
#   <command>-<time>.raw.*    the unprocessed tool output (nettop CSV, log stream lines, pcap)
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
PY=/usr/bin/python3
LOGDIR="${SD_LOG_DIR:-$HOME/Desktop/skydive-logs}"
STAMP=$(date +%Y%m%d-%H%M%S)
CMD="${1:-help}"
PRIV=sudo; [ -r /dev/bpf0 ] && [ -w /dev/bpf0 ] && PRIV=""   # Wireshark's ChmodBPF lets us capture without sudo
skypid() { /usr/bin/pgrep -x Skydive | head -1; }
need_pid() { P=$(skypid); [ -n "$P" ] || { echo "Skydive 没在运行"; exit 1; }; }
media_port() { /usr/sbin/lsof -nP -a -p "$P" -iUDP 2>/dev/null | awk -v ip="$1" '$9 ~ ip":" {split($9,a,":"); print a[2]}' | head -1; }
start_log() {
  mkdir -p "$LOGDIR" || { echo "无法创建 $LOGDIR"; exit 1; }
  OUT="$LOGDIR/$CMD-$STAMP.log"
  RAW="$LOGDIR/$CMD-$STAMP.raw.$1"
  echo "保存到：$OUT"
  [ "$1" != "none" ] && echo "原始数据：$RAW"
  echo
}

case "$CMD" in
  ps)
    need_pid; start_log none
    { echo "== Skydive 进程"; ps -o pid,ppid,etime,%cpu,rss,command -p "$P"
      echo; echo "== ChatGPT 桌面端里的 codex app-server（Skydive 通过它拿 ChatGPT 身份）"
      ps -A -o pid,ppid,command | grep 'codex' | grep 'app-server' | grep -v grep | cut -c1-180; } | tee "$OUT" ;;
  sockets)
    need_pid; start_log none
    { echo "== 网络套接字（TCP 连接、ICE 监听端口、WebRTC 用的 UDP 端口）"
      /usr/sbin/lsof -nP -a -p "$P" -i
      echo; echo "== 本地 Unix 套接字，以及另一端是哪个进程"
      for peer in $(/usr/sbin/lsof -nP -a -p "$P" -U -F n | sed -n 's/^n->//p'); do
        hit=$(/usr/sbin/lsof -nP -U 2>/dev/null | awk -v p="$peer" '$6 == p && $1 != "Skydive" {printf "  Skydive <-> %s (pid %s)  %s\n", $1, $2, $NF}')
        echo "${hit:-  Skydive <-> ${peer} （对端是系统服务或已关闭，lsof 看不到具体进程）}"
      done
      echo; echo "== 网卡：en0 = $(ipconfig getifaddr en0 2>/dev/null)；chatgpt.com 当前解析为 $(dscacheutil -q host -a name chatgpt.com 2>/dev/null | awk '/ip_address/{print $2; exit}')，走网卡 $(route -n get chatgpt.com 2>/dev/null | awk '/interface/{print $2}')"
    } | tee "$OUT" ;;
  net)
    need_pid; start_log csv
    echo "每秒一行：Skydive 进程的上行/下行（Ctrl-C 结束）"
    /usr/bin/script -q /dev/null /usr/bin/nettop -P -d -n -s 1 -L 0 -p "$P" -J time,bytes_in,bytes_out | tee "$RAW" |
      awk -F, '{ gsub(/\r/, "") } $2 ~ /^Skydive/ { if (n++) { printf "%s  上行 %8.1f kbps   下行 %8.1f kbps\n", substr($1,1,8), $4*8/1000, $3*8/1000; fflush() } }' |
      tee "$OUT" ;;
  flows)
    need_pid; start_log csv
    echo "每秒每个连接的字节数（只显示有流量的连接，Ctrl-C 结束）"
    /usr/bin/script -q /dev/null /usr/bin/nettop -d -n -s 1 -L 0 -p "$P" -J time,bytes_in,bytes_out | tee "$RAW" |
      awk -F, '{ gsub(/\r/, "") } NF>=4 && $1 ~ /^[0-9]/ && $2 !~ /^Skydive/ && ($3+$4)>0 { printf "%s  %-58s 上行 %8d B  下行 %8d B\n", substr($1,1,8), $2, $4, $3; fflush() }' |
      tee "$OUT" ;;
  http)
    start_log log
    echo "Skydive 发出的每个 HTTPS 请求：请求体大小、状态码、协议、收发字节、耗时（Ctrl-C 结束）"
    /usr/bin/log stream --style compact --predicate 'process == "Skydive" AND subsystem == "com.apple.CFNetwork"' | tee "$RAW" |
      $PY -u "$DIR/sd_log.py" http | tee "$OUT" ;;
  media)
    start_log log
    echo "截屏调用、屏幕视频流开始/停止、H.264 编码器统计（Ctrl-C 结束）"
    /usr/bin/log stream --style compact --predicate 'process == "Skydive" AND (eventMessage CONTAINS "captureScreenshot" OR eventMessage CONTAINS "RPDaemonProxy" OR eventMessage CONTAINS "VCPRateControlSession (")' | tee "$RAW" |
      $PY -u "$DIR/sd_log.py" media | tee "$OUT" ;;
  db)
    start_log none
    shift; $PY -u "$DIR/sd_db.py" "$@" | tee "$OUT" ;;
  files)
    start_log none
    echo "Skydive 的文件读写（需要 sudo；Ctrl-C 结束）"
    sudo /usr/bin/fs_usage -w -f filesys Skydive | grep --line-buffered -E 'open|write|rename|unlink|mkdir' | grep --line-buffered -v -E 'getattrlist|stat64' | tee "$OUT" ;;
  capture)
    need_pid; start_log pcap
    SECS="${2:-20}"; IP=$(ipconfig getifaddr en0); PORT=$(media_port "$IP")
    TMP="/tmp/skydive-media-$STAMP.pcap"
    echo "抓 en0 上的 UDP 包 $SECS 秒（Skydive 当前在 en0 上的 UDP 端口：${PORT:-未知}；每个包只保存前 200 字节）"
    [ -n "$PRIV" ] && { sudo -v || exit 1; }
    $PRIV /usr/sbin/tcpdump -i en0 -n -s 200 -w "$TMP" "udp and host $IP and not port 53 and not port 5353" 2>/dev/null & TP=$!
    sleep "$SECS"; $PRIV kill "$TP" 2>/dev/null; wait "$TP" 2>/dev/null
    [ -n "$PRIV" ] && sudo chown "$(id -u)" "$TMP"; cp "$TMP" "$RAW"
    $PY -u "$DIR/pcap_explain.py" "$RAW" --local "$IP" | tee "$OUT" ;;
  tls)
    start_log pcap
    SECS="${2:-20}"
    IF=$(route -n get chatgpt.com 2>/dev/null | awk '/interface/{print $2}'); IF=${IF:-en0}
    TMP="/tmp/skydive-tls-$STAMP.pcap"
    echo "抓 ${IF} 上 443 端口的 TLS 握手包 $SECS 秒（包含本机所有应用的 HTTPS 握手）"
    [ -n "$PRIV" ] && { sudo -v || exit 1; }
    $PRIV /usr/sbin/tcpdump -i "$IF" -n -s 1500 -w "$TMP" 'tcp port 443 and (tcp[((tcp[12] & 0xf0) >> 2)] = 0x16)' 2>/dev/null & TP=$!
    sleep "$SECS"; $PRIV kill "$TP" 2>/dev/null; wait "$TP" 2>/dev/null
    [ -n "$PRIV" ] && sudo chown "$(id -u)" "$TMP"; cp "$TMP" "$RAW"
    $PY -u "$DIR/pcap_explain.py" "$RAW" | tee "$OUT" ;;
  all)
    need_pid
    SES="$LOGDIR/session-$STAMP"; mkdir -p "$SES" || exit 1
    date +%Y-%m-%d > "$SES/date.txt"
    echo "同时记录 网络 / HTTPS / 任务库 / 屏幕动作 / 浮窗，保存到：$SES"
    echo "现在去和 Skydive 交互；结束后回到这里按 Ctrl-C，会自动生成分析报告。"
    echo "（屏幕上的“网络”行只显示有流量的秒；完整数据都在文件里）"
    echo
    stop_all() { [ -n "$CAP" ] && $PRIV ${PRIV:+-n} /usr/bin/pkill -TERM -f "tcpdump .*$SES/" ; for sp in $(/usr/bin/pgrep -P $$ -x script); do /usr/bin/pkill -TERM -P "$sp"; done; /usr/bin/pkill -TERM -P $$; }
    CAP=""
    if [ "${SD_NO_CAPTURE:-0}" != 1 ]; then
      if [ -z "$PRIV" ]; then CAP=1
      else
        echo "抓包需要管理员权限（tcpdump）。请输入开机密码；不想抓包就设 SD_NO_CAPTURE=1 再运行。"
        if sudo -v; then CAP=1; else echo "（sudo 失败，这次不抓包）"; fi
      fi
    fi
    trap 'echo; echo "停止记录……"; exec 3>&2 2>/dev/null; stop_all' INT
    if [ -n "$CAP" ]; then
      ME=$(id -un); IP=$(ipconfig getifaddr en0)
      if [ -n "$IP" ]; then
        $PRIV /usr/sbin/tcpdump -i en0 -n -U -s 200 ${PRIV:+-Z "$ME"} -w "$SES/media.pcap" "udp and host $IP and not port 53 and not port 5353" 2>"$SES/tcpdump-media.err" &
      fi
      TIF=$(route -n get chatgpt.com 2>/dev/null | awk '/interface/{print $2}'); TIF=${TIF:-en0}
      $PRIV /usr/sbin/tcpdump -i "$TIF" -n -U -s 1500 ${PRIV:+-Z "$ME"} -w "$SES/tls.pcap" 'tcp port 443 and (tcp[((tcp[12] & 0xf0) >> 2)] = 0x16)' 2>"$SES/tcpdump-tls.err" &
      echo "抓包中：WebRTC 的 UDP 包（en0，每包只存前 200 字节）→ media.pcap；HTTPS 握手包（${TIF}）→ tls.pcap"
      [ -n "$PRIV" ] && ( while sleep 60; do sudo -n -v 2>/dev/null; done ) &
    fi
    /usr/bin/script -q /dev/null /usr/bin/nettop -P -d -n -s 1 -L 0 -p "$P" -J time,bytes_in,bytes_out < /dev/null 2>/dev/null | tee "$SES/net.raw.csv" |
      awk -F, '{ gsub(/\r/, "") } $2 ~ /^Skydive/ { if (n++) { up=$4*8/1000; dn=$3*8/1000; line=sprintf("%s  上行 %8.1f kbps   下行 %8.1f kbps", substr($1,1,8), up, dn); print line; fflush(); if (up+dn >= 1) { printf "[网络]  %s\n", line > "/dev/tty"; fflush("/dev/tty") } } }' > "$SES/net.log" &
    /usr/bin/script -q /dev/null /usr/bin/nettop -d -n -s 1 -L 0 -p "$P" -J time,bytes_in,bytes_out < /dev/null 2>/dev/null > "$SES/flows.raw.csv" &
    ( while true; do echo "## $(date +%H:%M:%S)"; /usr/sbin/lsof -nP -a -p "$P" -iUDP 2>/dev/null | awk 'NR>1{print $9}'; sleep 3; done ) > "$SES/skydive_udp.log" &
    /usr/bin/log stream --style compact --predicate 'process == "Skydive" AND subsystem == "com.apple.CFNetwork"' < /dev/null 2>/dev/null | tee "$SES/http.raw.log" |
      $PY -u "$DIR/sd_log.py" http | tee "$SES/http.log" | sed -l 's/^/[HTTP]  /' &
    PROBE="$DIR/../skydive-trace/probe/sdprobe"
    if [ -x "$PROBE" ]; then
      "$PROBE" < /dev/null 2>/dev/null | tee "$SES/probe.jsonl" | $PY -u -c 'import sys,json
for l in sys.stdin:
    try: e=json.loads(l)
    except Exception: continue
    if e.get("type")=="mouse_down": print("[动作]  鼠标按下 (%.0f, %.0f) · %s" % (e["x"], e["y"], e.get("front_app","")), flush=True)
    elif e.get("type")=="app_activated": print("[动作]  切换到 %s" % e.get("app",""), flush=True)
    elif e.get("type")=="key_down" and e.get("key")!="char": print("[动作]  按键 %s · %s" % ("+".join((e.get("mods") or [])+[e.get("key","?")]), e.get("front_app","")), flush=True)' &
    else
      echo "（没找到探针 ${PROBE}，这次不记录屏幕动作）"
    fi
    OVERLAY="$DIR/../skydive-trace/probe/sdoverlay"
    if [ -x "$OVERLAY" ]; then
      "$OVERLAY" --save "$SES/overlays" --interval 1 < /dev/null 2>/dev/null | tee "$SES/overlay.jsonl" | $PY -u -c 'import sys,json
for l in sys.stdin:
    try: e=json.loads(l)
    except Exception: continue
    if e.get("type") in ("overlay_shown","overlay_changed"):
        txt=(e.get("text") or "").replace("\n"," / ")
        print("[浮窗]  %s (%.0f, %.0f) %.0fx%.0f：%s" % ("出现" if e["type"]=="overlay_shown" else "变化", e["x"], e["y"], e["w"], e["h"], txt or "（无文字，可能是标注线条）"), flush=True)
    elif e.get("type")=="overlay_hidden": print("[浮窗]  消失", flush=True)' &
    fi
    $PY -u "$DIR/sd_db.py" --jsonl "$SES/db.jsonl" < /dev/null | tee "$SES/db.log" | grep --line-buffered -v -E '推理块|^任务库|^命令和推理|^$' | sed -l 's/^/[任务库] /' &
    wait; wait 2>/dev/null; [ -e /dev/fd/3 ] && exec 2>&3 3>&-
    trap - INT
    sleep 1
    echo "生成分析报告……"; echo
    $PY "$DIR/sd_analyze.py" "$SES" ;;
  analyze)
    shift; $PY "$DIR/sd_analyze.py" "${1:?用法: ./sd.sh analyze <session 文件夹>}" ;;
  explain)
    shift; $PY -u "$DIR/pcap_explain.py" "$@" ;;
  help|*)
    cat <<'EOF'
sd.sh - 观察 Skydive 客户端（输出同时保存到 ~/Desktop/skydive-logs，可用 SD_LOG_DIR 改目录）
  ps               Skydive 进程，以及给它提供身份的 codex app-server
  sockets          网络连接、UDP 端口、本地 Unix 套接字（含对端进程）
  net              每秒上行/下行 kbps
  flows            每秒每个连接的字节数
  http             每个 HTTPS 请求的大小、状态码、耗时（URL 在系统日志里是隐藏的）
  media            截屏调用频率、屏幕视频流开始/停止、H.264 编码器 fps 和码率
  db [--last 300]  任务库实时记录：任务摘要、模型命令、执行结果、推理块
  files            Skydive 的文件读写（sudo）
  capture [秒]     抓 WebRTC 的 UDP 包并解释 STUN / DTLS / RTP / DataChannel（sudo）
  tls [秒]         抓 HTTPS 握手，看 TLS SNI 域名（sudo）
  explain FILE     解释任意 pcap / pcapng 文件
  all              同时记录 net + http + db，Ctrl-C 结束后自动生成分析报告
  analyze DIR      对一次 all 记录重新生成报告
EOF
    ;;
esac
