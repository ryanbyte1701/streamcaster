"""SMPTE ST 2022-2 RTP sender / receiver shim (standalone script, no package imports).

  wrap:    127.0.0.1:<listen> raw MPEG-TS  ->  RTP/MPEG-TS to <dest>:<port>   (all RTP outputs)
  unwrap:  <group>:<port> RTP/MPEG-TS      ->  raw MPEG-TS to 127.0.0.1:<dest-port>

What `wrap` guarantees (ST 2022-2 §6, RFC 2250 / RFC 3550):
  * V=2, P=0, X=0, CC=0, M=0, PT=33 (MP2T), sequence +1 per datagram, constant random SSRC
  * 90 kHz timestamp = sending time of the datagram (RFC 2250)
  * each datagram carries exactly N whole 188-byte TS packets, N in {1, 4, 7} — input is
    re-aligned on the 0x47 sync byte, so odd source datagram sizes are repacketized
  * IP Don't-Fragment set (IP_PMTUDISC_DO); 7 x 188 + 12 + 8 + 20 = 1356-byte IP packets < 1500 MTU
  * configurable DSCP (ToS byte) and TTL
The TS bytes themselves are never modified (no remux), so the TS bit rate/CBR-ness is preserved.
One JSON stats line per second on stdout.
"""
import argparse
import json
import os
import socket
import struct
import sys
import time

IP_MTU_DISCOVER = getattr(socket, "IP_MTU_DISCOVER", 10)
IP_PMTUDISC_DO = getattr(socket, "IP_PMTUDISC_DO", 2)


def sender(dest: str, port: int, ttl: int, iface: str, dscp: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    try:
        s.setsockopt(socket.IPPROTO_IP, IP_MTU_DISCOVER, IP_PMTUDISC_DO)   # DF bit, never fragment
    except OSError:
        pass
    s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, (dscp & 0x3F) << 2)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, ttl)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)          # local analyzer can listen
    if iface:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
    s.connect((dest, port))
    return s


def receiver(group: str, port: int, iface: str) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
    if group and socket.inet_aton(group)[0] >> 4 == 14:      # 224.0.0.0/4
        s.bind((group, port))
        mreq = socket.inet_aton(group) + socket.inet_aton(iface or "0.0.0.0")
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    else:
        s.bind((group or "0.0.0.0", port))
    s.settimeout(1.0)
    return s


def rtp_payload(d: bytes):
    """Return (seq, payload) for an RTP packet, or (None, d) if it isn't RTP."""
    if len(d) < 12 or d[0] >> 6 != 2 or d[0] == 0x47:
        return None, d
    off = 12 + 4 * (d[0] & 0x0F)
    if d[0] & 0x10 and len(d) >= off + 4:                     # header extension
        off += 4 + 4 * struct.unpack(">H", d[off + 2:off + 4])[0]
    if d[0] & 0x20:                                           # padding
        d = d[:len(d) - d[-1]]
    return struct.unpack(">H", d[2:4])[0], d[off:]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("wrap", "unwrap"), required=True)
    ap.add_argument("--listen", type=int, help="wrap: loopback port receiving raw TS")
    ap.add_argument("--dest", help="wrap: destination address")
    ap.add_argument("--port", type=int, help="wrap: destination port / unwrap: group port")
    ap.add_argument("--ttl", type=int, default=64)
    ap.add_argument("--dscp", type=int, default=0)
    ap.add_argument("--packets", type=int, default=7, choices=(1, 4, 7), help="TS packets per datagram")
    ap.add_argument("--iface", default="")
    ap.add_argument("--group", default="", help="unwrap: multicast group (or unicast bind address)")
    ap.add_argument("--dest-port", type=int, help="unwrap: loopback port to deliver raw TS to")
    a = ap.parse_args()

    stats = {"mode": a.mode, "packets": 0, "bytes": 0, "seq_gaps": 0, "non_rtp": 0, "resync": 0}
    last_report = time.monotonic()
    if a.mode == "wrap":
        rx = receiver("127.0.0.1", a.listen, "")
        tx = sender(a.dest, a.port, a.ttl, a.iface, a.dscp)
        ssrc = struct.unpack(">I", os.urandom(4))[0]
        seq = struct.unpack(">H", os.urandom(2))[0]
        t0 = time.monotonic()
        chunk = 188 * a.packets
        buf = b""
    else:
        rx = receiver(a.group, a.port, a.iface)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.connect(("127.0.0.1", a.dest_port))
        expect = None

    while True:
        try:
            d = rx.recv(65536)
        except socket.timeout:
            d = None
        if d:
            stats["bytes"] += len(d)
            if a.mode == "wrap":
                buf += d
                # keep alignment on the 0x47 sync byte (repacketize odd-sized input)
                if buf[0] != 0x47:
                    i = buf.find(b"\x47")
                    while i >= 0 and i + 188 < len(buf) and buf[i + 188] != 0x47:
                        i = buf.find(b"\x47", i + 1)
                    stats["resync"] += 1
                    buf = buf[i:] if i >= 0 else b""
                while len(buf) >= chunk:
                    payload, buf = buf[:chunk], buf[chunk:]
                    ts90 = int((time.monotonic() - t0) * 90000) & 0xFFFFFFFF
                    try:
                        tx.send(struct.pack(">BBHII", 0x80, 33, seq, ts90, ssrc) + payload)
                    except OSError:
                        pass
                    seq = (seq + 1) & 0xFFFF
                    stats["packets"] += 1
            else:
                s, payload = rtp_payload(d)
                if s is None:
                    stats["non_rtp"] += 1         # plain TS on an "RTP" group: pass it through
                else:
                    if expect is not None and s != expect:
                        stats["seq_gaps"] += 1
                    expect = (s + 1) & 0xFFFF
                try:
                    tx.send(payload)
                except OSError:
                    pass
                stats["packets"] += 1
        now = time.monotonic()
        if now - last_report >= 1:
            sys.stdout.write(json.dumps({**stats, "rtpwrap": True}) + "\n")
            sys.stdout.flush()
            stats.update(packets=0, bytes=0, seq_gaps=0, non_rtp=0, resync=0)
            last_report = now


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
