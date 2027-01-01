#pragma once
#include <Arduino.h>

// 轻量按键检测：低有效、内部上拉、软件消抖；
// 松手且未到长按时长 -> click；按住达到长按时长立即触发一次 longPress。
class SimpleButton {
 public:
  explicit SimpleButton(uint8_t pin) : pin_(pin) {}

  void begin() {
    pinMode(pin_, INPUT_PULLUP);
    lastRaw_ = false;
    stable_ = false;
    clickPending_ = false;
    longPending_ = false;
    pressedAt_ = 0;
    longSent_ = false;
  }

  void poll(uint32_t now) {
    bool raw = (digitalRead(pin_) == LOW);
    if (raw != lastRaw_) {
      lastRaw_ = raw;
      lastChange_ = now;
    }
    if (now - lastChange_ >= BTN_DEBOUNCE_MS && raw != stable_) {
      stable_ = raw;
      if (stable_) {
        pressedAt_ = now;
        longSent_ = false;
      } else {
        if (!longSent_ && pressedAt_ && (now - pressedAt_) < BTN_LONG_PRESS_MS) {
          clickPending_ = true;
        }
        pressedAt_ = 0;
      }
    }
    if (stable_ && !longSent_ && pressedAt_ && (now - pressedAt_) >= BTN_LONG_PRESS_MS) {
      longSent_ = true;
      longPending_ = true;
    }
  }

  bool takeClick() {
    bool r = clickPending_;
    clickPending_ = false;
    return r;
  }

  bool takeLong() {
    bool r = longPending_;
    longPending_ = false;
    return r;
  }

 private:
  uint8_t pin_;
  bool lastRaw_ = false;
  bool stable_ = false;
  bool longSent_ = false;
  bool clickPending_ = false;
  bool longPending_ = false;
  uint32_t lastChange_ = 0;
  uint32_t pressedAt_ = 0;
};
