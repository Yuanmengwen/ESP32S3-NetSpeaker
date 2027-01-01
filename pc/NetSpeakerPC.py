#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NetSpeakerPC —— 网络音响电脑端软件

配套硬件固件: NetSpeaker (Arduino, ESP32-S3, UDP 5005 双向 16k/16bit/mono PCM)

功能:
  1) 网络扬声器: WASAPI 环回抓取电脑正在播放的声音 -> 16k/16bit/mono PCM -> UDP 5005 -> 板子喇叭
  2) 网络麦克风: 接收板子麦克风回传的 PCM -> 回放到指定输出设备 / 保存 wav
     - 回放设备选虚拟声卡(如 VB-CABLE 的 CABLE Input)时，系统里会出现对应的录音设备，
       微信/腾讯会议/OBS 等即可把它当"网络麦克风"使用
     - 回放设备不选则只统计/保存文件，不占扬声器（避免把板子麦克风的声音又放回板子）

依赖: soundcard, numpy；界面用标准库 tkinter
用法:
  GUI:    python NetSpeakerPC.py
  无界面: python NetSpeakerPC.py --no-gui --board 192.168.10.4 --duration 60 --recv uplink.wav
  列设备: python NetSpeakerPC.py --list
"""
import argparse
import json
import os
import queue
import socket
import sys
import threading
import time
import wave

try:
    import soundcard as sc
    import numpy as np
    _IMPORT_ERR = None
except Exception as _e:  # 缺少依赖时由界面弹窗提示
    sc = None
    np = None
    _IMPORT_ERR = _e

# ---------------- 协议常量 ----------------
RATES = (8000, 16000, 24000, 32000, 48000)
PERIODS_MS = (10, 20, 40)
DEFAULT_DOWN_RATE = 16000        # 电脑 -> 音响（喇叭播放）
DEFAULT_DOWN_PERIOD_MS = 20
DEFAULT_UP_RATE = 16000          # 音响麦克风 -> 电脑
DEFAULT_UP_PERIOD_MS = 20
UDP_PORT = 5005
UDP_CHUNK = 1200                 # 单个 UDP 包上限（板子 WiFiUDP 读缓冲 1460；大帧分块）
UP_HDR_MAGIC = 0xB1              # 上行块头：B1 <块序号> <总块数> <保留>
UP_HDR_LEN = 4
UP_CHUNK_PAYLOAD = UDP_CHUNK - UP_HDR_LEN
CTRL_MAGIC = b"\xaa\x55"         # 8 字节控制包：magic + 下行率档 + 下行帧档 + 上行率档 + 上行帧档 + 00 00
AUDIO_BUF_SEC = 0.20             # soundcard 采集/回放设备缓冲固定 200ms，与网络帧长无关（太小会卡顿/爆音）


def frame_of(rate, period_ms):
    return rate * period_ms // 1000


def bytes_of(rate, period_ms):
    return frame_of(rate, period_ms) * 2


def kbps_of(rate):
    return rate * 16 / 1000.0


_LOG_FP = None


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


CONFIG_PATH = os.path.join(app_dir(), "NetSpeakerPC.json")


def log(*parts):
    msg = " ".join(str(p) for p in parts)
    fp = _LOG_FP
    if fp is not None:
        try:
            fp.write(time.strftime("[%H:%M:%S] ") + msg + "\n")
            fp.flush()
        except Exception:
            pass
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
        except Exception:
            pass


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("保存配置失败:", e)


def short_name(name, n=30):
    return name if len(name) <= n else name[: n - 1] + "…"


def com_init_thread():
    """soundcard 只在模块导入线程初始化 COM，工作线程里必须自己 CoInitializeEx。"""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        except Exception:
            pass


_TIMER_RES_SET = False


def win_high_res_timer():
    """把 Windows 定时器精度提到 1ms：soundcard 的 play() 用 time.sleep(0.001) 等设备缓冲，
    默认 15.6ms 粒度会让 10/20ms 帧的回放跟不上生产速度（缓冲溢出→卡顿/爆音）。"""
    global _TIMER_RES_SET
    if _TIMER_RES_SET or sys.platform != "win32":
        return
    _TIMER_RES_SET = True
    try:
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


# ---------------- 音频引擎 ----------------
class Engine:
    """一个 UDP socket 同时收发；TX 线程抓系统声音并发送，RX 线程收板子麦克风，
    独立回放线程从抖动缓冲稳定喂声卡；上下行规格各自独立可调。"""

    def __init__(self):
        self.running = False
        self.board_ip = ""
        # 可在运行时被 GUI / 命令行修改（简单属性，读写原子）
        self.tx_enabled = True        # True: 发采集到的系统声音；False: 发静音保活
        self.rx_enabled = True        # True: 处理收到的麦克风帧（回放/存盘）；False: 只统计
        self.capture_name = ""        # "" = 系统默认输出；否则按名字（完全匹配>包含匹配）选输出设备做环回
        self.mic_out_name = ""        # "" = 不回放；否则回放到该输出设备
        self.recv_path = ""           # "" = 不存盘；否则写 wav
        # ---- 下行规格：电脑 -> 音响喇叭 ----
        self.down_rate = DEFAULT_DOWN_RATE
        self.down_period_ms = DEFAULT_DOWN_PERIOD_MS
        self.down_frame = frame_of(self.down_rate, self.down_period_ms)
        self.down_frame_bytes = self.down_frame * 2
        self.down_period = self.down_period_ms / 1000.0
        self.down_seq = 0
        # ---- 上行规格：音响麦克风 -> 电脑 ----
        self.up_rate = DEFAULT_UP_RATE
        self.up_period_ms = DEFAULT_UP_PERIOD_MS
        self.up_frame = frame_of(self.up_rate, self.up_period_ms)
        self.up_frame_bytes = self.up_frame * 2
        self.up_period = self.up_period_ms / 1000.0
        self.up_seq = 0
        # 回放抖动缓冲（预缓冲 80ms，避免网络抖动造成断音/爆音）
        self.play_prebuffer_frames = self._prebuffer_frames(self.up_period)
        self._jbuf = bytearray()
        self._jbuf_lock = threading.Lock()
        # 统计
        self.tx_frames = 0
        self.rx_frames = 0
        self.tx_bytes = 0
        self.rx_bytes = 0
        self.tx_ok = False
        self.rx_ok = False
        self.micout_ok = False
        self.mic_underruns = 0        # 回放欠载次数（缓冲被抽空补零）
        self.mic_drops = 0            # 缓冲溢出丢弃的帧数
        self.mic_bad_frames = 0       # 分块缺失/乱序被丢弃的帧数
        self.last_error = ""
        self._sock = None
        self._wav = None
        self._wav_path = None
        self._wav_rate = 0
        self._tx_t = None
        self._rx_t = None
        self._play_t = None

    @staticmethod
    def _prebuffer_frames(period):
        """预缓冲约 80ms 的数据，至少 2 帧。"""
        return max(2, int(round(0.08 / period)))

    # ---- 设备选择 ----
    @staticmethod
    def find_speaker(name):
        speakers = sc.all_speakers()
        if not name:
            return sc.default_speaker()
        for s in speakers:
            if s.name == name:
                return s
        low = name.lower()
        for s in speakers:
            if low in s.name.lower():
                return s
        raise RuntimeError("找不到输出设备: %s" % name)

    # ---- 音频规格控制 ----
    def _send_ctrl(self):
        """向板子发 8 字节控制包：下行率/帧 + 上行率/帧 分别通知。"""
        sock = self._sock
        if sock is None:
            return
        pkt = CTRL_MAGIC + bytes((
            RATES.index(self.down_rate), PERIODS_MS.index(self.down_period_ms),
            RATES.index(self.up_rate), PERIODS_MS.index(self.up_period_ms),
            0, 0,
        ))
        try:
            sock.send(pkt)
        except Exception as e:
            log("[规格] 控制包发送失败:", e)

    def _close_wav(self):
        try:
            if self._wav is not None:
                self._wav.close()
        except Exception:
            pass
        self._wav = None
        self._wav_path = None
        self._wav_rate = 0

    def _sync_wav(self, rate):
        """在 RX 线程里按当前路径/上行采样率打开或重开 wav。"""
        want = self.recv_path
        if not want:
            if self._wav is not None:
                self._close_wav()
            return
        if self._wav is not None and self._wav_path == want and self._wav_rate == rate:
            return
        self._close_wav()
        try:
            w = wave.open(want, "wb")
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            self._wav = w
            self._wav_path = want
            self._wav_rate = rate
        except Exception as e:
            self.last_error = "wav 打开失败: %s" % e
            log("[RX]", self.last_error)

    def set_down(self, rate, period_ms):
        """切换下行（电脑→音响）采样率/帧时长；板子同步，不用重烧固件。"""
        if rate not in RATES or period_ms not in PERIODS_MS:
            raise ValueError("不支持的下行规格: %s / %s" % (rate, period_ms))
        if rate == self.down_rate and period_ms == self.down_period_ms:
            return
        self.down_rate = rate
        self.down_period_ms = period_ms
        self.down_frame = frame_of(rate, period_ms)
        self.down_frame_bytes = self.down_frame * 2
        self.down_period = period_ms / 1000.0
        self.down_seq += 1
        log("[规格] 下行(电脑→音响) -> %dHz %dms | %d 采样/%d 字节每帧 | %.0f kbps"
            % (rate, period_ms, self.down_frame, self.down_frame_bytes, kbps_of(rate)))
        if self.running:
            self._send_ctrl()

    def set_up(self, rate, period_ms):
        """切换上行（麦克风→电脑）采样率/帧时长；板子同步，不用重烧固件。"""
        if rate not in RATES or period_ms not in PERIODS_MS:
            raise ValueError("不支持的上行规格: %s / %s" % (rate, period_ms))
        if rate == self.up_rate and period_ms == self.up_period_ms:
            return
        self.up_rate = rate
        self.up_period_ms = period_ms
        self.up_frame = frame_of(rate, period_ms)
        self.up_frame_bytes = self.up_frame * 2
        self.up_period = period_ms / 1000.0
        self.play_prebuffer_frames = self._prebuffer_frames(self.up_period)
        self.up_seq += 1
        log("[规格] 上行(麦克风→电脑) -> %dHz %dms | %d 采样/%d 字节每帧 | %.0f kbps"
            % (rate, period_ms, self.up_frame, self.up_frame_bytes, kbps_of(rate)))
        if self.running:
            self._send_ctrl()

    # ---- 抖动缓冲 ----
    def _jbuf_reset(self):
        with self._jbuf_lock:
            self._jbuf = bytearray()

    def _jbuf_push(self, data):
        fb = self.up_frame_bytes
        max_bytes = max(fb * 6, int(self.up_rate * 2 * 0.40))   # 最多缓存约 400ms
        with self._jbuf_lock:
            self._jbuf += data
            excess = len(self._jbuf) - max_bytes
            if excess > 0:
                drop = ((excess + fb - 1) // fb) * fb          # 丢最旧的整帧
                drop = min(drop, len(self._jbuf))
                del self._jbuf[:drop]
                self.mic_drops += drop // fb if fb else 0

    # ---- 启停 ----
    def start(self, board_ip):
        if self.running:
            return
        self.board_ip = board_ip
        self.tx_frames = self.rx_frames = self.tx_bytes = self.rx_bytes = 0
        self.tx_ok = self.rx_ok = self.micout_ok = False
        self.mic_underruns = self.mic_drops = self.mic_bad_frames = 0
        self.last_error = ""
        self._jbuf_reset()
        win_high_res_timer()

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.bind(("", 0))
        sock.connect((board_ip, UDP_PORT))  # 只收发该板子；同时让 Windows 防火墙把回包视为已放行
        self._sock = sock

        self.running = True
        self._tx_t = threading.Thread(target=self._tx_loop, name="tx", daemon=True)
        self._rx_t = threading.Thread(target=self._rx_loop, name="rx", daemon=True)
        self._play_t = threading.Thread(target=self._play_loop, name="play", daemon=True)
        self._tx_t.start()
        self._rx_t.start()
        self._play_t.start()

    def stop(self):
        if not self.running:
            return
        self.running = False
        for t in (self._tx_t, self._rx_t, self._play_t):
            if t is not None:
                t.join(timeout=2.0)
        try:
            if self._sock is not None:
                self._sock.close()
        except Exception:
            pass
        self._sock = None
        self._close_wav()
        self._jbuf_reset()
        self.tx_ok = self.rx_ok = self.micout_ok = False

    # ---- TX: 电脑声音 -> 板子 ----
    def _tx_loop(self):
        com_init_thread()
        sock = self._sock
        while self.running:
            cur_seq = self.down_seq
            rate = self.down_rate
            frame, frame_bytes, period = self.down_frame, self.down_frame_bytes, self.down_period
            silence = b"\x00" * frame_bytes
            self._send_ctrl()   # 每次重建采集都同步规格（含板子重启后）
            cur_capture = self.capture_name
            rec = None
            try:
                spk = self.find_speaker(cur_capture)
                mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
                capture_rate = rate
                cap_n = frame
                buf_n = max(frame, int(rate * AUDIO_BUF_SEC))
                try:
                    rec = mic.recorder(samplerate=rate, channels=1, blocksize=buf_n)
                    rec.__enter__()
                except Exception:
                    # 设备不支持目标采样率：按 48k 采集同一时长后线性重采样到目标采样率
                    capture_rate = 48000
                    cap_n = max(1, 48000 * self.down_period_ms // 1000)
                    rec = mic.recorder(samplerate=48000, channels=2,
                                       blocksize=int(48000 * AUDIO_BUF_SEC))
                    rec.__enter__()
                self.tx_ok = True
                while self.running and self.capture_name == cur_capture and self.down_seq == cur_seq:
                    if capture_rate == rate:
                        data = rec.record(numframes=frame)
                        mono = data[:, 0] if data.ndim > 1 else data
                        if len(mono) < frame:
                            mono = np.pad(mono, (0, frame - len(mono)))
                        mono = mono[:frame]
                    else:
                        data = rec.record(numframes=cap_n)
                        mono = data[:, 0] if data.ndim > 1 else data
                        if len(mono) < 2:
                            mono = np.zeros(frame, dtype=np.float32)
                        else:
                            mono = np.interp(np.linspace(0, len(mono) - 1, frame),
                                             np.arange(len(mono)), mono).astype(np.float32)
                    if self.tx_enabled:
                        pcm = np.clip(mono * 32767.0, -32768, 32767).astype("<i2").tobytes()
                        if len(pcm) < frame_bytes:
                            pcm += b"\x00" * (frame_bytes - len(pcm))
                    else:
                        pcm = silence
                    for i in range(0, len(pcm), UDP_CHUNK):   # 大帧拆块，避免超出板子 WiFiUDP 单包上限
                        sock.send(pcm[i:i + UDP_CHUNK])
                    self.tx_frames += 1
                    self.tx_bytes += len(pcm)
            except Exception as e:
                self.tx_ok = False
                self.last_error = "采集失败: %s" % e
                log("[TX]", self.last_error)
                # 约 1 秒静音保活，维持与板子的联系
                for _ in range(max(1, int(round(1.0 / period)))):
                    if not self.running or self.down_seq != cur_seq:
                        break
                    try:
                        for i in range(0, len(silence), UDP_CHUNK):
                            sock.send(silence[i:i + UDP_CHUNK])
                        self.tx_frames += 1
                        self.tx_bytes += frame_bytes
                    except Exception:
                        break
                    time.sleep(period)
            finally:
                if rec is not None:
                    try:
                        rec.__exit__(None, None, None)
                    except Exception:
                        pass

    # ---- RX: 板子麦克风 -> 分块重组 -> wav + 抖动缓冲（回放由独立线程负责） ----
    def _rx_loop(self):
        com_init_thread()
        sock = self._sock
        upbuf = bytearray()
        want_idx = 0
        expect_cnt = 0
        cur_seq = -1
        while self.running:
            if self.up_seq != cur_seq:
                cur_seq = self.up_seq
                upbuf = bytearray()
                want_idx = 0
                expect_cnt = 0
                self._jbuf_reset()
            self._sync_wav(self.up_rate)
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if addr[0] != self.board_ip or addr[1] != UDP_PORT:
                continue
            if len(data) == 8 and data[:2] == CTRL_MAGIC:   # 控制包
                continue
            if len(data) < UP_HDR_LEN or data[0] != UP_HDR_MAGIC:
                continue
            idx = data[1]
            cnt = data[2]
            payload = data[UP_HDR_LEN:]
            if cnt == 0:
                continue
            if idx == 0:
                upbuf = bytearray(payload)
                want_idx = 1
                expect_cnt = cnt
            elif idx == want_idx and cnt == expect_cnt:
                upbuf += payload
                want_idx += 1
            else:
                # 丢块/乱序：整帧作废，等下一个块 0 重新对齐（避免字节错位变噪声）
                upbuf = bytearray()
                want_idx = 0
                expect_cnt = 0
                self.mic_bad_frames += 1
                continue
            if want_idx >= expect_cnt:
                fdata = bytes(upbuf)
                upbuf = bytearray()
                want_idx = 0
                expect_cnt = 0
                self.rx_bytes += len(fdata)
                self.rx_frames += 1
                self.rx_ok = True
                if not self.rx_enabled:
                    continue
                if self._wav is not None:
                    try:
                        self._wav.writeframes(fdata)
                    except Exception:
                        pass
                self._jbuf_push(fdata)

    # ---- 回放：从抖动缓冲按节拍喂声卡，欠载补静音，溢出丢旧帧 ----
    def _play_loop(self):
        com_init_thread()
        player = None
        player_name = None
        player_seq = -1
        started = False
        while self.running:
            seq = self.up_seq
            rate, frame, fb, period = self.up_rate, self.up_frame, self.up_frame_bytes, self.up_period
            want = self.mic_out_name
            if want != player_name or seq != player_seq:
                if player is not None:
                    try:
                        player.__exit__(None, None, None)
                    except Exception:
                        pass
                    player = None
                player_name = None
                player_seq = -1
                self.micout_ok = False
                self._jbuf_reset()
                started = False
                if want:
                    try:
                        spk = self.find_speaker(want)
                        # 设备缓冲固定 200ms（与网络帧长无关）：缓冲太小时 WASAPI 会频繁欠载导致顿挫
                        buf_n = max(frame, int(rate * AUDIO_BUF_SEC))
                        player = spk.player(samplerate=rate, channels=1, blocksize=buf_n)
                        player.__enter__()
                        player_name = want
                        player_seq = seq
                        self.micout_ok = True
                        log("[RX] 回放设备: %s (%dHz, 帧 %d 采样, 设备缓冲 %dms)"
                            % (spk.name, rate, frame, int(buf_n * 1000 / rate)))
                    except Exception as e:
                        self.last_error = "回放设备打开失败: %s" % e
                        log("[RX]", self.last_error)
                        time.sleep(0.5)
                        continue
            if player is None:
                time.sleep(0.05)
                continue
            if not self.running or self.up_seq != seq or self.mic_out_name != want:
                continue
            if not started:
                # 预缓冲：先攒够若干帧再开声，抹平 WiFi 抖动
                with self._jbuf_lock:
                    have = len(self._jbuf)
                if have < self.play_prebuffer_frames * fb:
                    time.sleep(0.005)
                    continue
                started = True
            with self._jbuf_lock:
                if len(self._jbuf) >= fb:
                    chunk = bytes(self._jbuf[:fb])
                    del self._jbuf[:fb]
                else:
                    chunk = bytes(self._jbuf)
                    self._jbuf = bytearray()
            if len(chunk) < fb:
                self.mic_underruns += 1
                started = False            # 欠载后重新预缓冲，避免连续碎音
                chunk += b"\x00" * (fb - len(chunk))
            try:
                pcm = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768.0
                player.play(pcm)
            except Exception as e:
                self.last_error = "回放失败: %s" % e
                self.micout_ok = False
                time.sleep(0.05)
        if player is not None:
            try:
                player.__exit__(None, None, None)
            except Exception:
                pass


# ---------------- 设备列表 ----------------
def list_devices():
    lines = []
    try:
        d = sc.default_speaker()
        lines.append("默认输出: %s" % d.name)
    except Exception as e:
        lines.append("默认输出: 获取失败 %s" % e)
    lines.append("输出设备(可做环回采集 / 麦克风回放目标):")
    try:
        for s in sc.all_speakers():
            lines.append("  - %s (%dch)" % (s.name, s.channels))
    except Exception as e:
        lines.append("  (失败: %s)" % e)
    lines.append("输入设备:")
    try:
        for m in sc.all_microphones(include_loopback=True):
            lines.append("  - %s%s" % (m.name, " [loopback]" if m.isloopback else ""))
    except Exception as e:
        lines.append("  (失败: %s)" % e)
    return lines


# ---------------- 无界面模式 ----------------
def run_headless(args):
    eng = Engine()
    eng.tx_enabled = not args.no_tx
    eng.rx_enabled = not args.no_rx
    eng.capture_name = args.capture or ""
    eng.mic_out_name = args.mic_out or ""
    eng.recv_path = args.recv or ""
    try:
        # 兼容旧参数 --rate/--period：未显式指定单方向参数时，作用于上下行两边
        d_rate = args.down_rate if args.down_rate is not None else (args.rate if args.rate is not None else eng.down_rate)
        d_period = args.down_period if args.down_period is not None else (args.period if args.period is not None else eng.down_period_ms)
        u_rate = args.up_rate if args.up_rate is not None else (args.rate if args.rate is not None else eng.up_rate)
        u_period = args.up_period if args.up_period is not None else (args.period if args.period is not None else eng.up_period_ms)
        eng.set_down(d_rate, d_period)
        eng.set_up(u_rate, u_period)
    except Exception as e:
        log("[NetSpeakerPC] 音频规格错误:", e)
        return 1
    try:
        eng.start(args.board)
    except Exception as e:
        log("[NetSpeakerPC] 启动失败:", e)
        return 1
    log("[NetSpeakerPC] 已连接 %s:%d，运行 %.0f 秒（TX=%s RX=%s 采集=%s 回放=%s 存盘=%s）"
        % (args.board, UDP_PORT, args.duration,
           "on" if eng.tx_enabled else "静音", "on" if eng.rx_enabled else "off",
           eng.capture_name or "默认输出", eng.mic_out_name or "无", eng.recv_path or "无"))
    log("[NetSpeakerPC] 下行(电脑→音响) %dHz/%dms %.0f kbps | 上行(麦克风→电脑) %dHz/%dms %.0f kbps"
        % (eng.down_rate, eng.down_period_ms, kbps_of(eng.down_rate),
           eng.up_rate, eng.up_period_ms, kbps_of(eng.up_rate)))
    t0 = time.time()
    end = t0 + args.duration
    prev_tx = prev_rx = prev_drop = prev_under = 0
    prev_t = t0
    while time.time() < end:
        time.sleep(1.0)
        now = time.time()
        dt = max(now - prev_t, 1e-6)
        dtx = eng.tx_frames - prev_tx
        drx = eng.rx_frames - prev_rx
        prev_tx, prev_rx, prev_t = eng.tx_frames, eng.rx_frames, now
        log("[NetSpeakerPC] 下行 %4.1f 帧/s %5.1f kbps | 上行 %4.1f 帧/s %5.1f kbps | 丢块帧 %d 欠载 %d | %s%s"
            % (dtx / dt, dtx * eng.down_frame_bytes * 8 / 1000.0 / dt,
               drx / dt, drx * eng.up_frame_bytes * 8 / 1000.0 / dt,
               eng.mic_bad_frames, eng.mic_underruns,
               "采集正常" if eng.tx_ok else ("采集异常:" + eng.last_error if eng.last_error else "采集未就绪"),
               (" | 麦克风回放正常" if eng.micout_ok else " | 麦克风未回放") if eng.mic_out_name else ""))
    eng.stop()
    log("[NetSpeakerPC] 结束：TX %d 帧，RX %d 帧%s"
        % (eng.tx_frames, eng.rx_frames, ("，上行已保存 " + args.recv) if args.recv else ""))
    return 0


# ---------------- 系统托盘（Windows Shell_NotifyIcon，纯 ctypes 零额外依赖） ----------------
_WM_TRAY = 0x8000 + 1            # 托盘回调消息
_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0, 1, 2
_NIF_MESSAGE, _NIF_ICON, _NIF_TIP, _NIF_INFO = 0x1, 0x2, 0x4, 0x10
_TPM_RIGHTBUTTON, _TPM_NONOTIFY, _TPM_RETURNCMD = 0x2, 0x80, 0x100


class TrayIcon(object):
    """系统托盘图标：左键=呼出主窗口；右键菜单=显示主界面 / 连接·断开 / 退出。

    托盘消息在独立线程（自带 GetMessage 循环）里收，不直接碰 Tk：
    命令塞进 self.events 队列，由 Tk 线程轮询执行，避免跨线程操作 Tk 控件。
    """

    def __init__(self, tip="NetSpeaker 网络音响"):
        if sys.platform != "win32":
            raise RuntimeError("托盘仅支持 Windows")
        import ctypes
        from ctypes import wintypes as wt
        self.ct = ctypes
        self.wt = wt
        self.u32 = ctypes.windll.user32
        self.s32 = ctypes.windll.shell32
        self.k32 = ctypes.windll.kernel32
        self.events = queue.Queue()
        self.connected = False
        self._tip = tip
        self._hwnd = None
        self._nid = None
        self._ready = threading.Event()
        LRESULT = ctypes.c_ssize_t
        self._WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        WNDPROC = self._WNDPROC

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
                        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                        ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                        ("Data4", ctypes.c_ubyte * 8)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                        ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
                        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
                        ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT),
                        ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                        ("guidItem", GUID), ("hBalloonIcon", wt.HICON)]

        self._WNDCLASSEXW = WNDCLASSEXW
        self._NOTIFYICONDATAW = NOTIFYICONDATAW
        self._thr = threading.Thread(target=self._run, name="NetSpeakerTray", daemon=True)
        self._thr.start()
        if not self._ready.wait(3.0):
            raise RuntimeError("托盘初始化超时")

    # ---- 托盘线程 ----
    def _run(self):
        ct, wt, u32, s32, k32 = self.ct, self.wt, self.u32, self.s32, self.k32
        WNDPROC = self._WNDPROC
        self._proc = WNDPROC(self._wndproc)
        hinst = k32.GetModuleHandleW(None)

        u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ct.c_int, ct.c_int,
                                        ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        u32.CreateWindowExW.restype = wt.HWND
        u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u32.DefWindowProcW.restype = ct.c_ssize_t
        u32.RegisterClassExW.argtypes = [ct.POINTER(self._WNDCLASSEXW)]
        u32.RegisterClassExW.restype = wt.ATOM
        u32.GetMessageW.argtypes = [ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        u32.GetMessageW.restype = ct.c_int
        u32.TranslateMessage.argtypes = [ct.POINTER(wt.MSG)]
        u32.DispatchMessageW.argtypes = [ct.POINTER(wt.MSG)]
        u32.DispatchMessageW.restype = ct.c_ssize_t
        u32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u32.SetForegroundWindow.argtypes = [wt.HWND]
        u32.GetCursorPos.argtypes = [ct.POINTER(wt.POINT)]
        u32.CreatePopupMenu.restype = wt.HMENU
        u32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ct.c_size_t, wt.LPCWSTR]
        u32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ct.c_int, ct.c_int, ct.c_int, wt.HWND, ct.c_void_p]
        u32.TrackPopupMenu.restype = wt.BOOL
        u32.DestroyMenu.argtypes = [wt.HMENU]
        s32.Shell_NotifyIconW.argtypes = [wt.DWORD, ct.POINTER(self._NOTIFYICONDATAW)]
        s32.Shell_NotifyIconW.restype = wt.BOOL

        wc = self._WNDCLASSEXW()
        wc.cbSize = ct.sizeof(wc)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.lpszClassName = "NetSpeakerTrayWnd"
        u32.RegisterClassExW(ct.byref(wc))
        # 用自己 exe 的图标（源码运行时是 python 图标），失败则退到系统默认图标
        hicon = None
        try:
            large, small = wt.HICON(), wt.HICON()
            s32.ExtractIconExW.argtypes = [wt.LPCWSTR, ct.c_int, ct.POINTER(wt.HICON),
                                           ct.POINTER(wt.HICON), wt.UINT]
            s32.ExtractIconExW.restype = wt.UINT
            if s32.ExtractIconExW(sys.executable, 0, ct.byref(large), ct.byref(small), 1) > 0:
                hicon = small.value or large.value
        except Exception:
            hicon = None
        if not hicon:
            u32.LoadIconW.argtypes = [wt.HINSTANCE, ct.c_void_p]
            u32.LoadIconW.restype = wt.HICON
            hicon = u32.LoadIconW(None, 32512)  # IDI_APPLICATION
        hwnd = u32.CreateWindowExW(0, "NetSpeakerTrayWnd", "NetSpeakerTrayWnd", 0,
                                   0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            self._ready.set()
            return
        self._hicon = hicon
        nid = self._NOTIFYICONDATAW()
        nid.cbSize = ct.sizeof(nid)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
        nid.uCallbackMessage = _WM_TRAY
        nid.hIcon = hicon
        nid.szTip = self._tip[:127]
        self._nid = nid
        self._hwnd = hwnd
        s32.Shell_NotifyIconW(_NIM_ADD, ct.byref(nid))
        self._ready.set()

        msg = wt.MSG()
        while u32.GetMessageW(ct.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ct.byref(msg))
            u32.DispatchMessageW(ct.byref(msg))
        try:
            s32.Shell_NotifyIconW(_NIM_DELETE, ct.byref(nid))
        except Exception:
            pass

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == _WM_TRAY:
            ev = lparam & 0xFFFF
            if ev in (0x0202, 0x0203):          # WM_LBUTTONUP / WM_LBUTTONDBLCLK
                self.events.put("show")
            elif ev == 0x0205:                    # WM_RBUTTONUP
                self._show_menu(hwnd)
            return 0
        if msg == 0x0002:                        # WM_DESTROY
            self.u32.PostQuitMessage(0)
            return 0
        return self.u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_menu(self, hwnd):
        ct, wt, u32 = self.ct, self.wt, self.u32
        hmenu = u32.CreatePopupMenu()
        u32.AppendMenuW(hmenu, 0, 1, "显示主界面")
        u32.AppendMenuW(hmenu, 0, 2, "断开连接" if self.connected else "连接")
        u32.AppendMenuW(hmenu, 0x800, 0, None)   # MF_SEPARATOR
        u32.AppendMenuW(hmenu, 0, 3, "退出")
        pt = wt.POINT()
        u32.GetCursorPos(ct.byref(pt))
        u32.SetForegroundWindow(hwnd)
        cmd = u32.TrackPopupMenu(hmenu, _TPM_RIGHTBUTTON | _TPM_NONOTIFY | _TPM_RETURNCMD,
                                 pt.x, pt.y, 0, hwnd, None)
        u32.PostMessageW(hwnd, 0, 0, 0)          # 让菜单正常关闭（MSDN 推荐）
        u32.DestroyMenu(hmenu)
        if cmd == 1:
            self.events.put("show")
        elif cmd == 2:
            self.events.put("toggle")
        elif cmd == 3:
            self.events.put("exit")

    # ---- 主线程调用 ----
    def set_tip(self, tip):
        nid = self._nid
        if nid is None:
            return
        self._tip = tip
        nid.szTip = tip[:127]
        nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
        self.s32.Shell_NotifyIconW(_NIM_MODIFY, self.ct.byref(nid))

    def set_state(self, connected, ip=""):
        self.connected = bool(connected)
        self.set_tip(("已连接 %s" % ip if connected else "未连接") + " · NetSpeaker 网络音响")

    def notify(self, title, text):
        nid = self._nid
        if nid is None:
            return
        nid.uFlags = _NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = text[:255]
        nid.dwInfoFlags = 0x1  # NIIF_INFO
        self.s32.Shell_NotifyIconW(_NIM_MODIFY, self.ct.byref(nid))

    def remove(self):
        hwnd = self._hwnd
        if hwnd:
            self.u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


# ---------------- GUI ----------------
def run_gui(args):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    cfg = load_config()
    engines = []
    try:
        speakers = [s.name for s in sc.all_speakers()]
    except Exception as e:
        speakers = []
        log("枚举声卡失败:", e)

    eng = Engine()
    eng.tx_enabled = bool(cfg.get("tx_enabled", True))
    eng.rx_enabled = bool(cfg.get("rx_enabled", True))
    eng.capture_name = cfg.get("capture_name", "") if cfg.get("capture_name", "") in speakers else ""
    eng.mic_out_name = cfg.get("mic_out_name", "") if cfg.get("mic_out_name", "") in speakers else ""
    recv_on = bool(cfg.get("recv_enabled", False))
    recv_path = cfg.get("recv_path", os.path.join(app_dir(), "uplink.wav"))
    try:
        eng.set_down(int(cfg.get("down_rate", cfg.get("rate", DEFAULT_DOWN_RATE))),
                     int(cfg.get("down_period_ms", cfg.get("period_ms", DEFAULT_DOWN_PERIOD_MS))))
        eng.set_up(int(cfg.get("up_rate", cfg.get("rate", DEFAULT_UP_RATE))),
                   int(cfg.get("up_period_ms", cfg.get("period_ms", DEFAULT_UP_PERIOD_MS))))
    except Exception:
        pass

    root = tk.Tk()
    root.title("NetSpeaker 网络音响 · 电脑端")
    root.resizable(False, False)
    try:
        root.iconbitmap(default="")
    except Exception:
        pass
    frm = ttk.Frame(root, padding=8)
    frm.grid(row=0, column=0, sticky="nsew")

    # ---------- 连接 ----------
    box1 = ttk.LabelFrame(frm, text="连接", padding=6)
    box1.grid(row=0, column=0, sticky="ew")
    ttk.Label(box1, text="板子 IP").grid(row=0, column=0, sticky="w")
    ip_var = tk.StringVar(value=args.board or cfg.get("board_ip", "192.168.10.4"))
    ip_entry = ttk.Entry(box1, textvariable=ip_var, width=16)
    ip_entry.grid(row=0, column=1, padx=6)
    conn_btn = ttk.Button(box1, text="连 接", width=8)
    conn_btn.grid(row=0, column=2, padx=4)
    conn_lbl = ttk.Label(box1, text="未连接（板子 IP 见 OLED 或串口日志）", foreground="#888888")
    conn_lbl.grid(row=0, column=3, padx=6, sticky="w")

    # ---------- 音频规格（上下行独立） ----------
    box_spec = ttk.LabelFrame(frm, text="音频规格（上下行独立，板子自动同步）", padding=6)
    box_spec.grid(row=1, column=0, sticky="ew", pady=(6, 0))
    rate_choices = ["%d Hz" % r for r in RATES]
    period_choices = ["%d ms" % p for p in PERIODS_MS]

    def _spec_row(row, title):
        ttk.Label(box_spec, text=title, width=11).grid(row=row, column=0, sticky="w")
        rv = tk.StringVar(value=rate_choices[RATES.index(eng.down_rate if row == 0 else eng.up_rate)])
        rc = ttk.Combobox(box_spec, textvariable=rv, values=rate_choices, state="readonly", width=9)
        rc.grid(row=row, column=1, sticky="w", padx=(4, 4))
        pv = tk.StringVar(value=period_choices[PERIODS_MS.index(eng.down_period_ms if row == 0 else eng.up_period_ms)])
        pc = ttk.Combobox(box_spec, textvariable=pv, values=period_choices, state="readonly", width=7)
        pc.grid(row=row, column=2, sticky="w", padx=(0, 6))
        info = ttk.Label(box_spec, text="", foreground="#2980b9")
        info.grid(row=row, column=3, sticky="w")
        return rv, pv, rc, pc, info

    d_rate_var, d_per_var, d_rate_cb, d_per_cb, d_info = _spec_row(0, "电脑→音响")
    u_rate_var, u_per_var, u_rate_cb, u_per_cb, u_info = _spec_row(1, "麦克风→电脑")

    # ---------- 网络扬声器 ----------
    box2 = ttk.LabelFrame(frm, text="电脑声音 → 音响喇叭", padding=6)
    box2.grid(row=2, column=0, sticky="ew", pady=(6, 0))
    tx_var = tk.BooleanVar(value=eng.tx_enabled)
    ttk.Checkbutton(box2, text="启用发送（取消勾选 = 只发静音保活）", variable=tx_var).grid(row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(box2, text="采集来源").grid(row=1, column=0, sticky="w", pady=(6, 0))
    cap_choices = ["跟随系统默认输出"] + speakers
    cap_var = tk.StringVar(value=eng.capture_name if eng.capture_name else cap_choices[0])
    cap_cb = ttk.Combobox(box2, textvariable=cap_var, values=cap_choices, state="readonly", width=52)
    cap_cb.grid(row=1, column=1, sticky="ew", padx=6, pady=(6, 0))
    ttk.Label(box2, text="WASAPI 环回：抓取所选输出设备正在播放的声音（电脑照常出声）", foreground="#888888").grid(
        row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

    # ---------- 网络麦克风 ----------
    box3 = ttk.LabelFrame(frm, text="音响麦克风 → 电脑", padding=6)
    box3.grid(row=3, column=0, sticky="ew", pady=(6, 0))
    rx_var = tk.BooleanVar(value=eng.rx_enabled)
    ttk.Checkbutton(box3, text="启用接收", variable=rx_var).grid(row=0, column=0, sticky="w")
    ttk.Label(box3, text="回放设备").grid(row=1, column=0, sticky="w", pady=(6, 0))
    mic_choices = ["不回放（仅统计/存文件）"] + speakers
    mic_var = tk.StringVar(value=eng.mic_out_name if eng.mic_out_name else mic_choices[0])
    mic_cb = ttk.Combobox(box3, textvariable=mic_var, values=mic_choices, state="readonly", width=52)
    mic_cb.grid(row=1, column=1, sticky="ew", padx=6, pady=(6, 0))
    ttk.Label(box3, text="想当系统麦克风用：选 VB-CABLE 的 CABLE Input，系统录音设备里的 CABLE Output 即为网络麦克风",
              foreground="#888888", wraplength=520).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

    recv_var = tk.BooleanVar(value=recv_on)
    ttk.Checkbutton(box3, text="保存到 wav", variable=recv_var).grid(row=3, column=0, sticky="w", pady=(8, 0))
    recv_var_path = tk.StringVar(value=recv_path)
    ttk.Entry(box3, textvariable=recv_var_path, width=40).grid(row=3, column=1, sticky="ew", padx=6, pady=(8, 0))
    def browse():
        p = filedialog.asksaveasfilename(defaultextension=".wav", initialfile="uplink.wav",
                                         filetypes=[("WAV", "*.wav")], title="保存上行音频")
        if p:
            recv_var_path.set(p)
    ttk.Button(box3, text="…", width=3, command=browse).grid(row=3, column=2, pady=(8, 0))

    # ---------- 状态 ----------
    box4 = ttk.LabelFrame(frm, text="状态", padding=6)
    box4.grid(row=4, column=0, sticky="ew", pady=(6, 0))
    st_tx = ttk.Label(box4, text="电脑→音响: —", font=("Consolas", 9))
    st_tx.grid(row=0, column=0, sticky="w")
    st_rx = ttk.Label(box4, text="麦克风→电脑: —", font=("Consolas", 9))
    st_rx.grid(row=1, column=0, sticky="w")
    st_err = ttk.Label(box4, text="", foreground="#c0392b")
    st_err.grid(row=2, column=0, sticky="w")
    st_proto = ttk.Label(frm, text="", foreground="#888888")
    st_proto.grid(row=5, column=0, sticky="w", pady=(4, 0))

    def update_spec_label():
        d_r, d_p = eng.down_rate, eng.down_period_ms
        u_r, u_p = eng.up_rate, eng.up_period_ms
        d_info.config(text="%.0f kbps · %d 帧/s · %dB" % (kbps_of(d_r), 1000 // d_p, bytes_of(d_r, d_p)))
        u_info.config(text="%.0f kbps · %d 帧/s · %dB · 预缓冲 %dms"
                      % (kbps_of(u_r), 1000 // u_p, bytes_of(u_r, u_p),
                         int(eng.play_prebuffer_frames * u_p)))
        st_proto.config(text="UDP %d · 16bit 单声道 PCM · 下行 %dHz/%dms · 上行 %dHz/%dms"
                        % (UDP_PORT, d_r, d_p, u_r, u_p))
    update_spec_label()

    # ---------- 逻辑 ----------
    def apply_ui_to_engine():
        eng.tx_enabled = bool(tx_var.get())
        eng.rx_enabled = bool(rx_var.get())
        eng.capture_name = "" if cap_var.get() == cap_choices[0] else cap_var.get()
        eng.mic_out_name = "" if mic_var.get() == mic_choices[0] else mic_var.get()
        eng.recv_path = recv_var_path.get().strip() if recv_var.get() else ""

    def persist():
        save_config({
            "board_ip": ip_var.get().strip(),
            "tx_enabled": bool(tx_var.get()),
            "rx_enabled": bool(rx_var.get()),
            "capture_name": eng.capture_name,
            "mic_out_name": eng.mic_out_name,
            "recv_enabled": bool(recv_var.get()),
            "recv_path": recv_var_path.get().strip(),
            "down_rate": eng.down_rate,
            "down_period_ms": eng.down_period_ms,
            "up_rate": eng.up_rate,
            "up_period_ms": eng.up_period_ms,
        })

    def on_spec_change(*_a):
        try:
            eng.set_down(RATES[rate_choices.index(d_rate_var.get())],
                         PERIODS_MS[period_choices.index(d_per_var.get())])
            eng.set_up(RATES[rate_choices.index(u_rate_var.get())],
                       PERIODS_MS[period_choices.index(u_per_var.get())])
            update_spec_label()
            persist()
        except Exception as e:
            st_err.config(text="规格切换失败: %s" % e)

    def on_change(*_a):
        if eng.running:
            apply_ui_to_engine()
        persist()

    def toggle_conn():
        if eng.running:
            eng.stop()
            conn_btn.config(text="连 接")
            conn_lbl.config(text="已断开", foreground="#888888")
            if tray is not None:
                tray.set_state(False)
            return
        ip = ip_var.get().strip()
        if not ip:
            show_window()
            messagebox.showwarning("提示", "请填写板子 IP（见 OLED 或串口日志）")
            return
        apply_ui_to_engine()
        try:
            eng.start(ip)
        except Exception as e:
            show_window()
            messagebox.showerror("连接失败", "无法连接 %s: %s" % (ip, e))
            return
        persist()
        conn_btn.config(text="断 开")
        conn_lbl.config(text="已连接 %s:%d" % (ip, UDP_PORT), foreground="#27ae60")
        if tray is not None:
            tray.set_state(True, ip)

    conn_btn.config(command=toggle_conn)
    for var in (tx_var, rx_var, recv_var):
        var.trace_add("write", on_change)
    for w in (ip_entry,):
        w.bind("<FocusOut>", on_change)
    cap_cb.bind("<<ComboboxSelected>>", on_change)
    mic_cb.bind("<<ComboboxSelected>>", on_change)
    d_rate_cb.bind("<<ComboboxSelected>>", on_spec_change)
    d_per_cb.bind("<<ComboboxSelected>>", on_spec_change)
    u_rate_cb.bind("<<ComboboxSelected>>", on_spec_change)
    u_per_cb.bind("<<ComboboxSelected>>", on_spec_change)
    recv_var_path.trace_add("write", on_change)

    t0 = time.time()
    last_tx = last_rx = 0
    last_t = t0

    def tick():
        nonlocal last_tx, last_rx, last_t
        now = time.time()
        dt = max(now - last_t, 1e-6)
        if eng.running:
            dtx = eng.tx_frames - last_tx
            drx = eng.rx_frames - last_rx
            last_tx, last_rx, last_t = eng.tx_frames, eng.rx_frames, now
            st_tx.config(text="电脑→音响: %5.1f 帧/s  %5.1f kbps  %s"
                         % (dtx / dt, dtx * eng.down_frame_bytes * 8 / 1000.0 / dt,
                            "采集正常" if eng.tx_ok else ("采集异常" if eng.last_error else "…")))
            if drx > 0:
                rx_state = ("回放中" if eng.micout_ok else ("未回放" if not eng.mic_out_name else "回放异常"))
                rx_state += "  欠载%d 丢块%d" % (eng.mic_underruns, eng.mic_bad_frames)
            else:
                rx_state = "无数据"
            st_rx.config(text="麦克风→电脑: %5.1f 帧/s  %5.1f kbps  %s"
                         % (drx / dt, drx * eng.up_frame_bytes * 8 / 1000.0 / dt, rx_state))
            st_err.config(text=eng.last_error[:80])
        else:
            last_tx = last_rx = 0
            last_t = now
            st_tx.config(text="电脑→音响: —")
            st_rx.config(text="麦克风→电脑: —")
        root.after(500, tick)

    # ---------- 系统托盘（关闭/最小化 = 收进托盘后台继续跑，退出走托盘右键菜单） ----------
    tray = None
    try:
        tray = TrayIcon("未连接 · NetSpeaker 网络音响")
    except Exception as e:
        log("托盘初始化失败（关闭窗口将直接退出）:", e)

    hidden = [False]

    def show_window():
        if hidden[0]:
            hidden[0] = False
            root.deiconify()
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

    def hide_to_tray(notify=True):
        if tray is None:
            real_quit()
            return
        persist()
        if hidden[0]:
            return
        hidden[0] = True
        root.withdraw()
        if notify:
            try:
                tray.notify("NetSpeaker 仍在后台运行", "左键点托盘图标恢复窗口；右键可连接/断开或退出。")
            except Exception:
                pass

    def real_quit():
        persist()
        try:
            eng.stop()
        except Exception:
            pass
        if tray is not None:
            try:
                tray.remove()
            except Exception:
                pass
        try:
            root.destroy()
        except Exception:
            pass

    def tray_poll():
        if tray is not None:
            try:
                while True:
                    ev = tray.events.get_nowait()
                    if ev == "show":
                        show_window()
                    elif ev == "toggle":
                        toggle_conn()
                    elif ev == "exit":
                        real_quit()
                        return
            except queue.Empty:
                pass
        root.after(120, tray_poll)

    def on_unmap(e):
        # 点最小化按钮 -> 也收进托盘（withdraw 自身也会触发 Unmap，用 state 与 hidden 区分）
        if e.widget is root and not hidden[0] and root.state() == "iconic":
            root.after(1, hide_to_tray)

    root.protocol("WM_DELETE_WINDOW", lambda: hide_to_tray())
    root.bind("<Unmap>", on_unmap)
    tick()
    if tray is not None:
        tray_poll()
    root.mainloop()
    # 兜底：mainloop 正常/异常退出时停引擎、移除托盘图标
    try:
        eng.stop()
    except Exception:
        pass
    if tray is not None:
        try:
            tray.remove()
        except Exception:
            pass
    return 0


# ---------------- main ----------------
def main():
    global _LOG_FP
    ap = argparse.ArgumentParser(description="NetSpeaker 网络音响电脑端")
    ap.add_argument("--board", default="", help="板子 IP，例如 192.168.10.4")
    ap.add_argument("--list", action="store_true", help="列出音频设备后退出")
    ap.add_argument("--no-gui", action="store_true", help="无界面模式（配合 --duration 跑固定时长）")
    ap.add_argument("--duration", type=float, default=30.0, help="无界面模式运行秒数")
    ap.add_argument("--recv", default="", help="无界面模式保存上行 wav 到该路径")
    ap.add_argument("--mic-out", default="", help="无界面模式把麦克风回放到该输出设备（名字或包含子串）")
    ap.add_argument("--capture", default="", help="无界面模式采集来源输出设备（不填=系统默认输出）")
    ap.add_argument("--no-tx", action="store_true", help="无界面模式不采集声音，只发静音保活")
    ap.add_argument("--no-rx", action="store_true", help="无界面模式只收发统计，不处理接收帧")
    ap.add_argument("--rate", type=int, choices=list(RATES), default=None,
                    help="同时设置上下行的采样率 Hz：8000/16000/24000/32000/48000")
    ap.add_argument("--period", type=int, choices=list(PERIODS_MS), default=None,
                    help="同时设置上下行的帧时长 ms：10/20/40")
    ap.add_argument("--down-rate", type=int, choices=list(RATES), default=None, help="电脑→音响 采样率 Hz")
    ap.add_argument("--down-period", type=int, choices=list(PERIODS_MS), default=None, help="电脑→音响 帧时长 ms")
    ap.add_argument("--up-rate", type=int, choices=list(RATES), default=None, help="麦克风→电脑 采样率 Hz")
    ap.add_argument("--up-period", type=int, choices=list(PERIODS_MS), default=None, help="麦克风→电脑 帧时长 ms")
    ap.add_argument("--log", default="", help="把日志写到该文件（GUI 打包版调试用）")
    args = ap.parse_args()

    if args.log:
        try:
            _LOG_FP = open(args.log, "a", encoding="utf-8")
        except Exception:
            _LOG_FP = None

    if sc is None or np is None:
        msg = "缺少依赖，请先执行: pip install soundcard numpy\n%s" % _IMPORT_ERR
        log(msg)
        if not args.no_gui and sys.stdout is not None:
            # 源码方式运行时尝试弹窗（打包版无控制台，日志会进 --log 文件）
            try:
                import tkinter as tk
                from tkinter import messagebox
                r = tk.Tk()
                r.withdraw()
                messagebox.showerror("NetSpeakerPC", msg)
                r.destroy()
            except Exception:
                pass
        return 2

    if args.list:
        for line in list_devices():
            log(line)
        return 0

    if args.no_gui:
        cfg = load_config()
        if not args.board:
            args.board = cfg.get("board_ip", "")
        if args.down_rate is None and args.rate is None:
            args.down_rate = int(cfg.get("down_rate", cfg.get("rate", DEFAULT_DOWN_RATE)))
        if args.down_period is None and args.period is None:
            args.down_period = int(cfg.get("down_period_ms", cfg.get("period_ms", DEFAULT_DOWN_PERIOD_MS)))
        if args.up_rate is None and args.rate is None:
            args.up_rate = int(cfg.get("up_rate", cfg.get("rate", DEFAULT_UP_RATE)))
        if args.up_period is None and args.period is None:
            args.up_period = int(cfg.get("up_period_ms", cfg.get("period_ms", DEFAULT_UP_PERIOD_MS)))
        if not args.board:
            log("无界面模式需要 --board <板子IP>")
            return 1
        return run_headless(args)
    return run_gui(args)


if __name__ == "__main__":
    sys.exit(main())
