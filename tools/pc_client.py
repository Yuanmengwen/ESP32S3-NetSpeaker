#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NetSpeaker 电脑端测试客户端（零依赖，仅用 Python 标准库）

用法示例：
    # 1) 推 440Hz 测试音 8 秒，同时接收板子上行流存到 uplink.wav
    python pc_client.py --board 192.168.1.23 --recv uplink.wav

    # 2) 推一段 16kHz/16bit/mono 的 wav 文件
    python pc_client.py --board 192.168.1.23 --wav test.wav --recv uplink.wav

    # 3) 只收不推（用静音帧保活）
    python pc_client.py --board 192.168.1.23 --mode silence --duration 10 --recv uplink.wav
"""
import argparse
import math
import socket
import struct
import sys
import time
import wave

PORT = 5005
RATE = 16000
FRAME = 320            # 20ms
PERIOD = FRAME / RATE  # 0.02s
BYTES_PER_FRAME = FRAME * 2


def tone_frame(i):
    """第 i 帧的 440Hz 正弦（16bit LE）"""
    out = bytearray(BYTES_PER_FRAME)
    for n in range(FRAME):
        t = (i * FRAME + n) / RATE
        v = int(8000 * math.sin(2 * math.pi * 440 * t))
        struct.pack_into("<h", out, n * 2, v)
    return bytes(out)


def rms(pcm):
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    vals = struct.unpack("<%dh" % n, pcm)
    return math.sqrt(sum(v * v for v in vals) / n)


def main():
    ap = argparse.ArgumentParser(description="NetSpeaker PC test client")
    ap.add_argument("--board", default="255.255.255.255", help="板子 IP（默认局域网广播）")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--mode", choices=["tone", "wav", "silence"], default="tone",
                    help="下行播放内容：测试音 / wav 文件 / 静音保活（默认 tone）")
    ap.add_argument("--wav", help="--mode wav 时的输入 wav 路径（需 16kHz/16bit/mono）")
    ap.add_argument("--recv", help="把板子上行（麦克风）存到该 wav 文件")
    ap.add_argument("--duration", type=float, default=8.0, help="运行秒数（默认 8）")
    args = ap.parse_args()

    if args.mode == "wav":
        if not args.wav:
            sys.exit("--mode wav 需要同时给 --wav 文件")
        with wave.open(args.wav, "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
                sys.exit("wav 必须是 16kHz / 16bit / 单声道，当前：%dch %dbit %dHz"
                         % (w.getnchannels(), w.getsampwidth() * 8, w.getframerate()))
            src = w.readframes(w.getnframes())
        frames = [src[i:i + BYTES_PER_FRAME].ljust(BYTES_PER_FRAME, b"\x00")
                  for i in range(0, len(src), BYTES_PER_FRAME)]

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", 0))
    sock.setblocking(False)
    dst = (socket.gethostbyname(args.board) if args.board != "255.255.255.255" else args.board, args.port)

    recv_frames = []
    tx_count = rx_count = 0
    t0 = time.time()
    idx = 0
    next_t = t0
    print("[PC] 向 %s:%d 推送，时长 %.1fs ..." % (dst[0], dst[1], args.duration))

    while time.time() - t0 < args.duration:
        # ---- 下行：发一帧（20ms 节拍）----
        if args.mode == "tone":
            pkt = tone_frame(idx)
        elif args.mode == "wav":
            pkt = frames[idx % len(frames)] if frames else b"\x00" * BYTES_PER_FRAME
        else:
            pkt = b"\x00" * BYTES_PER_FRAME
        try:
            sock.sendto(pkt, dst)
            tx_count += 1
        except OSError as e:
            if tx_count == 0:
                print("[PC] 发送失败：%s" % e)
        idx += 1

        # ---- 上行：收板子回传的麦克风帧 ----
        while True:
            try:
                data, addr = sock.recvfrom(4096)
            except BlockingIOError:
                break
            except OSError:
                break
            if addr[1] != args.port:      # 只收来自板子 5005 的回包
                continue
            rx_count += 1
            if args.recv:
                recv_frames.append(data)
            if rx_count <= 3 or rx_count % 50 == 0:
                print("[PC] 收到上行 #%d  %d 字节  来源 %s:%d  RMS=%.0f"
                      % (rx_count, len(data), addr[0], addr[1], rms(data)))

        next_t += PERIOD
        sleep = next_t - time.time()
        if sleep > 0:
            time.sleep(sleep)
        else:
            next_t = time.time()   # 落后太多就重新对齐，不堆积

    sock.close()
    print("[PC] 结束：发送 %d 帧，收到上行 %d 帧（%.1f 秒音频）"
          % (tx_count, rx_count, rx_count * PERIOD))

    if args.recv:
        with wave.open(args.recv, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(b"".join(recv_frames))
        print("[PC] 上行已保存：%s" % args.recv)


if __name__ == "__main__":
    main()
