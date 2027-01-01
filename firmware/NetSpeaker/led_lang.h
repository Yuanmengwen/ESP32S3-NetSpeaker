#pragma once
#include <Arduino.h>
#include "config.h"

/* 灯语（单颗 WS2812，颜色 + 节奏，非阻塞渲染）
 *
 * 优先级（高 -> 低）：
 *   错误/启动 > 配网模式 > 连接 WiFi 中 > WiFi 掉线 > 上行麦克风流 > 下行播放 > 麦克风关闭 > 待机
 *   注：音量键等操作不会打断灯语，通过 OLED 提示即可。
 */
enum LedPattern : uint8_t {
  LED_OFF = 0,
  LED_BOOT_WHITE,        // 白常亮：上电启动
  LED_PORTAL_BLUE,       // 蓝慢呼吸：配网模式，等手机连接
  LED_PORTAL_BLUE_FAST,  // 蓝快闪：手机已连热点 / 正在配网
  LED_PORTAL_FAIL_RED,   // 红双闪：配网失败（瞬态）
  LED_CONNECT_YELLOW,    // 黄慢闪：连接 WiFi 中
  LED_LOST_YELLOW_FAST,  // 黄急闪：WiFi 掉线重连中
  LED_IDLE_GREEN,        // 绿微亮常亮：已联网待机
  LED_PLAY_GREEN,        // 绿呼吸：仅下行播放（麦克风关闭时）
  LED_UP_CYAN,           // 青常亮：仅上行麦克风在推流
  LED_BOTH_ALT,          // 青绿交替：下行+上行同时进行
  LED_MUTED_PURPLE,      // 紫常亮：麦克风关闭（最后兜底，优先级最低）
  LED_ERROR_RED,         // 红常亮：错误（如 I2S 初始化失败）
};

static inline uint32_t ledTri(uint32_t now, uint32_t period) {
  uint32_t t = now % period;
  uint32_t half = period / 2;
  uint32_t x = (t < half) ? t : (period - t);
  return x * 255u / half;  // 0 -> 255 -> 0
}

static inline void ledRender(uint8_t pattern, uint32_t now, uint8_t &r, uint8_t &g, uint8_t &b) {
  r = g = b = 0;
  switch (pattern) {
    case LED_BOOT_WHITE:
      r = g = b = 90;
      break;
    case LED_PORTAL_BLUE: {
      uint32_t k = ledTri(now, 2400);
      g = 24 + 30 * k / 255;
      b = 40 + 170 * k / 255;
      break;
    }
    case LED_PORTAL_BLUE_FAST:
      if ((now % 240) < 120) { g = 90; b = 255; }
      break;
    case LED_PORTAL_FAIL_RED: {
      uint32_t t = now % 1400;
      if (t < 130 || (t >= 270 && t < 400)) r = 255;
      break;
    }
    case LED_CONNECT_YELLOW:
      if ((now % 900) < 450) { r = 255; g = 150; }
      break;
    case LED_LOST_YELLOW_FAST:
      if ((now % 200) < 100) { r = 255; g = 140; }
      break;
    case LED_IDLE_GREEN:
      g = 32;
      break;
    case LED_PLAY_GREEN: {
      uint32_t k = ledTri(now, 1200);
      g = 40 + 215 * k / 255;
      break;
    }
    case LED_UP_CYAN:
      g = 180; b = 180;
      break;
    case LED_BOTH_ALT:
      if ((now / 500) & 1) { g = 200; b = 200; }
      else { g = 200; }
      break;
    case LED_MUTED_PURPLE:
      r = 150; b = 255;
      break;
    case LED_ERROR_RED:
      r = 255;
      break;
    default:
      break;
  }
}
