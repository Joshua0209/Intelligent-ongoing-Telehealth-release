# Track A UNO 韌體與 Wokwi 模擬

同一份 `src/main.cpp` 同時用於實機與 Wokwi。序列協定 v2 的欄位與語義以[規格](../../docs/track-a/spec.md#usb-序列協定-v2)為準。目前韌體版本 0.5.1，`sensor_revision` 為 `dht22-ldr-gp2y-mq7-max4466-r5`。0.5.0 用的是 MAX9814 麥克風（`…max9814-r4`），0.5.1 起改為 MAX4466，兩者的 `sound_raw` 不能直接比較（見下方麥克風一節）。

| 建置 | 採樣間隔 | 用途 |
|---|---|---|
| `uno-fast` | 5 秒 | Wokwi 模擬、現場展示 |
| `uno-field` | 60 秒 | 長時間紀錄 |

| 感測器 | UNO 腳位 | 備註 |
|---|---|---|
| DHT22（Grove 溫濕度模組） | `A0` | 當數位腳讀單線資料；兩次讀取不得短於 2 秒（`static_assert` 檢查）。Grove 模組板上已有 5 kΩ 上拉與 100 nF 去耦（[原廠模組圖](https://files.seeedstudio.com/wiki/Grove-Temperature_and_Humidity_Sensor_Pro/res/TemperatureHumidiy%20Pro%20Schematic.pdf)），不必再接；若拿到的是四腳裸件，DATA 與 5V 之間要接 10 kΩ 上拉（跨接在兩腳之間，不是串在訊號線上）。 |
| 光感測器 | `A1` | 類比輸出，輸出未校正的 0–1023 ADC。完整模組的類比輸出直接接 `A1`；若拿到的是兩腳光敏電阻，要再接一顆固定電阻分壓，`A1` 接兩者的中點。 |
| 粉塵感測器（Sharp GP2Y1010AU0F，套件的「PM2.5 感測器」） | `A2`（Vo）、`D2`（LED 控制，開漏驅動） | 輸出 `dust_raw`：未校正 ADC 0–1023（粉塵（未校正 ADC）），**不是** µg/m³，也不是 PM2.5 質量濃度。 |
| 一氧化碳模組（MQ-7） | `A3`（AO） | 輸出 `co_raw`：未校正 ADC 0–1023，**不是** ppm，也不是 CO 濃度。`DO` 不接。AO 模組已帶負載電阻，不必再加。 |
| 麥克風放大器（MAX4466 模組，自備） | `A4`（OUT） | 輸出 `sound_raw`：一個 256 次取樣視窗的交流成分 RMS，未校正 ADC，**不是** dB、不是 dB SPL、不是音量計。不錄音。VCC 接 5V、GND 接 GND，OUT 直接接 `A4`（不要串隔直電容，ADC 要保留模組輸出的直流偏壓）。模組只有這三隻腳，增益由背面的微調電阻決定（沒有 AGC）。 |

### 粉塵感測器

> 套件清單與照片只寫「PM2.5 感測器」，型號 GP2Y1010AU0F 是依照片推定。接線前先確認實物上的型號標示，並對照該型號的資料手冊；腳位順序或電壓不同時不要通電。

接線（腳位編號與電路依[資料手冊第 5 頁 Fig. 1](https://global.sharp/products/device/lineup/data/pdf/datasheet/gp2y1010au_e.pdf#page=5)）：

| 感測器腳位 | 接到 |
|---|---|
| 1 V-LED | 經 150 Ω 電阻接 5V |
| 1 V-LED 與 2 LED-GND 之間 | 220 µF 電解電容：長腳（正極）接 Pin 1，也就是 150 Ω 之後；條紋側（負極）接 Pin 2。靠近感測器放 |
| 2 LED-GND | GND |
| 3 LED（控制） | UNO `D2`，開漏驅動：`LOW` = LED 亮，熄燈時放開成輸入（高阻抗），不輸出 `HIGH` |
| 4 S-GND | GND |
| 5 Vo | UNO `A2` |
| 6 Vcc | 5V，直接接 5V 軌，不經 150 Ω 電阻 |

150 Ω 與 220 µF 只用在 LED 這一路（Pin 1）。若用的是轉接板，先確認板上是否已有這兩個零件，已有就不要再接一份。電解電容有極性，反接會損壞電容。

韌體依資料手冊的 Fig. 1 與 Fig. 2 驅動與取樣：`D2` 拉低讓 LED 亮 0.32 ms（規格 0.32 ± 0.02 ms），亮燈後約 0.28 ms 取樣 Vo，每 10 ms 一個脈衝。資料手冊把 LED 腳標為開漏輸入，所以熄燈時 `D2` 改成輸入（高阻抗，不開內部上拉），不是輸出 `HIGH`。`analogRead()` 會等到轉換結束，UNO 預設的 ADC 要約 112 µs，LED 會因此多亮到約 0.43 ms；所以韌體在亮燈後 264 µs 直接啟動 ADC 轉換（ADC 在啟動後約 12 到 20 µs 取樣，落在 0.28 ms 附近），0.32 ms 時放開 `D2`，轉換在 LED 熄滅之後才結束。脈衝寬度只在 AVR 模擬器上量過（LED 亮約 0.32 到 0.33 ms），沒有在實機用示波器或邏輯分析儀確認。每筆 `sample` 取 `kDustReadings`（10）次讀數的平均，約佔 100 ms，`static_assert` 限制它不超過採樣間隔的 10%。輸出沒有換算，換算與校正需要參考儀器，這個專案不做。

### 一氧化碳模組

> MQ-7 不在課程器材清單上，接線前先確認模組上的型號標示與腳位。

常見的 4 腳模組：VCC 接 5V、GND 接 GND、AO 接 UNO `A3`，`DO`（比較器的數位輸出）不接。韌體每筆 `sample` 讀一次 `A3`，沒有平均，也沒有預熱期的 `null`。

限制：模組的加熱器固定接 5V（不能由 GPIO 供電），資料手冊為了得到 ppm 準確度會讓加熱器在 5V 與 1.4V 之間輪替，這裡沒有；通電後最初幾分鐘讀值會漂移，第一次使用還需要很長的預燒；`co_raw` 只是未校正的原始 ADC。**它不是 CO 警報器，也不是安全裝置。**

### 麥克風放大器（MAX4466）

> MAX4466 不在課程器材清單上（自備），接線前先確認模組上的型號標示與腳位。以下接法 2026-12-13 起在兩組實機運作；增益、削波與對聲音的反應沒有測試。

常見的 Adafruit 型 MAX4466 模組（Adafruit 1063）：VCC 接 5V（供電範圍 2.4 到 5 V）、GND 接 GND、OUT 接 UNO `A4`，只有這三隻腳，沒有 GAIN 或 A/R。增益由背面的微調電阻設定，範圍 25 倍到 125 倍，沒有 AGC。輸出是疊在 VCC/2 直流偏壓上的交流訊號，接 5V 時約 2.5 V，安靜時 `analogRead` 約 512，輸出可擺到電源軌。Adafruit 的說明建議接 UNO 的 3.3V 腳，因為那是最「安靜」的電源；這裡接 5V，與其他模組共用電源軌，也與 Wokwi 一致（Wokwi 的 UNO 沒有 3.3V 腳）。改接 3.3V 會讓偏壓變成約 1.65 V，**沒有測試**，圖與測試也要一起改。

韌體每筆 `sample` 連續做 256 次 `analogRead(A4)`（預設 ADC 預分頻下每次約 104 µs，整個視窗約 27 ms，`static_assert` 限制它不超過採樣間隔的 10%），每個讀數減去這個視窗的平均值，取均方根後四捨五入成整數，就是 `sound_raw`（0–1023；輸出以約 2.5 V 為中心、最大擺幅到電源軌，所以 RMS 實際約不超過 512）。減去視窗平均就把直流偏壓去掉了。**不錄音：** 視窗平均與各個取樣值都不送出也不保存，每個間隔只送出這一個數字，沒有任何音訊被錄製、儲存或傳輸。

限制：`sound_raw` 是未校正的 ADC 計數，**不是** dB、不是 dB SPL、不是 dBA，也**不是**音量計，沒有對聲壓校正。它的大小取決於微調電阻的位置：轉動微調電阻會改變整條曲線的尺度，所以調好之後不要再轉（Adafruit 提醒微調電阻很脆弱，轉到底會損壞，要輕轉），也不要拿不同增益設定下的讀值互相比較。聲音大到輸出碰到電源軌（削波）時，RMS 不再隨聲音增加；沒有 AGC，所以大聲之後不會有增益緩慢恢復的現象（放大器在到達電源軌之前是線性放大 [INFERENCE]，這一點尚未實機驗證）。取樣視窗約 27 ms 只是這一刻的一小段，不是一整個採樣間隔的平均。

換麥克風的影響：韌體 0.5.0 用的是 MAX9814（有 AGC），0.5.1 起改為 MAX4466，`sensor_revision` 由 `…max9814-r4` 改為 `…max4466-r5`。兩者的偏壓（約 1.25 V 對約 2.5 V）、增益機制與壓縮行為都不同，同一個 `sound_raw` 數字不是同一個尺度，跨版本的聲音曲線不要接在一起比較。

未採用：INMP441（I2S 數位麥克風）：UNO（ATmega328P）沒有 I2S 週邊，它的 5 V 輸出也超過 INMP441 的 3.3 V 絕對最大值。KY-037 的 AO 是沒有放大的原始麥克風訊號（94 dB SPL 約只有 2 個 ADC 計數的峰值），裸的 0284F 駐極體麥克風膠囊則需要偏壓電阻與前級放大，兩者對 10 位元 ADC 都太弱。MAX9814 是上一版（韌體 0.5.0）的麥克風，已不支援。

### 上電前檢查

> `diagram.json` 用的是全尺寸麵包板（電源軌孔號用到 `bp.50`），課程器材清單第 8 頁照片裡的是 30 欄的短板。實機照各感測器的連線表接，不照圖上的孔號。

1. 拔掉 USB。
2. 用電表的通斷檔確認各模組的 5V、GND 分別通到 UNO 的 `5V`、`GND`，而且 5V 與 GND 之間沒有持續導通（短路）。
3. 若電源軌中間不通（有些麵包板的電源軌在中間斷開），用跳線把同極的兩段接起來。
4. 粉塵感測器的 220 µF 是電解電容：長腳（正極）接 Pin 1，條紋側（負極）接 Pin 2，反接會損壞電容。Pin 6（Vcc）直接接 5V，150 Ω 只串在 Pin 1。
5. 以上都通過再接 USB。

## 已知問題

**排程錯誤會造成過量取樣（0.5.1）。** `lastSlotMs` 一旦超前 `millis()`，`now - lastSlotMs` 以無號數相減得到極大值，主迴圈每圈都取樣，直到 32 位元計數繞回才停。`uno-01` 在 2026-12-14 至 12-18 發生兩次，各約 35 小時、每秒約 7 筆（應為每 5 秒 1 筆）；12-22 更換電源後又發生約 6 分鐘，合計 177 萬筆。電腦重現的筆數與實際相差不到 0.03%，為何超前沒有查明。多出的樣本照常入庫，會占用遙測庫的磁碟。

修正方式是落後超過兩個間隔就重新對齊排程，[模擬](../../docs/report/data/scheduler_sim.py)中多送的樣本降為 1 筆。這個修正還沒有放進韌體；發生時重新啟動 UNO，排程就會重新對齊。

## 建置

需要 [PlatformIO Core](https://docs.platformio.org/en/latest/core/installation/)。平台與函式庫版本已在 `platformio.ini` 鎖定。

```bash
cd track-a/firmware
uvx --from platformio platformio run -e uno-fast    # 或 -e uno-field
```

產物在 `.pio/build/<env>/firmware.hex`。實機上傳：`platformio run -e uno-field -t upload`。

## Wokwi 模擬

`diagram.json` 畫的是各零件接到哪條電源軌、哪個 UNO 腳位的接線關係：UNO 的 5V、GND 接上方電源軌，兩條跳線把它們接到下方電源軌，各感測器的電源都從下方電源軌取，信號線接在與實機相同的 UNO 腳位。圖用的是全尺寸麵包板，孔號不能照抄到實機的短板上（見[上電前檢查](#上電前檢查)）：

| 零件 | 連線 |
|---|---|
| `wokwi-dht22`（DHT22 替身） | VCC → 5V 軌、GND → GND 軌、SDA → `A0` |
| `wokwi-photoresistor-sensor`（光感測器替身） | VCC → 5V 軌、GND → GND 軌、AO → `A1` |
| `chip-gp2y1010`（粉塵感測器，自訂晶片） | Vcc → 5V 軌；S-GND、LED-GND → GND 軌；Vo → `A2`；LED → `D2`；V-LED → 150 Ω 電阻 → 5V 軌 |
| `chip-cap-220uf`（220 µF 電容，自訂晶片，不模擬） | `+` → 粉塵晶片 V-LED、`-` → 粉塵晶片 LED-GND |
| `chip-max4466`（MAX4466 麥克風放大器，自訂晶片） | VCC → 5V 軌、GND → GND 軌、OUT → `A4` |
| `wokwi-gas-sensor`（MQ-7 的替身） | VCC → 5V 軌、GND → GND 軌、AOUT → `A3` |

Wokwi 沒有 Grove 模組，DHT22 與光感測器是替身。這個光敏模組模型的 ADC 是**越亮越小**（1 lux 約 985、10,000 lux 約 39）；Grove 光感測模組的方向可能相反，以實物測試為準。

**粉塵感測器**：Wokwi 沒有 GP2Y1010AU0F，所以用自訂晶片 `chips/gp2y1010.chip.c` 畫出它真正的六個腳（資料手冊順序 V-LED、LED-GND、LED、S-GND、Vo、Vcc，排成一排，和實物的接頭一樣）。模型只做一件事：LED 腳被拉低（LED 亮）時，Vo 輸出滑桿設定的電壓（`outputVolts`，預設 2.5 V，在 UNO 的 5V 參考下讀到 512）；LED 腳為高或沒人驅動時，Vo 是 0 V。LED 腳有上拉，代表感測器內部的偏壓電阻（資料手冊 Fig. 1），所以韌體放開 `D2` 就是熄燈；沒有這個上拉，Wokwi 會把沒人驅動的腳當成低電位，第一筆 `sample` 漏掉第一個脈衝，`dust_raw` 讀到 461 而不是 512（在網頁版 Wokwi 試過）。所以 `D2` 的接線與極性在模擬裡**真的會影響讀值**：拔掉 `D2` 的線，`dust_raw` 就是 0。它不模擬 Vo 的上升時間，也沒有粉塵濃度與電壓的關係；電源腳（V-LED、LED-GND、S-GND、Vcc）沒有被模型讀取，由 `tests/test_wokwi_project.py` 檢查它們的接線。

150 Ω 電阻與 220 µF 電容畫在粉塵感測器上方。電容正極（`+`）接 V-LED（150 Ω 之後），負極（`-`）接與 LED-GND 相同的 GND 軌，等同資料手冊 Fig. 1 的接法。Wokwi 不模擬電容，所以 `chips/cap-220uf.chip.c` 只負責畫出零件與極性；漏接它模擬照樣有讀值，由 `tests/test_wokwi_project.py` 檢查兩腳接對。

**麥克風放大器**：Wokwi 沒有 MAX4466，也沒有確認過任何現成的聲音感測零件，所以用自訂晶片 `chips/max4466.chip.c`，只有 `VCC`、`GND`、`OUT` 三隻腳，與實機模組一致（微調電阻沒有畫出來）。`OUT` 是 2.5 V 直流偏壓（VCC/2，電源軌 5 V）加上 1 kHz 方波，峰值由滑桿 **OUT square-wave peak amplitude (V)**（`amplitudeVolts`，0 到 2.5 V，預設 0）設定。方波的 RMS 等於它的峰值，所以韌體讀到的 `sound_raw` 約為「振幅 ÷ 5 × 1023」：預設 0 時是整個靜音的固定電壓，讀到恰好 0；1 V 約 205。這個模型**沒有增益設定，也沒有頻率響應與雜訊**，所以它只驗證「直流偏壓被扣掉、RMS 算得對、接線與腳位對」，不代表真實麥克風的行為。

**MQ-7**：`wokwi-gas-sensor` 是 Wokwi 的 MQ2 模組模型，腳位同為 VCC、GND、DOUT、AOUT，拿來當替身。預設 400 ppm 時讀到 907；這個數字屬於 MQ2 模型，不是 MQ-7 的曲線。`DOUT` 不接。

接線圖從左到右按 `A0` 到 `A4` 排列感測器。五條感測器訊號各走一條水平線道，青色 `D2` 從 UNO 上方繞到粉塵感測器。紅線是 5V，黑線是 GND，金色是電阻後方的 V-LED。移動零件時，要一併調整電源軌孔號與 `v`、`h` 走線偏移。

1. 建置晶片與韌體。晶片只需要 `uv`：`ziglang` 內含連結器，臨時下載，不會裝到全域；`./chips/build.sh` 一次建出 `gp2y1010`、`max4466` 與 `cap-220uf` 三個 `.wasm`（已被 `.gitignore` 排除）。`wokwi.toml` 指向 `.pio/build/uno-fast/firmware.hex` 與 `chips/*.chip.wasm`。
   ```bash
   cd track-a/firmware
   ./chips/build.sh
   uvx --from platformio platformio run -e uno-fast
   ```
2. 用 [Wokwi for VS Code](https://docs.wokwi.com/vscode/getting-started) 開啟本資料夾，執行 **Wokwi: Start Simulator**。保持模擬分頁可見，否則模擬可能暫停。
3. 點選 DHT22 調整溫濕度，點選光敏模組調整亮度，點選粉塵晶片拖曳 **Vo while the LED is on (V)** 滑桿。每 5 秒應出現一行 `sample`，對應的欄位會隨之改變（滑桿 5 V 時 `dust_raw` 是 1023）。
4. `wokwi.toml` 開了 `rfc2217ServerPort = 4000`，收集程序可直接接上：
   ```bash
   telehealth-edge collect --port rfc2217://localhost:4000 --origin simulation --clock synced
   ```
   收集程序連上時模擬已在運行，不會看到 `boot` 行；連上後重啟模擬，才會取得韌體版本與採樣間隔。

網頁版 Wokwi（<https://wokwi.com/projects/new/arduino-uno>）也能用，但專案檔要手動放進去：把 `diagram.json` 貼進 `diagram.json` 分頁，`src/main.cpp` 貼進 `sketch.ino`，新增 `libraries.txt`（兩行：`DHT sensor library`、`Adafruit Unified Sensor`），再用藍色 **+** 的 **Custom Chip** 分別建立名為 `gp2y1010`、`max4466` 與 `cap-220uf` 的晶片，把 `chips/<名稱>.chip.json` 與 `chips/<名稱>.chip.c` 貼進各自建立的兩個檔案。網頁版會自己編譯晶片，不需要 `./chips/build.sh`。

### 自動場景

`scenarios/sensor-changes.yaml` 檢查 `boot` 行（韌體 0.5.1）、第一筆 `sample`（含 `dust_raw`、`co_raw` 與 `sound_raw`），並以 `set-control` 改變溫度、濕度、亮度、粉塵晶片的輸出電壓與麥克風晶片的振幅後等待對應的輸出。需要 [Wokwi CLI](https://docs.wokwi.com/wokwi-ci/cli-installation) 與 [CI token](https://wokwi.com/dashboard/ci)：

```bash
export WOKWI_CLI_TOKEN=...
wokwi-cli . --scenario scenarios/sensor-changes.yaml --timeout 60000
```

`wait-serial` 只比對文字，所以光線只檢查「暗處的 ADC 以 98 開頭」，不比較數值大小；粉塵檢查晶片輸出 2.5 V、5 V、0 V 時的 `512`、`1023`、`0`；每一行都以 `"co_raw":907,"sound_raw":0}` 結尾，前者是 MQ2 模型在預設 400 ppm 的讀值，後者是麥克風晶片預設振幅 0 時的讀值；聲音再檢查振幅 1 V 時 `sound_raw` 以 `20` 開頭（約 205，只比對前綴），改回 0 後又回到 `0`。

沒有 Wokwi 或 token 時，改用 Pi 端的[虛擬序列埠重播](../edge/README.md#沒有-uno-也能走完整條路)走完收集與儲存。
