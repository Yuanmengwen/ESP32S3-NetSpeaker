/* NetSpeaker —— ESP32-S3 网络音响（Arduino 版）
 *
 * 功能：
 *  - 首次使用自动开热点 + 配网登录页（仿小智），选 WiFi 输密码后保存并重启连网
 *  - UDP 5005 双向音频：下行 16kHz/16bit/mono PCM 推喇叭；上行麦克风 PCM 回传电脑
 *  - 完整灯语（单颗 WS2812 @GPIO48），优先级见 resolveLed()
 *  - 四按键对齐原版：BOOT(GPIO0) / 音量+(GPIO40) / 音量-(GPIO39) / 硬件复位(EN)
 *  - SSD1306 OLED 状态显示
 */
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include "driver/i2s_std.h"

#include "config.h"
#include "led_lang.h"
#include "buttons.h"
#include "portal_page.h"

/* ================= 全局状态 ================= */
enum SysState : uint8_t { SYS_BOOT = 0, SYS_CONNECTING, SYS_ONLINE, SYS_PORTAL };

static volatile uint8_t g_sysState = SYS_BOOT;
static volatile bool    g_audioOk = false;
static volatile bool    g_wifiConnected = false;
static volatile bool    g_uplinkOn = true;          // 麦克风上行开关（BOOT 短按切换）
static volatile bool    g_remoteKnown = false;      // 是否已从下行包学到电脑地址
static volatile uint32_t g_remoteIp = 0;
static volatile uint16_t g_remotePort = 0;
static volatile uint32_t g_lastRxMs = 0;            // 最后一次收到下行包的 millis
static volatile int     g_volume = DEFAULT_VOLUME;
static volatile bool    g_portalBusy = false;       // 配网热点上有手机连入
static volatile uint32_t g_portalFailUntil = 0;     // 配网失败红双闪截止时刻

static uint32_t g_connectStart = 0;
static uint32_t g_lostAt = 0;
static uint32_t g_lastReconnectTry = 0;

static char g_savedSsid[33] = {0};
static char g_savedPass[65] = {0};
static char g_apSsid[32] = {0};
static char g_osdText[24] = {0};
static volatile uint32_t g_osdUntil = 0;

static Preferences prefs;
static WiFiUDP udp;   // 下行收 / 上行发共用（都在 loop 线程操作）
static WebServer server(80);
static DNSServer dnsServer;
static Adafruit_SSD1306 oled(128, 64, &Wire, -1);
static bool g_oledOk = false;
static bool s_portalStarted = false;

static i2s_chan_handle_t s_tx = nullptr;
static i2s_chan_handle_t s_rx = nullptr;

// 当前音频规格：下行(电脑->喇叭/播放) 与 上行(麦克风->电脑) 各自独立，控制包可分别切换
static volatile uint16_t g_dnRate = AUDIO_SAMPLE_RATE, g_dnPeriod = AUDIO_PERIOD_MS;
static volatile uint16_t g_dnSamples = AUDIO_FRAME_SAMPLES, g_dnBytes = AUDIO_FRAME_BYTES;
static volatile uint16_t g_upRate = AUDIO_SAMPLE_RATE, g_upPeriod = AUDIO_PERIOD_MS;
static volatile uint16_t g_upSamples = AUDIO_FRAME_SAMPLES, g_upBytes = AUDIO_FRAME_BYTES;
static volatile bool     g_cfgTxBusy = false;   // 正在重配播放通道
static volatile bool     g_cfgRxBusy = false;   // 正在重配麦克风通道
static volatile bool     g_dcReset = true;      // 麦克风高通滤波器需清零状态

static SimpleButton btnBoot(PIN_BTN_BOOT);
static SimpleButton btnVolUp(PIN_BTN_VOL_UP);
static SimpleButton btnVolDown(PIN_BTN_VOL_DOWN);

/* ================= 下行环形缓冲（UDP -> 播放任务） ================= */
static uint8_t s_ring[SPK_RING_BYTES];
static volatile uint32_t s_ringHead = 0, s_ringTail = 0;
static portMUX_TYPE s_ringMux = portMUX_INITIALIZER_UNLOCKED;

static void ringPush(const uint8_t *data, size_t len) {
  portENTER_CRITICAL(&s_ringMux);
  uint32_t used = s_ringHead - s_ringTail;
  if (len <= (size_t)(SPK_RING_BYTES - used)) {
    for (size_t i = 0; i < len; i++) {
      s_ring[(s_ringHead + i) % SPK_RING_BYTES] = data[i];
    }
    s_ringHead += (uint32_t)len;
  }
  portEXIT_CRITICAL(&s_ringMux);
}

static size_t ringPop(uint8_t *out, size_t maxLen) {
  size_t got = 0;
  portENTER_CRITICAL(&s_ringMux);
  uint32_t used = s_ringHead - s_ringTail;
  got = (used < maxLen) ? (size_t)used : maxLen;
  for (size_t i = 0; i < got; i++) {
    out[i] = s_ring[(s_ringTail + i) % SPK_RING_BYTES];
  }
  s_ringTail += (uint32_t)got;
  portEXIT_CRITICAL(&s_ringMux);
  return got;
}

/* ================= 上行环形缓冲（采集任务 -> loop 发送） ================= */
static uint8_t s_upRing[UP_RING_BYTES];   // 按最大帧长预留 8 帧
static volatile uint32_t s_upHead = 0, s_upTail = 0;
static portMUX_TYPE s_upMux = portMUX_INITIALIZER_UNLOCKED;

static volatile uint32_t g_dbgLoop = 0, g_dbgMic = 0, g_dbgUdp = 0, g_dbgDropNoRoom = 0, g_dbgTxErr = 0, g_dbgRx = 0;

static void upPush(const uint8_t *data, size_t len) {
  portENTER_CRITICAL(&s_upMux);
  uint32_t used = s_upHead - s_upTail;
  if (len <= (size_t)(sizeof(s_upRing) - used)) {
    for (size_t i = 0; i < len; i++) {
      s_upRing[(s_upHead + i) % sizeof(s_upRing)] = data[i];
    }
    s_upHead += (uint32_t)len;
  } else {
    g_dbgDropNoRoom++;
  }
  portEXIT_CRITICAL(&s_upMux);
}

// 取一整帧（不足一帧返回 false，不破坏帧边界）
static bool upPopFrame(uint8_t *out, size_t len) {
  bool ok = false;
  portENTER_CRITICAL(&s_upMux);
  if ((uint32_t)(s_upHead - s_upTail) >= (uint32_t)len) {
    for (size_t i = 0; i < len; i++) {
      out[i] = s_upRing[(s_upTail + i) % sizeof(s_upRing)];
    }
    s_upTail += (uint32_t)len;
    ok = true;
  }
  portEXIT_CRITICAL(&s_upMux);
  return ok;
}

static void upFlush() {
  portENTER_CRITICAL(&s_upMux);
  s_upHead = s_upTail = 0;
  portEXIT_CRITICAL(&s_upMux);
}

/* ================= 小工具 ================= */
static void setOsd(const char *text) {
  strncpy(g_osdText, text, sizeof(g_osdText) - 1);
  g_osdText[sizeof(g_osdText) - 1] = 0;
  g_osdUntil = millis() + 1500;
}

static void setVolume(int v) {
  if (v < 0) v = 0;
  if (v > 100) v = 100;
  bool changed = (v != g_volume);
  g_volume = v;
  if (changed) prefs.putUChar("vol", (uint8_t)v);
  char buf[16];
  if (v == 0) snprintf(buf, sizeof(buf), "MUTED");
  else snprintf(buf, sizeof(buf), "VOL %d", v);
  setOsd(buf);
  Serial.printf("[按键] 音量 -> %d%s\n", v, changed ? "" : " (不变)");
}

static void clearWifiAndRestart(const char *why) {
  Serial.printf("[配网] 清除 WiFi 配置并重启（%s）\n", why);
  prefs.remove("ssid");
  prefs.remove("pass");
  delay(150);
  ESP.restart();
}

/* ================= 音频：I2S 初始化 + 播放/采集任务 ================= */
static bool audioInit() {
  // 功放 MAX98357A (I2S_NUM_0 TX, 16bit 立体声，左右声道写同一份单声道数据)
  i2s_chan_config_t tx_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
  tx_cfg.auto_clear = true;
  tx_cfg.dma_desc_num = 6;
  tx_cfg.dma_frame_num = 240;
  if (i2s_new_channel(&tx_cfg, &s_tx, nullptr) != ESP_OK) return false;
  i2s_std_config_t tx_std = {};
  tx_std.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE);
  tx_std.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);
  tx_std.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  tx_std.gpio_cfg.bclk = (gpio_num_t)PIN_SPK_BCLK;
  tx_std.gpio_cfg.ws   = (gpio_num_t)PIN_SPK_LRC;
  tx_std.gpio_cfg.dout = (gpio_num_t)PIN_SPK_DIN;
  tx_std.gpio_cfg.din  = I2S_GPIO_UNUSED;
  if (i2s_channel_init_std_mode(s_tx, &tx_std) != ESP_OK) return false;
  if (i2s_channel_enable(s_tx) != ESP_OK) return false;

  // 麦克风 INMP441 (I2S_NUM_1 RX, 32bit 槽立体声，取左声道高 16 位)
  i2s_chan_config_t rx_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
  rx_cfg.dma_desc_num = 6;
  rx_cfg.dma_frame_num = 240;
  if (i2s_new_channel(&rx_cfg, nullptr, &s_rx) != ESP_OK) return false;
  i2s_std_config_t rx_std = {};
  rx_std.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE);
  rx_std.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO);
  rx_std.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  rx_std.gpio_cfg.bclk = (gpio_num_t)PIN_MIC_SCK;
  rx_std.gpio_cfg.ws   = (gpio_num_t)PIN_MIC_WS;
  rx_std.gpio_cfg.dout = I2S_GPIO_UNUSED;
  rx_std.gpio_cfg.din  = (gpio_num_t)PIN_MIC_SD;
  if (i2s_channel_init_std_mode(s_rx, &rx_std) != ESP_OK) return false;
  if (i2s_channel_enable(s_rx) != ESP_OK) return false;
  return true;
}

static bool specValid(uint16_t rate, uint16_t periodMs, uint16_t *samplesOut, uint16_t *bytesOut) {
  static const uint16_t kRates[]   = {8000, 16000, 24000, 32000, 48000};
  static const uint16_t kPeriods[] = {10, 20, 40};
  bool rateOk = false, periodOk = false;
  for (auto r : kRates)   if (r == rate)     rateOk = true;
  for (auto p : kPeriods) if (p == periodMs) periodOk = true;
  uint32_t samples = (uint32_t)rate * periodMs / 1000;
  if (!rateOk || !periodOk || samples == 0 || samples > AUDIO_MAX_FRAME_SAMPLES) return false;
  *samplesOut = (uint16_t)samples;
  *bytesOut = (uint16_t)(samples * 2);
  return true;
}

// 只重配播放通道（电脑 -> 喇叭）
static bool applyDownProfile(uint16_t rate, uint16_t periodMs) {
  uint16_t samples = 0, bytes = 0;
  if (!specValid(rate, periodMs, &samples, &bytes)) return false;
  if (rate == g_dnRate && periodMs == g_dnPeriod) return true;

  g_cfgTxBusy = true;
  if (s_tx) i2s_channel_disable(s_tx);
  vTaskDelay(pdMS_TO_TICKS(20));

  i2s_std_clk_config_t clk = I2S_STD_CLK_DEFAULT_CONFIG(rate);
  bool ok = (s_tx != nullptr) && (i2s_channel_reconfig_std_clock(s_tx, &clk) == ESP_OK);

  portENTER_CRITICAL(&s_ringMux);
  s_ringHead = s_ringTail = 0;
  portEXIT_CRITICAL(&s_ringMux);

  g_dnRate = rate;
  g_dnPeriod = periodMs;
  g_dnSamples = samples;
  g_dnBytes = bytes;

  if (ok && i2s_channel_enable(s_tx) != ESP_OK) ok = false;
  g_cfgTxBusy = false;

  Serial.printf("[音频] 下行(播放) -> %dHz %dms (%d 采样/%d 字节) %s\n",
                (int)rate, (int)periodMs, (int)samples, (int)bytes, ok ? "OK" : "FAIL");
  return ok;
}

// 只重配麦克风通道（麦克风 -> 电脑）
static bool applyUpProfile(uint16_t rate, uint16_t periodMs) {
  uint16_t samples = 0, bytes = 0;
  if (!specValid(rate, periodMs, &samples, &bytes)) return false;
  if (rate == g_upRate && periodMs == g_upPeriod) return true;

  g_cfgRxBusy = true;
  if (s_rx) i2s_channel_disable(s_rx);
  vTaskDelay(pdMS_TO_TICKS(20));

  i2s_std_clk_config_t clk = I2S_STD_CLK_DEFAULT_CONFIG(rate);
  bool ok = (s_rx != nullptr) && (i2s_channel_reconfig_std_clock(s_rx, &clk) == ESP_OK);

  upFlush();
  g_dcReset = true;

  g_upRate = rate;
  g_upPeriod = periodMs;
  g_upSamples = samples;
  g_upBytes = bytes;

  if (ok && i2s_channel_enable(s_rx) != ESP_OK) ok = false;
  g_cfgRxBusy = false;

  Serial.printf("[音频] 上行(麦克风) -> %dHz %dms (%d 采样/%d 字节) %s\n",
                (int)rate, (int)periodMs, (int)samples, (int)bytes, ok ? "OK" : "FAIL");
  return ok;
}

// 播放任务：始终往 I2S 写数据（没数据补零），避免断流重放最后一小段
static void spkTask(void *arg) {
  (void)arg;
  static int16_t stereo[AUDIO_MAX_FRAME_SAMPLES * 2];
  static uint8_t mono[AUDIO_MAX_FRAME_BYTES];

  for (;;) {
    if (g_cfgTxBusy) { vTaskDelay(pdMS_TO_TICKS(5)); continue; }
    uint16_t fs = g_dnSamples;
    uint16_t fb = g_dnBytes;
    size_t got = ringPop(mono, fb);
    int vol = g_volume;
    int n = (int)(got / 2);
    int16_t *pcm = (int16_t *)mono;

    for (int i = 0; i < fs; i++) {
      int32_t s = (i < n) ? (int32_t)pcm[i] : 0;
      s = (vol == 0) ? 0 : s * vol / 100;
      if (s > 32767) s = 32767;
      if (s < -32768) s = -32768;
      stereo[i * 2] = (int16_t)s;
      stereo[i * 2 + 1] = (int16_t)s;
    }
    size_t written = 0;
    i2s_channel_write(s_tx, stereo, (size_t)fs * 4, &written, pdMS_TO_TICKS(200));
  }
}

// 采集任务：INMP441 -> 16bit PCM（去直流） -> UDP 发回最近一次发下行包的电脑
static void micTask(void *arg) {
  (void)arg;
  static int32_t rxbuf[AUDIO_MAX_FRAME_SAMPLES * 2];
  static int16_t pcm[AUDIO_MAX_FRAME_SAMPLES];
  float hpPrevX = 0.0f, hpPrevY = 0.0f;

  for (;;) {
    if (g_cfgRxBusy) { vTaskDelay(pdMS_TO_TICKS(5)); continue; }
    uint16_t fs = g_upSamples;
    uint16_t fb = g_upBytes;
    size_t br = 0;
    size_t want = (size_t)fs * 8;   // 32bit 立体声 = 每采样 8 字节
    esp_err_t err = i2s_channel_read(s_rx, rxbuf, want, &br, pdMS_TO_TICKS(200));
    if (err != ESP_OK || br < want) {
      if (err != ESP_OK) vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    if (!g_audioOk || g_sysState != SYS_ONLINE || !g_wifiConnected) continue;
    if (!g_uplinkOn || !g_remoteKnown) continue;

    if (g_dcReset) { hpPrevX = 0.0f; hpPrevY = 0.0f; g_dcReset = false; }
    // 一阶高通去直流/低频隆隆声：y[n] = x[n] - x[n-1] + R*y[n-1]
    const float R = 1.0f - (float)(2.0 * 3.14159265 * MIC_HPF_FC_HZ / (double)g_upRate);
    for (int i = 0; i < fs; i++) {
      int32_t raw = rxbuf[i * 2];      // 左声道（L/R 接 GND）
      float x = (float)(raw >> 16);    // 24bit 数据左对齐在 32bit 槽高 24 位
      float y = x - hpPrevX + R * hpPrevY;
      hpPrevX = x;
      hpPrevY = y;
      int32_t v = (int32_t)y;
      if (v > 32767) v = 32767;
      if (v < -32768) v = -32768;
      pcm[i] = (int16_t)v;
    }
    upPush((const uint8_t *)pcm, fb);  // 交给 loop 线程从 5005 端口发出
    g_dbgMic++;
  }
}

/* ================= 灯语 ================= */
// 优先级：错误/启动 > 配网 > 连接中 > WiFi 掉线 > 上行流 > 下行播放 > 麦克风关闭 > 待机
static uint8_t resolveLed(uint32_t now) {
  if (!g_audioOk) return LED_ERROR_RED;
  uint8_t st = g_sysState;
  if (st == SYS_BOOT) return LED_BOOT_WHITE;
  if (st == SYS_PORTAL) {
    if ((int32_t)(g_portalFailUntil - now) > 0) return LED_PORTAL_FAIL_RED;
    return g_portalBusy ? LED_PORTAL_BLUE_FAST : LED_PORTAL_BLUE;
  }
  if (st == SYS_CONNECTING) return LED_CONNECT_YELLOW;
  if (st == SYS_ONLINE) {
    if (!g_wifiConnected) return LED_LOST_YELLOW_FAST;
    bool rxRecent = g_lastRxMs && (uint32_t)(now - g_lastRxMs) < RX_ACTIVE_TIMEOUT_MS;
    bool rxAlive  = g_lastRxMs && (uint32_t)(now - g_lastRxMs) < REMOTE_TIMEOUT_MS;
    if (g_uplinkOn) {
      if (rxRecent) return LED_BOTH_ALT;   // 双向
      if (rxAlive)  return LED_UP_CYAN;    // 仅上行
      return LED_IDLE_GREEN;               // 待机
    }
    return rxRecent ? LED_PLAY_GREEN : LED_MUTED_PURPLE;  // 麦关时：在放音=绿呼吸，否则紫常亮
  }
  return LED_OFF;
}

static void ledTask(void *arg) {
  (void)arg;
  for (;;) {
    uint32_t now = millis();
    uint8_t r, g, b;
    ledRender(resolveLed(now), now, r, g, b);
    rgbLedWrite(PIN_LED, r, g, b);
    vTaskDelay(pdMS_TO_TICKS(30));
  }
}

// 按 128px 宽、6px/字符 的安全上限（20 字符 = 120px）截断，避免文字画出屏幕右边界
static void oledPrintLine(int y, const char *s) {
  char buf[21];
  size_t n = strlen(s);
  if (n > 20) n = 20;
  memcpy(buf, s, n);
  buf[n] = 0;
  oled.setCursor(0, y);
  oled.print(buf);
}

/* ================= OLED 状态页（128x64，6 行 × 10px） ================= */
static void drawOled() {
  if (!g_oledOk) return;
  char l1[24] = "", l2[24] = "", l3[24] = "", l4[24] = "", l5[24] = "";
  uint32_t now = millis();
  uint8_t st = g_sysState;

  if (st == SYS_PORTAL) {
    strcpy(l1, "WiFi Setup");
    snprintf(l2, sizeof(l2), "%s", g_apSsid);
    strcpy(l3, "192.168.4.1");
    strcpy(l4, "join AP on phone");
  } else if (st == SYS_CONNECTING) {
    strcpy(l1, "Connecting WiFi");
    snprintf(l2, sizeof(l2), "%.20s", g_savedSsid);
    strcpy(l3, "please wait...");
  } else if (st == SYS_ONLINE) {
    if (!g_wifiConnected) {
      strcpy(l1, "WiFi lost!");
      strcpy(l2, "reconnecting...");
    } else {
      snprintf(l1, sizeof(l1), "%.20s", g_savedSsid);
      snprintf(l2, sizeof(l2), "IP %s", WiFi.localIP().toString().c_str());
      snprintf(l3, sizeof(l3), "Vol %d Mic %s", (int)g_volume, g_uplinkOn ? "ON" : "OFF");
      bool rxRecent = g_lastRxMs && (uint32_t)(now - g_lastRxMs) < RX_ACTIVE_TIMEOUT_MS;
      bool rxAlive  = g_lastRxMs && (uint32_t)(now - g_lastRxMs) < REMOTE_TIMEOUT_MS;
      if (g_uplinkOn) {
        if (rxRecent) strcpy(l4, "RX+TX streaming");
        else if (rxAlive) strcpy(l4, "TX mic live");
        else strcpy(l4, "Idle");
      } else {
        strcpy(l4, rxRecent ? "RX playing" : "Mic OFF");
      }
    }
  } else {
    strcpy(l1, "Booting...");
  }

  if (now < g_osdUntil && g_osdText[0]) {
    snprintf(l5, sizeof(l5), ">> %.16s", g_osdText);
  } else if (st == SYS_ONLINE) {
    strcpy(l5, "BT:mic HOLD:rst");
  } else if (st == SYS_PORTAL) {
    strcpy(l5, "AP pass 12345678");
  }

  oled.clearDisplay();
  oled.setTextSize(1);
  oled.setTextColor(SSD1306_WHITE);
  char title[24];
  snprintf(title, sizeof(title), "NetSpeaker D%d U%d",
           (int)(g_dnRate / 1000), (int)(g_upRate / 1000));
  oledPrintLine(0, title);
  oledPrintLine(10, l1);
  oledPrintLine(20, l2);
  oledPrintLine(30, l3);
  oledPrintLine(40, l4);
  oledPrintLine(50, l5);
  oled.display();
}

static void oledTask(void *arg) {
  (void)arg;
  for (;;) {
    drawOled();
    vTaskDelay(pdMS_TO_TICKS(300));
  }
}

/* ================= 配网门户（AP + 强制门户） ================= */
static String jsonEscape(const String &s) {
  String o;
  o.reserve(s.length() + 8);
  for (unsigned i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '"' || c == '\\') { o += '\\'; o += c; }
    else if ((uint8_t)c < 0x20) { o += ' '; }
    else { o += c; }
  }
  return o;
}

static void handleRoot() {
  server.send_P(200, "text/html; charset=utf-8", PORTAL_HTML);
}

static void handleScan() {
  int n = WiFi.scanNetworks(false, true);
  String out;
  out.reserve(600);
  out += '[';
  bool first = true;
  for (int i = 0; i < n && i < 20; i++) {
    String s = WiFi.SSID(i);
    if (s.length() == 0) continue;
    if (!first) out += ',';
    first = false;
    out += "{\"s\":\""; out += jsonEscape(s);
    out += "\",\"r\":"; out += WiFi.RSSI(i);
    out += ",\"e\":"; out += (WiFi.encryptionType(i) == WIFI_AUTH_OPEN) ? 0 : 1;
    out += '}';
  }
  out += ']';
  WiFi.scanDelete();
  server.send(200, "application/json; charset=utf-8", out);
}

static void handleConnect() {
  String ssid = server.arg("ssid");
  String pass = server.arg("pass");
  if (ssid.length() == 0) {
    server.send(200, "application/json; charset=utf-8", "{\"ok\":false,\"msg\":\"请先选择 WiFi\"}");
    return;
  }
  Serial.printf("[配网] 尝试连接 \"%s\" ...\n", ssid.c_str());
  g_portalBusy = true;
  WiFi.mode(WIFI_AP_STA);
  WiFi.begin(ssid.c_str(), pass.c_str());
  uint32_t t0 = millis();
  bool ok = false;
  while ((uint32_t)(millis() - t0) < WIFI_CONNECT_TIMEOUT_MS) {
    if (WiFi.status() == WL_CONNECTED) { ok = true; break; }
    delay(100);
  }
  if (ok) {
    prefs.putString("ssid", ssid);
    prefs.putString("pass", pass);
    Serial.printf("[配网] 连接成功并已保存，重启进入正常模式\n");
    server.send(200, "application/json; charset=utf-8", "{\"ok\":true,\"msg\":\"连接成功，设备正在重启…\"}");
    delay(800);
    ESP.restart();
  } else {
    Serial.printf("[配网] 连接失败（WiFi.status=%d）\n", (int)WiFi.status());
    WiFi.disconnect(false, false);
    g_portalFailUntil = millis() + 1600;
    server.send(200, "application/json; charset=utf-8", "{\"ok\":false,\"msg\":\"连接失败，请检查密码或信号后重试\"}");
  }
}

// 强制门户探测请求全部 302 到配网页
static void handleCaptive() {
  String loc = String("http://") + WiFi.softAPIP().toString() + "/";
  server.sendHeader("Location", loc, true);
  server.send(302, "text/plain", "");
}

static void enterPortal() {
  g_sysState = SYS_PORTAL;
  g_wifiConnected = false;
  g_portalBusy = false;
  udp.stop();
  g_remoteKnown = false;

  WiFi.mode(WIFI_AP_STA);
  WiFi.disconnect(false, false);
  delay(100);

  IPAddress ip(PORTAL_IP);
  WiFi.softAPConfig(ip, ip, IPAddress(255, 255, 255, 0));
  uint8_t mac[6] = {0};
  WiFi.macAddress(mac);
  snprintf(g_apSsid, sizeof(g_apSsid), "%s%02X%02X", AP_SSID_PREFIX, mac[4], mac[5]);
  bool apOk = (strlen(AP_PASSWORD) >= 8) ? WiFi.softAP(g_apSsid, AP_PASSWORD) : WiFi.softAP(g_apSsid);
  Serial.printf("[配网] AP 模式：热点=%s (%s) 地址=%s 密码=%s\n",
                g_apSsid, apOk ? "OK" : "FAIL",
                WiFi.softAPIP().toString().c_str(),
                strlen(AP_PASSWORD) >= 8 ? AP_PASSWORD : "(开放)");

  if (!s_portalStarted) {
    s_portalStarted = true;
    dnsServer.start(53, "*", WiFi.softAPIP());
    server.on("/", HTTP_GET, handleRoot);
    server.on("/scan", HTTP_GET, handleScan);
    server.on("/connect", HTTP_POST, handleConnect);
    server.on("/generate_204", HTTP_GET, handleCaptive);            // Android
    server.on("/gen_204", HTTP_GET, handleCaptive);
    server.on("/hotspot-detect.html", HTTP_GET, handleCaptive);     // iOS/macOS
    server.on("/library/test/success.html", HTTP_GET, handleCaptive);
    server.on("/connecttest.txt", HTTP_GET, handleCaptive);         // Windows
    server.on("/ncsi.txt", HTTP_GET, handleCaptive);
    server.on("/fwlink", HTTP_GET, handleCaptive);
    server.onNotFound(handleCaptive);
    server.begin();
  }
}

/* ================= WiFi 连接 / 在线 ================= */
static void startConnect() {
  g_sysState = SYS_CONNECTING;
  g_connectStart = millis();
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(g_savedSsid, g_savedPass);
  Serial.printf("[WiFi] 连接 \"%s\" ...\n", g_savedSsid);
}

static void goOnline() {
  g_sysState = SYS_ONLINE;
  g_wifiConnected = true;
  g_lostAt = 0;
  g_remoteKnown = false;
  upFlush();
  WiFi.setSleep(false);
  udp.stop();
  udp.begin(UDP_RX_PORT);
  Serial.printf("[WiFi] 已连接 IP=%s，UDP 监听 %d\n", WiFi.localIP().toString().c_str(), UDP_RX_PORT);
}

// 在线状态下收下行 UDP：8 字节控制包切换规格，其余（<=UDP_CHUNK_BYTES 的音频块）写入播放缓冲
static void rxPoll() {
  int sz = udp.parsePacket();
  if (sz <= 0) return;
  static uint8_t pkt[UDP_CHUNK_BYTES + 160];   // 留余量兼容更大包
  int n = udp.read(pkt, sizeof(pkt));
  // 关键：WiFiUDP 只要 rx_buffer 还有剩余字节，之后 parsePacket() 会永远返回 0（卡死收包）。
  // 无论包多大，读完必须清掉残余。
  if (udp.available() > 0) udp.clear();
  g_dbgRx++;
  g_remoteIp = (uint32_t)udp.remoteIP();
  g_remotePort = udp.remotePort();
  g_remoteKnown = true;
  g_lastRxMs = millis();
  if (n == 8 && pkt[0] == AUDIO_CTRL_MAGIC0 && pkt[1] == AUDIO_CTRL_MAGIC1) {
    // 8 字节控制包：AA 55 <下行采样率档> <下行帧时长档> <上行采样率档> <上行帧时长档> 00 00
    static const uint16_t kRates[]   = {8000, 16000, 24000, 32000, 48000};
    static const uint16_t kPeriods[] = {10, 20, 40};
    if (pkt[2] < 5 && pkt[3] < 3) applyDownProfile(kRates[pkt[2]], kPeriods[pkt[3]]);
    if (pkt[4] < 5 && pkt[5] < 3) applyUpProfile(kRates[pkt[4]], kPeriods[pkt[5]]);
    char buf[24];
    snprintf(buf, sizeof(buf), "D%d U%d", (int)(g_dnRate / 1000), (int)(g_upRate / 1000));
    setOsd(buf);
    return;
  }
  if (n > 0) ringPush(pkt, (size_t)n);
}

// 从同一 socket（源端口 5005）回发麦克风帧：一帧拆成多块（带 B1/块号/总块数 头），
// 每次 loop 只发一块，避免一帧多包连发把 WiFi 发送缓冲打爆造成丢包
static void txPoll() {
  if (!g_remoteKnown) return;
  static uint8_t frame[AUDIO_MAX_FRAME_BYTES];
  static uint8_t out[UDP_CHUNK_BYTES];
  static uint16_t s_len = 0, s_chunks = 0, s_next = 0, s_fb = 0;

  if (s_fb != g_upBytes) {      // 规格变了，丢弃未发完的旧帧
    s_len = 0; s_chunks = 0; s_next = 0; s_fb = 0;
  }
  if (s_next >= s_chunks) {
    uint16_t fb = g_upBytes;
    if (fb == 0 || fb > AUDIO_MAX_FRAME_BYTES) return;
    if (!upPopFrame(frame, fb)) return;
    s_len = fb;
    s_chunks = (uint16_t)((fb + UP_CHUNK_PAYLOAD - 1) / UP_CHUNK_PAYLOAD);
    s_next = 0;
    s_fb = fb;
  }
  uint16_t idx = s_next;
  size_t off = (size_t)idx * UP_CHUNK_PAYLOAD;
  size_t n = s_len - off;
  if (n > UP_CHUNK_PAYLOAD) n = UP_CHUNK_PAYLOAD;
  out[0] = UP_CHUNK_MAGIC;
  out[1] = (uint8_t)idx;
  out[2] = (uint8_t)s_chunks;
  out[3] = 0;
  memcpy(out + UP_CHUNK_HDR_LEN, frame + off, n);
  IPAddress ip((uint32_t)g_remoteIp);
  uint16_t port = g_remotePort;
  udp.beginPacket(ip, port);
  udp.write(out, n + UP_CHUNK_HDR_LEN);
  if (udp.endPacket() == 0) g_dbgTxErr++;
  g_dbgUdp++;
  s_next++;
}

/* ================= 按键处理（逻辑对齐原版） ================= */
static void handleButtons(uint32_t now) {
  btnBoot.poll(now);
  btnVolUp.poll(now);
  btnVolDown.poll(now);

  // 音量+：短按 +10，长按 100
  if (btnVolUp.takeClick())   setVolume(g_volume + VOLUME_STEP);
  if (btnVolUp.takeLong())    setVolume(100);
  // 音量-：短按 -10，长按 0（静音）
  if (btnVolDown.takeClick()) setVolume(g_volume - VOLUME_STEP);
  if (btnVolDown.takeLong())  setVolume(0);

  // BOOT：启动/未联网时短按 = 清 WiFi 配置进配网；联网后短按 = 开/关麦克风上行；长按 = 清 WiFi 配置重启
  if (btnBoot.takeClick()) {
    if (g_sysState == SYS_ONLINE) {
      g_uplinkOn = !g_uplinkOn;
      upFlush();
      setOsd(g_uplinkOn ? "MIC ON" : "MIC OFF");
      Serial.printf("[按键] 麦克风上行 %s\n", g_uplinkOn ? "开" : "关");
    } else {
      clearWifiAndRestart("未联网时短按 BOOT");
    }
  }
  if (btnBoot.takeLong()) {
    clearWifiAndRestart("长按 BOOT");
  }
}

/* ================= setup / loop ================= */
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println("===== NetSpeaker 网络音响启动 =====");

  btnBoot.begin();
  btnVolUp.begin();
  btnVolDown.begin();

  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
  Wire.setClock(400000);
  g_oledOk = oled.begin(SSD1306_SWITCHCAPVCC, OLED_I2C_ADDR, true, false);
  if (g_oledOk) {
    oled.setRotation(2);  // 原厂屏 flip_x/flip_y = true，即旋转 180°
    oled.clearDisplay();
    oled.display();
  } else {
    Serial.println("[OLED] 未检测到 SSD1306（0x3C），跳过显示");
  }

  prefs.begin("netspeaker", false);
  g_volume = prefs.getUChar("vol", DEFAULT_VOLUME);
  if (g_volume > 100) g_volume = 100;
  String ssid = prefs.getString("ssid", "");
  String pass = prefs.getString("pass", "");
  ssid.toCharArray(g_savedSsid, sizeof(g_savedSsid));
  pass.toCharArray(g_savedPass, sizeof(g_savedPass));
  Serial.printf("[配置] WiFi=\"%s\" 音量=%d\n", g_savedSsid[0] ? g_savedSsid : "(未配网)", (int)g_volume);

  g_audioOk = audioInit();
  Serial.printf("[音频] I2S 初始化%s，默认 下行 %dHz %dms / 上行 %dHz %dms\n",
                g_audioOk ? "成功" : "失败",
                (int)g_dnRate, (int)g_dnPeriod, (int)g_upRate, (int)g_upPeriod);

  xTaskCreatePinnedToCore(ledTask, "led", 3072, nullptr, 2, nullptr, 1);
  xTaskCreatePinnedToCore(oledTask, "oled", 4096, nullptr, 1, nullptr, 1);
  if (g_audioOk) {
    xTaskCreatePinnedToCore(spkTask, "spk", 4096, nullptr, 5, nullptr, 1);
    xTaskCreatePinnedToCore(micTask, "mic", 4096, nullptr, 4, nullptr, 0);
  }

  if (g_savedSsid[0] == '\0') {
    enterPortal();
  } else {
    startConnect();
  }
}

void loop() {
  uint32_t now = millis();
  g_dbgLoop++;
  static uint32_t dbgT = 0, dbgL = 0, dbgM = 0, dbgU = 0, dbgD = 0, dbgE = 0, dbgR = 0;
  if ((uint32_t)(now - dbgT) >= 5000) {
    Serial.printf("[状态] 下行 %dHz/%dms 上行 %dHz/%dms | loop=%u/s mic=%u/s udp=%u/s rx=%u/s txErr=%u ringDrop=%u rssi=%d\n",
                  (int)g_dnRate, (int)g_dnPeriod, (int)g_upRate, (int)g_upPeriod,
                  (unsigned)((g_dbgLoop - dbgL) / 5), (unsigned)((g_dbgMic - dbgM) / 5),
                  (unsigned)((g_dbgUdp - dbgU) / 5), (unsigned)((g_dbgRx - dbgR) / 5),
                  (unsigned)((g_dbgTxErr - dbgE) / 5), (unsigned)(g_dbgDropNoRoom - dbgD), (int)WiFi.RSSI());
    dbgT = now; dbgL = g_dbgLoop; dbgM = g_dbgMic; dbgU = g_dbgUdp; dbgD = g_dbgDropNoRoom; dbgE = g_dbgTxErr; dbgR = g_dbgRx;
  }
  handleButtons(now);

  uint8_t st = g_sysState;
  if (st == SYS_PORTAL) {
    g_portalBusy = (WiFi.softAPgetStationNum() > 0);
    dnsServer.processNextRequest();
    server.handleClient();
  } else if (st == SYS_CONNECTING) {
    if (WiFi.status() == WL_CONNECTED) {
      goOnline();
    } else if ((uint32_t)(now - g_connectStart) > WIFI_CONNECT_TIMEOUT_MS) {
      Serial.println("[WiFi] 连接超时，进入配网模式");
      enterPortal();
    }
  } else if (st == SYS_ONLINE) {
    if (WiFi.status() == WL_CONNECTED) {
      if (!g_wifiConnected) {
        g_wifiConnected = true;
        g_lostAt = 0;
        WiFi.setSleep(false);
        Serial.println("[WiFi] 重新连接成功");
      }
      rxPoll();
      txPoll();
    } else {
      if (g_wifiConnected) {
        g_wifiConnected = false;
        g_lostAt = now;
        g_lastReconnectTry = now;
        Serial.println("[WiFi] 连接断开，开始重连");
      }
      if ((uint32_t)(now - g_lostAt) > WIFI_LOST_TIMEOUT_MS) {
        Serial.println("[WiFi] 掉线超时，进入配网模式");
        enterPortal();
      } else if ((uint32_t)(now - g_lastReconnectTry) > 3000) {
        g_lastReconnectTry = now;
        WiFi.reconnect();
      }
    }
  }
  delay(1);
}
