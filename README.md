# ESP32S3-NetSpeaker
 小智 AI 玩腻了？？快把你的 ESP32-S3 改造成一套完整的局域网网络音响系统。
# NetSpeaker 🎵

**感谢抖音[赛博太白](https://github.com/TranBinh2311/xiaozhi-deskemoji-gesture-music-taibai)送我的这一块用料豪华的ESP32S3板子**

**把你的 ESP32-S3 改造成一套完整的局域网网络音响系统。**

![Platform](https://img.shields.io/badge/平台-ESP32--S3-informational)
![Firmware](https://img.shields.io/badge/固件-Arduino-00979D)
![PC](https://img.shields.io/badge/电脑端-Windows%20%7C%20Python%203-3776AB)
![Transport](https://img.shields.io/badge/传输-UDP%205005%20%7C%2016bit%20PCM-orange)

一块 ESP32-S3，再加一个麦克风、一个功放、一块 OLED、一颗 RGB 灯，就能变成：

- 🖥️ **电脑的网络扬声器**：电脑上放什么，板子上的喇叭就响什么（走局域网，不占蓝牙，不挑音响品牌）。
- 🎤 **电脑的网络麦克风**：板子上的 INMP441 采到的声音实时回传给电脑；配合虚拟声卡（VB-CABLE），微信 / 腾讯会议 / OBS 里就会多出一个"网络麦克风"。
- 📶 **开箱配网**：首次上电自动开热点，手机连上选 WiFi 就行，不用改代码。
- 🔧 **上下行规格独立可调**：采样率 8/16/24/32/48 kHz、帧时长 10/20/40 ms，**运行时切换，不用重烧固件**。
- 💡 **完整灯语 + OLED 状态屏 + 四颗按键**，对齐原板逻辑。

> **如果你玩腻了 XiaoZhi AI（小智 AI），不如把你的 ESP32-S3 刷成一台网络音响。**

---

## 📖 故事是这样的

小智 AI 很酷：能聊天、能唤醒、能思考人生。
但聊久了总会有那么一个瞬间——你只是想让它，安安静静地，放首歌。

于是我们把小智的壳拆了，把"对话"换成了"声音搬运工"：
电脑上的声音经 UDP 飞去板子，板子上的麦克风又把声音送回来。
没有云端、没有账号、没有订阅，只有你家的路由器和你自己的声音。

一句话：**在局域网里，让 ESP32-S3 当一个正经的音频设备。**

---

## ✨ 它都能干什么

| 功能 | 说明 |
|---|---|
| 电脑 → 音响 | WASAPI 环回抓取电脑正在播放的声音（可选任意输出设备或跟随系统默认），编码成 16bit 单声道 PCM，UDP 5005 发给板子，MAX98357A 直接出声；电脑本机照常出声 |
| 音响 → 电脑 | 接收板子 INMP441 的回传 PCM，可回放到指定输出设备（比如虚拟声卡）或存成 wav |
| 运行时可调规格 | 上行（麦克风→电脑）、下行（电脑→音响）各自独立选择采样率与帧时长，切换即时生效 |
| 首次配网门户 | 仿小智固件的 WiFi 登录页：板子开热点 `NetSpeaker-XXXX`，手机浏览器选 WiFi、输密码，保存重启 |
| 完整灯语 | 单颗 WS2812 表达启动 / 配网 / 联网 / 掉线 / 上下行音频流 / 麦克风关闭 / 错误等状态 |
| OLED 状态屏 | SSD1306 128×64 显示 WiFi 配网信息、板子 IP、音量、麦克风开关、当前下行/上行规格 |
| 四颗按键 | 复位 / BOOT / 音量+ / 音量-，接法与逻辑对齐原厂固件（赛博太白 ESP32-S3N16R8-Emoji） |
| 系统托盘 | 电脑端关闭 / 最小化即收进托盘，后台继续传声音；右键菜单可快捷连接/断开/退出 |

---

## 🧰 硬件清单

以原板 **赛博太白 ESP32-S3N16R8-Emoji**（ESP32-S3，16MB Flash + 8MB PSRAM）为例：

| 器件 | 型号 | 说明 |
|---|---|---|
| 主控 | ESP32-S3（16MB Flash） | 原板板载 |
| 麦克风 | INMP441 | I2S 数字麦，只取左声道 |
| 功放 | MAX98357A | I2S 数字功放，直推小喇叭 |
| 屏幕 | SSD1306 128×64 | I2C，地址 0x3C |
| 灯 | WS2812 | 单颗 RGB，GPIO48 |
| 按键 | ×4 | 复位(EN)、BOOT(GPIO0)、音量+(GPIO40)、音量-(GPIO39) |
| 喇叭 | 任意小喇叭 | 接 MAX98357A 输出 |
| 虚拟声卡（可选） | VB-CABLE | 想让板子麦克风变成"系统麦克风"时装它 |

### 引脚接线

| 器件 | 信号 | ESP32-S3 |
|---|---|---|
| INMP441 麦克风 | SCK / WS / SD | GPIO5 / GPIO4 / GPIO6 |
| INMP441 麦克风 | L/R | 接 GND（选左声道） |
| MAX98357A 功放 | BCLK / LRC / DIN | GPIO15 / GPIO16 / GPIO7 |
| MAX98357A 功放 | GAIN / SD | GND / 3.3V（常使能） |
| SSD1306 OLED | SDA / SCL | GPIO41 / GPIO42 |
| WS2812 | DIN | GPIO48 |
| 按键 | BOOT / 音量+ / 音量- | GPIO0 / GPIO40 / GPIO39（低有效，内部上拉） |

> 舵机引脚（GPIO11 / GPIO12）保持不动、不初始化。完整核实过程与原始出处见 [`docs/引脚表.md`](docs/引脚表.md)。

---

## 🚀 快速开始

### 1. 烧录固件

用 Arduino IDE 或 arduino-cli 均可。

- 开发板核心：**esp32 by Espressif 3.3.x**（本项目在 3.3.0 上编译验证）
- 依赖库：**Adafruit SSD1306**、**Adafruit GFX Library**
- 开发板选项：`FlashSize=16M`、`PartitionScheme=app3M_fat9M_16MB`、`PSRAM=disabled`

arduino-cli 一条龙：

```bash
FQBN="esp32:esp32:esp32s3:FlashSize=16M,PartitionScheme=app3M_fat9M_16MB,PSRAM=disabled"
arduino-cli compile --fqbn "$FQBN" --build-path build firmware/NetSpeaker
arduino-cli upload  -p COM16 --fqbn "$FQBN" --input-dir build
```

> ⚠️ 烧录会覆盖原厂分区表（app 分区 3MB）。烧之前先用 esptool 整片备份一把原厂固件，后悔了还能滚回去。

### 2. 首次配网

1. 上电，板子没有保存过 WiFi → 蓝灯慢呼吸，OLED 显示 `WiFi Setup / NetSpeaker-XXXX / 192.168.4.1`。
2. 手机连热点 **`NetSpeaker-XXXX`**，密码 **`12345678`**（XXXX 为 MAC 后四位）。
3. 手机一般会自动弹出登录页；没弹就浏览器打开 `http://192.168.4.1`。
4. 选你家的 2.4GHz WiFi → 输密码 → 连接。成功后自动保存并重启。
5. 重启后黄灯慢闪（连接中）→ 连上后进入待机（绿灯微亮），OLED 显示板子 IP。

换 WiFi 或重置：**长按 BOOT 约 1.5 秒**，清凭据重启进配网。

### 3. 电脑端软件

**方式 A（推荐，免装 Python）**：直接双击 `pc/dist/NetSpeakerPC.exe`（Windows 10/11 x64，约 27MB）。

**方式 B（源码运行）**：

```bash
pip install soundcard numpy
python pc/NetSpeakerPC.py
```

打开后：

1. 填板子 IP（OLED 上能看到，比如 `192.168.10.9`）→ 点 **连接**。
2. 「采集来源」选你电脑正在出声的那个输出设备（或"跟随系统默认输出"）。
3. 「音频规格」里按需调整 **电脑→音响** 和 **麦克风→电脑** 两行规格。
4. 「回放设备」选麦克风声音往哪儿放：不选 = 只统计/存 wav；选扬声器 = 会啸叫（慎选）；选 VB-CABLE 的 `CABLE Input` = 变成系统麦克风。

命令行也能跑（源码与 exe 通用）：

```bash
NetSpeakerPC.exe --list                                    # 列出所有输出设备
NetSpeakerPC.exe --no-gui --board 192.168.10.9 --duration 60 --recv uplink.wav
NetSpeakerPC.exe --no-gui --board 192.168.10.9 \
    --down-rate 16000 --down-period 20 --up-rate 48000 --up-period 40 --duration 60
NetSpeakerPC.exe --no-gui --board 192.168.10.9 --mic-out "CABLE Input"
```

### 4. 想让板子麦克风当"系统麦克风"？

Windows 不允许用户态程序凭空造一个录音设备，所以要先装个免费虚拟声卡（**VB-CABLE**，装完重启电脑）。
然后在软件里把「回放设备」选成 `CABLE Input (VB-Audio Virtual Cable)`。
系统的录音设备里会多出 `CABLE Output`——微信、会议软件、OBS 选它当麦克风即可。

---

## 🎚️ 音频规格：上下行各玩各的

16bit / 单声道 PCM，上下行**各自独立**选择，改完电脑端会通过控制包同步给板子，实时生效：

| 采样率 | 码率 | | 帧时长 | 帧率 |
|---|---|---|---|---|
| 8 kHz | 128 kbps | | 10 ms | 100 帧/秒 |
| 16 kHz（默认） | 256 kbps | | 20 ms（默认） | 50 帧/秒 |
| 24 kHz | 384 kbps | | 40 ms | 25 帧/秒 |
| 32 kHz | 512 kbps | | | |
| 48 kHz | 768 kbps | | | |

- 下行（电脑→音响）偏稳定：16k/20ms 人声够用，48k/40ms 音质拉满。
- 上行（麦克风→电脑）偏实时：16k/10ms 延迟低，48k/40ms 底噪表现更好（是的，和你的嗓门没关系，和采样时钟有关系）。
- OLED 标题实时显示当前选择：`NetSpeaker D16 U16`（D=下行 kHz，U=上行 kHz）。

---

## 🎛️ 按键与灯语

### 按键（对齐原板）

| 按键 | GPIO | 动作 | 行为 |
|---|---|---|---|
| 复位 | 硬件 EN | 短按 | 硬重启 |
| 音量+ | GPIO40 | 短按 / 长按 | +10 / 直接 100 |
| 音量- | GPIO39 | 短按 / 长按 | -10 / 直接 0（静音） |
| BOOT | GPIO0 | 已联网短按 | 开/关麦克风上行（关闭时紫灯常亮） |
| BOOT | GPIO0 | 未联网短按 / 任意时长按 | 清 WiFi 凭据并重启进配网 |

### 灯语

优先级从高到低：错误/启动 > 配网 > 连接 WiFi > 掉线 > 上行流 > 下行播放 > 麦克风关闭 > 待机

| 状态 | 灯语 |
|---|---|
| 启动 | 白常亮 |
| 配网·等手机 | 蓝慢呼吸 |
| 配网·手机已连上 / 配置中 | 蓝快闪 |
| 配网失败 | 红双闪 |
| 连接 WiFi 中 | 黄慢闪 |
| WiFi 掉线重连中 | 黄急闪 |
| 待机（已联网、无音频） | 绿微亮常亮 |
| 仅下行播放 | 绿呼吸 |
| 仅上行麦克风推流 | 青常亮 |
| 上下行同时 | 青绿交替 |
| 麦克风关闭（联网空闲时） | 紫常亮 |
| 错误（如 I2S 初始化失败） | 红常亮 |

---

## 📡 协议速览（想自己写客户端看这里）

- **UDP 5005**：板子在此端口收下行；上行从**同一个 5005 端口**回给最近一次下行包的来源地址（同源同端口，Windows 防火墙当回包放行，不用加规则）。
- **规格同步**：电脑端发 8 字节控制包

  ```
  AA 55 <下行率档> <下行帧档> <上行率档> <上行帧档> 00 00
  ```

  率档 0..4 = 8/16/24/32/48 kHz；帧档 0..2 = 10/20/40 ms。板子只重配对应那一路 I2S。
- **分包**：单个 UDP 包 ≤ 1200 字节。大帧（如 48k/40ms 一帧 3840 字节）自动拆成多包。
- **上行块头**：每个上行包前 4 字节为 `B1 <块序号> <总块数> <保留>`。丢块 / 乱序 → 电脑端整帧丢弃并对齐到下一个块 0，防止字节错位变成"沙沙"声。

完整协议细节、电脑端缓冲与踩坑记录见 [`docs/说明.md`](docs/说明.md)。

---

## 🗂️ 项目结构

```
.
├── firmware/NetSpeaker/     # Arduino 固件
│   ├── NetSpeaker.ino       # 主逻辑：配网 / 按键 / 灯语 / I2S / UDP
│   ├── config.h             # 引脚、音频、网络、按键宏（改配置先看它）
│   ├── buttons.h            # 四键扫描
│   ├── led_lang.h           # 单颗 WS2812 灯语
│   └── portal_page.h        # 配网登录页 HTML
├── pc/
│   ├── NetSpeakerPC.py      # 电脑端源码（GUI + CLI + 托盘）
│   └── dist/NetSpeakerPC.exe# 打包好的单文件软件
├── tools/
│   └── pc_client.py         # 零依赖 UDP 测试客户端（发测试音 / 裸收）
└── docs/
    ├── 说明.md              # 使用、协议、修复记录
    └── 引脚表.md            # 原始引脚/按键核实表
```

---

## 🕳️ 踩过的坑（都填了，留个纪念）

1. **Arduino `NetworkUDP::parsePacket()` 的静默卡死**：底层读缓冲固定 1460 字节，只要上一包没被 `read()` 读完，`parsePacket()` 就永远返回 0。曾经一帧 1280 字节直接把板子"堵死"→ 现在两端统一按 ≤1200 字节分包 + 读完 `udp.clear()` 兜底。
2. **"只有 48kHz/40ms 不卡"之谜**：`soundcard` 的 WASAPI 缓冲区大小 = `blocksize`。之前按网络帧长（10/20ms）设设备缓冲，等于让音频设备每 10ms 就赌一次命，必然欠载/溢出。改成固定 200ms 设备缓冲 + 回放抖动缓冲（预缓冲 80ms）+ `timeBeginPeriod(1)` 后，全档位 0 欠载。
3. **一帧 4 个包连发打爆 WiFi 发送缓冲**：固件改成每个 loop 只发一块，配合块头 `B1` 重组。
4. **装修工地般的底噪**：INMP441 有直流偏置 + 低频隆隆声，固件加 20Hz 一阶高通后安静多了（安静环境下 16k/20ms 的 RMS ≈ 4.6）。
5. **OLED 文字跑出屏幕**：统一 20 字符（约 120px）截断，长文案全缩短。

---

## ❓ FAQ

**板子连上了没声音？**
先看软件状态区有没有 `采集正常`，再确认「采集来源」选的是电脑实际出声的输出设备；还不行就确认板子音量没被按到 0。

**麦克风回放有回授啸叫？**
回放设备别选当前正在放音的扬声器。要当系统麦克风，请用 VB-CABLE 的 `CABLE Input`。

**能不能不烧原板，接普通 ESP32-S3？**
可以，按 `config.h` 改引脚即可；用原板的好处是按键、OLED、灯都现成的。

**能不能连手机？**
本项目电脑端只有 Windows 版；协议很简单（裸 UDP + PCM），想写安卓/iOS 客户端欢迎 PR。

**会不会和原厂小智固件冲突？**
不会，烧录只是覆盖了 Flash；事先做好整片备份就能随时滚回去。

---

## 🙏 致谢

- [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) 以及 `xiaozhi-deskemoji-taibai` / `nomifun-xiaozhi-yuntai` 两个板级仓库：原板引脚、按键和配网交互的参考来源
- [soundcard](https://github.com/bastibe/SoundCard)：Windows WASAPI 环回与回放的 Python 库
- [Adafruit SSD1306 / GFX](https://github.com/adafruit)：OLED 驱动
- 以及每一位曾经盯着串口日志怀疑人生的嵌入式玩家

---

*本项目与上述第三方项目无隶属关系，仅出于个人折腾与分享。*
