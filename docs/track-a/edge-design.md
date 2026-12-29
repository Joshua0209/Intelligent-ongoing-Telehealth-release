# Track A System Design：Endpoint／Edge Device

[端到端架構圖](system-design.md#端到端架構)

本期 PoC 由 **Arduino UNO 經 USB serial 接 Raspberry Pi 4**。UNO 量測溫度、濕度、光線、粉塵（未校正 ADC）、一氧化碳（MQ-7，未校正 ADC）和環境聲音（MAX4466，未校正 ADC 的 RMS）；Pi 收集與儲存，呈現交給雲端。本機不需雲端即可驗收。Pi 端程式（[track-a/edge](../../track-a/edge/README.md)）先以虛擬序列埠重播測試，2026-12-13 至 12-24 在兩台實機 Pi 上運作。[Track A 規格](spec.md)定義操作、預算與驗收。

## 1. 從感測器到本地資料庫

```mermaid
flowchart LR
  Sensors["溫濕度、光感、粉塵、一氧化碳（MQ-7）與麥克風（MAX4466）感測器"] --> Uno["Arduino UNO"]
  Uno -->|"USB serial JSON"| Pi["Raspberry Pi：逐行解析及加上收件時間"]
  Pi --> Store[("Pi 本機 SQLite")]
```

- **UNO 採樣。** 依[序列協定 v2](spec.md#usb-序列協定-v2)逐行送 JSON；模擬每 5 秒一筆，實機長時間收集建議每 60 秒一筆。感測失敗保留 `null` 和品質，不以零代替；合法光線 ADC `0` 不能被當成缺值丟掉，`sound_raw: 0` 同樣合法。`dust_raw`、`co_raw` 與 `sound_raw` 都是未校正的原始 ADC，不換算 µg/m³、ppm 或 dB，也不是安全讀值；`sound_raw` 是 UNO 在一個取樣視窗內算出的 RMS 計數，MAX4466 沒有 AGC、增益由模組上的微調電阻決定，所以它不是校正過的聲壓量，UNO 與 Pi 都不錄音、不保存也不傳送音訊，只有這一個數字進入序列協定。舊韌體的行沒有 `co_raw` 或 `sound_raw` 時視為缺值（存成 `NULL`，即「未回報」），照樣被接受。實物型號、供電、上拉和腳位以 datasheet 為準，不把 UNO 的 5 V 訊號直接接到 Pi 的 3.3 V GPIO。
- **Pi 接收。** 保留原始資料與解析錯誤，單筆格式錯誤不停止讀取。配對紀錄決定 `device_id`；USB 重連或辨識到序號重置時建立新 `stream_id`。同一 stream 內用 `(device_id, stream_id, seq)` 識別紀錄。不把 `uptime_ms` 當 UTC，也不能只憑它回捲就判定重開機。
- **時間軸。** UNO 沒有可信的採樣 UTC。Pi 時鐘可信時保存 `edge_received_at`，`time_basis` 標明是 Pi 收件時間；時鐘不可用時只保留相對時間和收件順序。USB 連線、最後收件、探頭品質與缺口分開呈現，過時門檻依採樣設定記錄。

## 2. Pi 本機保存與故障

SQLite 每次採樣一列，原始值、個別指標品質及收件資訊一起寫入。另記 USB 接上／拔除、可辨識的重啟及配置變更。Pi 上沒有呈現層，本機以 `sqlite3` 查詢；呈現在雲端。收集、上報與 heartbeat 各是一個 systemd 服務，上報或 heartbeat 故障不阻塞收集；重啟後可再查已提交歷史。

| 驗收情境 | Pi 的資料庫要能看到的結果 |
|---|---|
| 探頭失敗或一行 JSON 損壞 | 保留缺值或拒收原因，下一筆合法資料仍入庫。 |
| UNO 拔線、重啟或重新接入 | 留下缺口，重置的序號不覆寫舊紀錄。 |
| Pi 無法寫入或重啟 | 不把未提交資料算成已保存；恢復後可查此前已提交的紀錄。 |
| Pi 無法連外 | USB 收件及本機保存仍可繼續；上報在網路恢復後補送，期間不宣稱雲端看得到。 |

UNO 沒有持久緩存或儲存 ACK。Pi 沒收到或未能保存的樣本不能補回；Pi 本機 SQLite 可以定期備份與試還原，但不代表已有異機副本。

## 3. 選配：由 Pi 上報雲端

這一段不列入 M2 本機 PoC 驗收，以 [Roadmap](roadmap.md#雲端交付與-pi-端平行) 的 C1–C4 另行驗收；2026-12-13 起在兩台實機 Pi 上運作。欄位、確認語意與在線狀態以[共同契約](system-design.md#邊緣與雲端的共同契約)為準，雲端實作見[雲端設計](cloud-design.md)。

- **配對與憑證。** Pi 在本機產生私鑰與 CSR，以管理者提供的一次性 claim token 換取用戶端憑證；私鑰檔只給上報程序的帳號讀取。憑證剩一半有效期時，以現有憑證自動更新；過期後須重新配對。Pi 只設定固定的服務網域。
- **待傳與組批。** Pi 在保存樣本或事件的同一交易記錄待傳項目。每個批次週期把已保存、尚未入批的紀錄按裝置及原部署凍結成批（本文位元組、`batch_id`、`batch_created_at`），不等連線恢復才組批；每筆紀錄只屬於一個批次。`batch_created_at` 起算重試窗口，所以 Pi 時鐘未同步時不組批，項目留在佇列，同步後再凍結。沒有 `boot` 行的 stream 沒有韌體與感測器版本，批內以 `unknown` 填這些欄位。
- **依回應處理。** 收到 `200 accepted` 且 digest 與本地相符，才清該批待傳項目，本地歷史保留。`409` 與拒收的批次移入可見隔離。`429`、`503` 或逾時時，依 `Retry-After` 加抖動後重送同一份位元組；自建批起超過 7 日仍未接收的批次移入隔離，不自動換 ID 重送。
- **Heartbeat 與期望配置。** 依期望配置的週期與相位送出觀測快照，使用與遙測分開的連線與配額。回應中的期望配置以版本號套用：上報相位、批次週期、補傳速率與診斷日誌額度由 Pi 執行，下次 heartbeat 回報已套用的版本。本期 UNO 不接受序列指令，採樣間隔仍由韌體決定。Pi 在線不表示 UNO 還接著，也不表示感測資料新鮮；補傳不更新在線觀測。
- **回補。** 啟用雲端時，本地歷史至少保留回補窗口（7 日）。雲端要求回補某個 stream 的 seq 範圍時，Pi 從本地歷史取出仍保存的 `edge_received` 紀錄，以新批次送出並沿用原紀錄鍵；本地也沒有的序號就是真正的缺口。

### 為什麼先用 HTTPS，而不是 MQTT

- **遙測用 HTTPS 批次上報。** Pi 已先保存資料並組批；一次請求就能拿到收據、限流或拒收原因，不需要另一條確認通道。HTTPS 可重用連線。
- **Heartbeat 也走 HTTPS，回應兼作下行通道。** 每 60 秒一次的請求已足以下發期望配置與回補請求，不必為此另設 MQTT broker 和長連線；heartbeat 仍與遙測使用獨立入口、連線與配額。
- **MQTT 的適用時機。** 需要在秒級內把指令推到裝置，或改用以 MQTT 為主的 IoT 平台時，再評估長連線。Last Will 可輔助偵測連線意外中斷，但不能證明 UNO 掛接或資料新鮮，也不能取代子裝置觀測時間與品質。
- **傳輸確認不等於持久接收。** 即使改用 MQTT，QoS 確認也只代表 broker 收到；本地待傳、重試、去重與 `accepted` 收據仍不可省略。

## 研究附錄：氣體感測器候選

UNO＋Pi PoC 不採購校正過的氣體感測器，只加一顆使用者自備的 MQ-7 讀未校正 ADC（`co_raw`），它不能取代下列任何一種用途。以下保留選型研究：固定室內通風、相對氣體事件與個人室外特定污染物曝露是三種不同用途，不能用同一個「空氣品質」數值驗收。

### 數位模組：濃度、指數與分類

| 模組 | 實際能量到什麼 | 整合與校正條件 | 適用情境 |
|---|---|---|---|
| [Sensirion SCD41](https://sensirion.com/products/catalog/SCD41) | 光學 CO₂ 感測器，輸出範圍 0 至 40,000 ppm，但原廠指定準確度只涵蓋 400 至 5,000 ppm，分段規格見下表。 | I²C `0x62`；晶片 2.4 至 5.5 V。每 5 秒量測平均 15 mA、峰值 205 mA；每 30 秒低功耗模式約 3.2 mA；每 5 分鐘單次量測約 0.45 mA。須用低漣波電源，不由 GPIO 供電。 | 固定室內 CO₂／通風觀察。避開呼氣氣流與板上熱源；自動校正需定期（約每週）接觸接近 400 ppm 的空氣。不符合條件時需另訂校正方式，並記錄安裝後的溫度偏移。 |
| [Sensirion SGP41](https://sensirion.com/products/catalog/SGP41) | 金屬氧化物原始訊號經演算法產生 VOC Index、NOx Index（各 1 至 500）。前者反映相對近期基線的事件，後者會對 NO₂、O₃ 等氧化性氣體反應，不能分離兩者。 | I²C `0x59`；依 datasheet 提供電源及去耦。每秒餵入原始訊號與獨立溫濕度補償；重啟須重新調理，NOx 指數穩定可能需數小時至數天。 | 可選室內事件標記。只能稱「VOC 指數較裝置基線升高」，不稱「甲醛濃度」「TVOC ppm」或「NO₂ ppb」；不能沿用每分鐘只讀一次的採樣節奏。 |
| [Bosch BME688](https://www.bosch-sensortec.com/en/products/environmental-sensors/gas-sensors/bme688/) | 溫度、濕度、壓力與 MOx 氣體反應。IAQ、bVOC、eCO₂ 是推算指標；eCO₂ 不能取代直接量測的 CO₂。若做分類，只能辨識訓練與驗證過的情境。 | 支援 3.3 V I²C／SPI breakout。標準氣體掃描約 3.9 mA，低功耗環境量測與空品模式約 0.9 mA。分類需已標記樣本與受控條件，更換模組或環境須重新驗證。 | 已有模組可記錄探索性的 `gas_pattern`；不為本期另開分類器訓練，也不以一顆模組宣稱能辨識多種氣體濃度。 |

[SCD41 資料表](https://sensirion.com/media/documents/48C4B7FB/67FE0194/CD_DS_SCD4x_Datasheet_D1.pdf)的分段準確度如下。讀得到一個 ppm 數字，不代表該數字落在保證範圍內。

| CO₂ 讀值 | 指定準確度 |
|---|---|
| 400 至 1,000 ppm | ±（50 ppm ＋ 讀值的 2.5%） |
| 1,001 至 2,000 ppm | ±（50 ppm ＋ 讀值的 3%） |
| 2,001 至 5,000 ppm | ±（40 ppm ＋ 讀值的 5%） |

### 電化學模組：一種目標氣體一個通道

DFRobot Gravity 每塊 37 × 32 mm 板只配一支目標氣體探頭。下表把**解析度**與**誤差尺度**分開：以原稿所引規格中的滿量程（FS）5% 換算，NO₂ 模組即使每格顯示 0.1 ppm，其滿量程誤差項仍是 1 ppm（1,000 ppb）。這是規格項，不是每次量測的實際誤差。

| 氣體與型號 | 量程 | 解析度 | T90 反應時間 | 滿量程的 5% |
|---|---:|---:|---:|---:|
| [CO SEN0466](https://wiki.dfrobot.com/sen0466) | 0 至 1,000 ppm | 1 ppm | ≤30 秒 | 50 ppm |
| [SO₂ SEN0470](https://www.dfrobot.com/product-2514.html) | 0 至 20 ppm | 0.1 ppm | ≤30 秒 | 1 ppm |
| [NO₂ SEN0471](https://wiki.dfrobot.com/sen0471/docs/24514) | 0 至 20 ppm | 0.1 ppm | ≤30 秒 | 1 ppm |
| [O₃ SEN0472](https://www.dfrobot.com/product-2516.html) | 0 至 10 ppm | 0.1 ppm | ≤120 秒 | 0.5 ppm |

這系列可用一塊板展示「指定氣體模組 → 數位讀值 → 資料庫」；不適合據此聲稱能解析都市背景的 ppb 級變化。模組供電 3.3 至 5.5 V、電流小於 5 mA，提供可設位址的 I²C、UART 及類比輸出；實際接線須核對板版、供電與訊號電壓。

| 後續研究候選 | 規格與讀值限制 | 採用前提 |
|---|---|---|
| [SPEC Sensors DGS4 89x](https://www.interlinkelectronics.com/downloads/subsidiary-docs/spec-sensors/DGS4-89x-Series-Datasheet-26c.pdf) | 已校正的 I²C 模組，含溫濕度及 EEPROM 係數。高靈敏度型號的量程／解析度（ppm）：CO 0 至 20／0.03、O₃ 0 至 10／0.01、NO₂ 0 至 15／0.02、SO₂ 0 至 20／0.02。原廠列系統準確度 ±15%、反應時間小於 15 秒；O₃ 通道仍可能對 NO₂ 反應。 | 2.7 至 5.25 V，需細間距接頭轉接。停電或存放後啟動可能需 1 至 24 小時以上，原廠建議至少 24 小時並持續供電。須有同地參考量測、干擾補償及品質紀錄；不適合每次採樣才上電。 |
| Alphasense 四電極元件 | [CO-B4](https://www.alphasense.com/products/view-by-target-gas/co-b4)：0 至 1,000 ppm、420 至 650 nA/ppm、T90 <30 秒。[SO₂-B4](https://www.alphasense.com/products/view-by-target-gas/so2-b4)：0 至 100 ppm、275 至 520 nA/ppm、T90 <60 秒；5 ppb 等效雜訊是搭配原廠 ISB 的條件值，不是裸元件準確度。OX 系列對 O₃ 與 NO₂ 都會反應。 | 輸出是電流，不是 I²C。要有電化學類比前端／恆電位電路、進氣與濾材設計、零點與跨度校正，以及溫濕度補償。要分開估計 NO₂ 與 O₃，還需獨立通道、交叉敏感度資料和同地參考校正；不能把單一 OX 讀值拆成兩種濃度。 |

### 接線與採購決策

- **本期不買校正過的氣體模組。** 保留溫濕度、光線、粉塵 ADC 與使用者自備 MQ-7 的一氧化碳 ADC（`co_raw`）。MQ-7 的加熱器持續供 5 V，讀值未校正、不是 ppm、不是安全讀值，也不是一氧化碳警報器。公開測站的 CO、NO₂、O₃ 或 SO₂ 可作區域背景，不能填入個人裝置的量測欄位；課程器材的光學粉塵感測器只提供未校正的 `dust_raw`，不能當成氣體或 PM2.5 質量濃度的替代。MQ 系列、單顆 OX、只有 eCO₂ 的模組都不能替代所需的物種選擇性，所以 `co_raw` 不能當作 CO 濃度。
- **若另做固定室內節點**，優先比較 SCD41 加獨立溫濕度感測器；確實需要 VOC／NOx 事件時才評估 SGP41。實際配線依選定模組的資料手冊另行確認。
- **若只要展示指定氣體硬體**，可借一顆 DFRobot 模組驗證資料流程，不需要四顆。若要研究個人都市污染暴露，應先確定目標氣體與濃度尺度、參考儀器、校正與共址時程、供電及預算，再評估 DGS4 或 Alphasense。
- **成本依據**：2026-11-30 原調查估計，SCD41 breakout 約 NT$1,250 至 2,500、SGP41 約 NT$280 至 1,100；當時 DFRobot 原廠 CO 為 US$66.90，其他三款各 US$152.90。這些是歷史估算或當時標價，不是現行報價，也不計入本期含運 NT$1,000 的採購承諾。

元件參考：[SHT40](https://sensirion.com/products/catalog/SHT40)、[SCD41 datasheet](https://sensirion.com/media/documents/48C4B7FB/67FE0194/CD_DS_SCD4x_Datasheet_D1.pdf)、[SGP41 datasheet](https://sensirion.com/media/documents/5FE8673C/61E96F50/DS_SGP41.pdf)、[DFRobot CO](https://wiki.dfrobot.com/sen0466)、[SPEC DGS4](https://www.interlinkelectronics.com/downloads/subsidiary-docs/spec-sensors/DGS4-89x-Series-Datasheet-26c.pdf)。

