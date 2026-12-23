#!/usr/bin/env python3
"""Explain a tcpdump capture of Skydive traffic in plain words.

    python3 pcap_explain.py capture.pcap [--local 10.18.200.22] [--events 40]

UDP packets are demultiplexed the way WebRTC does it (RFC 7983, first byte):
   0-3    STUN   (ICE connectivity checks, NAT discovery)
   20-63  DTLS   (handshake, then "application data" = SCTP = DataChannel messages)
   128-191 RTP / RTCP (SRTP media: header is readable, payload is encrypted)
TCP port 443: the TLS ClientHello carries the server name (SNI) in clear text.
Only headers are interpreted; encrypted payloads stay encrypted.
"""
import argparse
import collections
import datetime as dt
import ipaddress
import signal
import struct
import sys

signal.signal(signal.SIGPIPE, signal.SIG_DFL)

STUN_TYPES = {0x0001: "Binding Request", 0x0101: "Binding Success", 0x0111: "Binding Error", 0x0011: "Binding Indication",
              0x0003: "Allocate Request", 0x0103: "Allocate Success", 0x0113: "Allocate Error"}
DTLS_CT = {20: "ChangeCipherSpec", 21: "Alert", 22: "Handshake", 23: "ApplicationData"}
DTLS_HS = {1: "ClientHello", 2: "ServerHello", 3: "HelloVerifyRequest", 11: "Certificate", 12: "ServerKeyExchange",
           13: "CertificateRequest", 14: "ServerHelloDone", 15: "CertificateVerify", 16: "ClientKeyExchange", 20: "Finished"}
RTCP_PT = {200: "SR 发送端报告", 201: "RR 接收端报告", 202: "SDES", 203: "BYE", 204: "APP", 205: "RTPFB 传输反馈(NACK/TWCC)", 206: "PSFB 画面反馈(PLI/FIR/REMB)"}


# ------------------------------------------------------------------ readers
def read_packets(path):
    with open(path, "rb") as f:
        data = f.read()
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4", b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"):
        yield from read_pcap(data)
    elif magic == b"\x0a\x0d\x0d\x0a":
        yield from read_pcapng(data)
    else:
        raise SystemExit("不是 pcap / pcapng 文件")


def read_pcap(data):
    le = data[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1")
    nano = data[:4] in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    e = "<" if le else ">"
    linktype = struct.unpack(e + "I", data[20:24])[0]
    off = 24
    while off + 16 <= len(data):
        sec, frac, incl, orig = struct.unpack(e + "IIII", data[off:off + 16])
        off += 16
        yield sec + frac / (1e9 if nano else 1e6), linktype, data[off:off + incl], orig
        off += incl


def read_pcapng(data):
    off, links, e = 0, [], "<"
    while off + 12 <= len(data):
        btype = struct.unpack(e + "I", data[off:off + 4])[0]
        if btype == 0x0A0D0D0A:
            e = "<" if data[off + 8:off + 12] == b"\x4d\x3c\x2b\x1a" else ">"
            links = []
        blen = struct.unpack(e + "I", data[off + 4:off + 8])[0]
        body = data[off + 8:off + blen - 4]
        if btype == 1:
            links.append(struct.unpack(e + "H", body[:2])[0])
        elif btype == 6:
            iface, hi, lo, incl, orig = struct.unpack(e + "IIIII", body[:20])
            ts = ((hi << 32) | lo) / 1e6
            yield ts, links[iface] if iface < len(links) else 1, body[20:20 + incl], orig
        if blen < 12:
            break
        off += blen


def parse_ip(linktype, pkt):
    if linktype == 1:  # Ethernet
        et, p = struct.unpack(">H", pkt[12:14])[0], 14
        while et in (0x8100, 0x88A8):
            et, p = struct.unpack(">H", pkt[p + 2:p + 4])[0], p + 4
        ip = pkt[p:] if et in (0x0800, 0x86DD) else None
    elif linktype in (0, 108):  # BSD loopback / utun: 4-byte address family
        ip = pkt[4:]
    elif linktype in (12, 101, 228, 229):
        ip = pkt
    else:
        return None
    if not ip:
        return None
    v = ip[0] >> 4
    if v == 4:
        ihl = (ip[0] & 15) * 4
        proto, src, dst, payload = ip[9], ipaddress.ip_address(ip[12:16]), ipaddress.ip_address(ip[16:20]), ip[ihl:]
    elif v == 6:
        proto, src, dst, payload = ip[6], ipaddress.ip_address(ip[8:24]), ipaddress.ip_address(ip[24:40]), ip[40:]
    else:
        return None
    if proto == 17 and len(payload) >= 8:
        sp, dp = struct.unpack(">HH", payload[:4])
        return "udp", str(src), sp, str(dst), dp, payload[8:], None
    if proto == 6 and len(payload) >= 20:
        sp, dp = struct.unpack(">HH", payload[:4])
        flags = payload[13]
        return "tcp", str(src), sp, str(dst), dp, payload[(payload[12] >> 4) * 4:], flags
    return None


# ------------------------------------------------------------------ classifiers
def classify_udp(b):
    if not b:
        return ("empty", "")
    b0 = b[0]
    if b0 <= 3 and len(b) >= 20 and b[4:8] == b"\x21\x12\xa4\x42":
        t = struct.unpack(">H", b[:2])[0]
        info, off = [], 20
        while off + 4 <= len(b):
            at, ln = struct.unpack(">HH", b[off:off + 4])
            v = b[off + 4:off + 4 + ln]
            if at == 0x0006:
                info.append("USERNAME=" + v.decode("ascii", "replace").split(":")[0][:8] + ":…")
            elif at == 0x0025:
                info.append("USE-CANDIDATE（选定这条路径）")
            elif at == 0x0020 and len(v) >= 8 and v[1] == 1:
                port = struct.unpack(">H", v[2:4])[0] ^ 0x2112
                ip = ipaddress.ip_address(bytes(x ^ y for x, y in zip(v[4:8], b"\x21\x12\xa4\x42")))
                info.append(f"XOR-MAPPED-ADDRESS={ip}:{port}（对方看到的我的公网地址）")
            off += 4 + ln + ((4 - ln % 4) % 4)
        return ("stun", STUN_TYPES.get(t, f"STUN type 0x{t:04x}") + (" " + " ".join(info) if info else ""))
    if 20 <= b0 <= 63 and len(b) >= 13:
        ct, epoch = b0, struct.unpack(">H", b[3:5])[0]
        name = DTLS_CT.get(ct, f"DTLS ct={ct}")
        if ct == 22:
            hs = DTLS_HS.get(b[13], f"hs={b[13]}") if epoch == 0 and len(b) > 13 else "Finished(加密)"
            return ("dtls", f"DTLS Handshake {hs}")
        if ct == 23:
            return ("dc", "DTLS ApplicationData → SCTP → DataChannel 消息（加密）")
        return ("dtls", "DTLS " + name)
    if 128 <= b0 <= 191 and len(b) >= 8:
        b1 = b[1]
        if 192 <= b1 <= 223:
            return ("rtcp", "RTCP " + RTCP_PT.get(b1, str(b1)))
        if len(b) >= 12:
            pt, marker = b1 & 0x7F, b1 >> 7
            seq, ts, ssrc = struct.unpack(">HII", b[2:12])
            return ("rtp", (pt, marker, seq, ssrc))
    if 64 <= b0 <= 79:
        return ("turn", "TURN ChannelData")
    return ("other", f"first byte {b0}")


def tls_sni(b):
    """Return SNI from a TLS ClientHello, or None."""
    try:
        if len(b) < 43 or b[0] != 0x16 or b[5] != 0x01:
            return None
        p = 9 + 2 + 32
        p += 1 + b[p]
        p += 2 + struct.unpack(">H", b[p:p + 2])[0]
        p += 1 + b[p]
        end = p + 2 + struct.unpack(">H", b[p:p + 2])[0]
        p += 2
        while p + 4 <= end:
            et, ln = struct.unpack(">HH", b[p:p + 4])
            if et == 0:
                nl = struct.unpack(">H", b[p + 7:p + 9])[0]
                return b[p + 9:p + 9 + nl].decode("ascii", "replace")
            p += 4 + ln
    except (IndexError, struct.error):
        return None
    return None


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pcap")
    ap.add_argument("--local", help="本机 IP，多个用逗号分隔（默认自动推断：出现最多的地址；HTTPS 以 443 端口一侧为远端）")
    ap.add_argument("--events", type=int, default=30, help="每条 WebRTC 会话最多列出多少个握手事件")
    a = ap.parse_args()

    pkts = []
    for ts, lt, raw, orig in read_packets(a.pcap):
        p = parse_ip(lt, raw)
        if p:
            pkts.append((ts,) + p + (orig,))
    if not pkts:
        raise SystemExit("没有解析到 IP 包（检查抓包接口或过滤条件）")
    t0 = pkts[0][0]
    cnt = collections.Counter()
    for p in pkts:
        cnt[p[2]] += 1
        cnt[p[4]] += 1
    locals_ = set(a.local.split(",")) if a.local else {cnt.most_common(1)[0][0]}
    local = ", ".join(sorted(locals_))
    clock = lambda t: dt.datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]

    flows = collections.OrderedDict()
    for ts, proto, src, sp, dst, dp, payload, flags, orig in pkts:
        web = proto == "tcp" and (dp in (443, 80) or sp in (443, 80))
        out = (dp in (443, 80)) if web else src in locals_
        lp, rip, rp = (sp, dst, dp) if out else (dp, src, sp)
        key = (proto, lp, rip, rp)
        f = flows.setdefault(key, {"n": [0, 0], "bytes": [0, 0], "kinds": collections.Counter(), "events": [], "first": ts,
                                   "last": ts, "rtp": {}, "dc": [], "sni": None})
        d = 0 if out else 1
        f["n"][d] += 1
        f["bytes"][d] += orig
        f["last"] = ts
        if proto == "udp":
            kind, info = classify_udp(payload)
            f["kinds"][kind] += 1
            if kind in ("stun", "dtls", "rtcp", "turn") and (kind != "rtcp" or f["kinds"]["rtcp"] <= 3) and len(f["events"]) < a.events:
                f["events"].append((ts, out, info))
            elif kind == "rtp":
                pt, marker, seq, ssrc = info
                s = f["rtp"].setdefault((out, ssrc), {"pt": pt, "n": 0, "bytes": 0, "frames": 0, "first": ts, "last": ts})
                s["n"] += 1
                s["bytes"] += orig
                s["frames"] += marker
                s["last"] = ts
            elif kind == "dc":
                f["dc"].append((ts, out, orig))
        else:
            sni = tls_sni(payload)
            if sni:
                f["sni"] = sni
                f["events"].append((ts, out, f"TLS ClientHello → SNI = {sni}"))
            f["kinds"]["tcp"] += 1

    span = pkts[-1][0] - t0
    print(f"抓包文件：{a.pcap}")
    print(f"时间：{clock(t0)} → {clock(pkts[-1][0])}（{span:.1f} 秒），{len(pkts)} 个 IP 包，本机地址 {local}")
    print("箭头：→ 本机发往远端（上行），← 远端发往本机（下行）\n")

    print("== 1. 会话一览（按字节数排序）")
    rows = sorted(flows.items(), key=lambda kv: -sum(kv[1]["bytes"]))
    for (proto, lp, rip, rp), f in rows[:15]:
        k = f["kinds"]
        if proto == "udp" and (k["stun"] or k["dtls"] or k["rtp"] or k["dc"]):
            what = "WebRTC：" + "、".join(f"{n}×{c}" for n, c in [("STUN", k["stun"]), ("DTLS", k["dtls"]), ("RTP", k["rtp"]), ("RTCP", k["rtcp"]), ("DataChannel", k["dc"])] if c)
        elif proto == "tcp":
            what = f"TCP/TLS {f['sni'] or '(本次抓包没看到 ClientHello)'}"
        else:
            what = "其他 UDP：" + ", ".join(f"{n}={c}" for n, c in k.items())
        print(f"  {proto} :{lp} ⇄ {rip}:{rp}   → {f['bytes'][0]/1024:8.1f} KB  ← {f['bytes'][1]/1024:8.1f} KB   {what}")

    for (proto, lp, rip, rp), f in rows:
        k = f["kinds"]
        if proto != "udp" or not (k["stun"] or k["dtls"] or k["rtp"]):
            continue
        print(f"\n== 2. WebRTC 会话 :{lp} ⇄ {rip}:{rp}")
        print("   握手与控制事件（STUN 打洞 → DTLS 握手 → 加密媒体/数据）：")
        for ts, out, info in f["events"]:
            print(f"   {clock(ts)}  +{(ts - f['first'])*1000:7.0f} ms  {'→' if out else '←'} {info}")
        if f["rtp"]:
            print("   RTP 媒体流（SRTP：包头可读，内容加密）：")
            for (out, ssrc), s in sorted(f["rtp"].items(), key=lambda kv: -kv[1]["bytes"]):
                dur = max(s["last"] - s["first"], 0.001)
                pps, kbps = s["n"] / dur, s["bytes"] * 8 / dur / 1000
                guess = "音频（Opus，约 50 包/秒）" if 40 <= pps <= 60 and kbps < 120 else ("视频（每帧以 marker 位结束）" if s["frames"] else "媒体")
                fps = f"，约 {s['frames']/dur:.1f} 帧/秒" if s["frames"] and guess.startswith("视频") else ""
                print(f"     {'→' if out else '←'} SSRC {ssrc:08x}  PT={s['pt']:<3}  {s['n']:6} 包  {pps:6.1f} 包/秒  {kbps:7.1f} kbps{fps}  → {guess}")
        if f["dc"]:
            up = [x for x in f["dc"] if x[1]]
            dn = [x for x in f["dc"] if not x[1]]
            print(f"   DataChannel（JSON 事件，经 SCTP/DTLS 加密）：→ {len(up)} 个包 {sum(x[2] for x in up)/1024:.1f} KB，← {len(dn)} 个包 {sum(x[2] for x in dn)/1024:.1f} KB")
            per = collections.defaultdict(lambda: [0, 0, 0, 0])
            for ts, out, n in f["dc"]:
                b = per[int(ts)]
                b[0 if out else 2] += 1
                b[1 if out else 3] += n
            busy = sorted(per.items(), key=lambda kv: -(kv[1][2] * 4 + kv[1][0]))[:12]
            print("   最活跃的秒（下行多通常是服务端下发 computer.commands，上行多通常是 command.results / 文本）：")
            for sec, (nu, bu, nd, bd) in sorted(busy):
                print(f"     {clock(sec)[:8]}  → {nu:3} 包 {bu:6} B   ← {nd:3} 包 {bd:6} B")
    tls = [(f["first"], rip, rp, f["sni"]) for (proto, lp, rip, rp), f in flows.items() if proto == "tcp" and f["sni"]]
    if tls:
        print("\n== 3. HTTPS 连接（TLS SNI 是明文，能看出连的是哪个域名）")
        for ts, rip, rp, sni in sorted(tls):
            print(f"   {clock(ts)}  → {rip}:{rp}  SNI={sni}")


if __name__ == "__main__":
    main()

