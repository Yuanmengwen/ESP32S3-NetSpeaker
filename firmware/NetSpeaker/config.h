#pragma once
#include <stdint.h>

/* ================= 板级引脚：赛博太白 ESP32-S3N16R8-Emoji ================= */

// SSD1306 128x64 OLED (I2C)
#define PIN_I2C_SDA        41
#define PIN_I2C_SCL        42
#define OLED_I2C_ADDR      0x3C

// INMP441 数字麦克风 (I2S RX)
#define PIN_MIC_SCK        5
#define PIN_MIC_WS         4
#define PIN_MIC_SD         6

// MAX98357A 功放 (I2S TX)
#define PIN_SPK_BCLK       15
#define PIN_SPK_LRC        16
#define PIN_SPK_DIN        7

// 单颗 WS2812 RGB 灯
#define PIN_LED            48

// 按键（均低有效，内部上拉）
#define PIN_BTN_BOOT       0
#define PIN_BTN_VOL_UP     40
#define PIN_BTN_VOL_DOWN   39

/* ================= 音频 ================= */
// 默认规格：播放(下行 电脑->喇叭) 与 麦克风(上行 喇叭->电脑) 各自独立，可由电脑端 8 字节控制包分别切换
#define AUDIO_SAMPLE_RATE      16000
#define AUDIO_PERIOD_MS        20                       // 默认帧时长 20ms
#define AUDIO_FRAME_SAMPLES    (AUDIO_SAMPLE_RATE * AUDIO_PERIOD_MS / 1000)
#define AUDIO_FRAME_BYTES      (AUDIO_FRAME_SAMPLES * 2)
#define AUDIO_MAX_FRAME_SAMPLES 1920                    // 48kHz * 40ms
#define AUDIO_MAX_FRAME_BYTES  (AUDIO_MAX_FRAME_SAMPLES * 2)
#define AUDIO_CTRL_MAGIC0      0xAA
#define AUDIO_CTRL_MAGIC1      0x55
#define UDP_CHUNK_BYTES        1200   // 单个 UDP 包上限（Arduino WiFiUDP 内读缓冲 1460；大帧分块传输）
// 上行音频块包头：B1 <块序号 0..n-1> <总块数> <保留> + 载荷（<= 1196 字节）
#define UP_CHUNK_MAGIC         0xB1
#define UP_CHUNK_HDR_LEN       4
#define UP_CHUNK_PAYLOAD       (UDP_CHUNK_BYTES - UP_CHUNK_HDR_LEN)
// 麦克风直流/低频抑制（一阶高通，截止 fc Hz）
#define MIC_HPF_FC_HZ          20

/* ================= 网络 ================= */
#define UDP_RX_PORT         5005   // 收下行 + 发上行共用此端口（回包源端口一致，Windows 防火墙当作回包放行）
#define AP_SSID_PREFIX      "NetSpeaker-"
#define AP_PASSWORD         "12345678"   // 至少 8 位；改成空字符串 "" 则开开放热点
#define PORTAL_IP           192, 168, 4, 1

/* ================= 时序/阈值 ================= */
#define WIFI_CONNECT_TIMEOUT_MS 15000   // 开机连接超时 -> 进配网
#define WIFI_LOST_TIMEOUT_MS    20000   // 在线掉线超时 -> 进配网
#define RX_ACTIVE_TIMEOUT_MS    800     // 多久没收到下行包算“不在播放”
#define REMOTE_TIMEOUT_MS       15000   // 多久没收到下行包算“对端离线”
#define SPK_RING_FRAMES         10      // 下行环形缓冲 10 帧 = 200ms

/* ================= 音量/按键 ================= */
#define VOLUME_STEP             10
#define DEFAULT_VOLUME          70
#define BTN_DEBOUNCE_MS         25
#define BTN_LONG_PRESS_MS       1500

#define SPK_RING_BYTES          (AUDIO_MAX_FRAME_BYTES * SPK_RING_FRAMES)
#define UP_RING_BYTES           (AUDIO_MAX_FRAME_BYTES * 8)
