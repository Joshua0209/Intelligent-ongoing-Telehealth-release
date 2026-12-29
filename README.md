<div align="center">

# Intelligent ongoing Telehealth

**隨身環境量測與隔日靜息心率預測**

量測參與者身邊的環境，和 Garmin 手錶的生理資料放在同一條時間軸，<br>
每天早上預測當天靜息心率的範圍。

[![CI](https://github.com/Joshua0209/Intelligent-ongoing-Telehealth-release/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Joshua0209/Intelligent-ongoing-Telehealth-release/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Arduino UNO](https://img.shields.io/badge/Arduino-UNO-00979D?logo=arduino&logoColor=white)
![Raspberry Pi 4](https://img.shields.io/badge/Raspberry%20Pi-4-A22846?logo=raspberrypi&logoColor=white)
![TimescaleDB 2.17](https://img.shields.io/badge/TimescaleDB-2.17-FDB515?logo=timescale&logoColor=black)
![Grafana 13.3](https://img.shields.io/badge/Grafana-13.3-F46800?logo=grafana&logoColor=white)
![Terraform on AWS](https://img.shields.io/badge/Terraform-AWS-844FBA?logo=terraform&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

[線上展示](https://is.gd/iotfinal2026) ·
[快速開始](#快速開始) ·
[系統架構](#系統架構) ·
[文件](#文件) ·
[期末報告](docs/report/report.pdf) ·
[簡報](docs/presentation/presentation.pdf)

![兩組實機、同一天的環境與心率疊圖，以及隔日靜息心率預測頁](docs/images/hero.jpg)

</div>

高溫與交通空污都和高齡者的靜息心率（resting heart rate，RHR）上升有關，但研究用的環境資料來自平均 1.7 公里外的測站，不含室內；手錶資料也要另外下載，再自己對齊時間。這套系統讓研究人員在同一個網站看到兩者：參與者攜帶的裝置每 5 秒量一次環境，Garmin 手錶資料由官方 API 推送入庫，模型每天 07:00 用近期的手錶紀錄算出當天 RHR 的機率分布。

這是國立臺灣大學「IoT 導論」2026 年的期末專題，題目由臺大醫院陳啟信醫師提出。

*Portable environment sensing, Garmin wearable data and a next-day resting heart rate forecast on one timeline.*

> [!IMPORTANT]
> 系統供研究使用，不提供醫療診斷或建議，讀值也不能當成安全警報。

## 功能

- **隨身量測**：溫度、濕度、光線、PM2.5、一氧化碳與聲音，每 5 秒一筆，室內外都能量。麥克風每次只算出一個均方根值，不錄音。
- **斷網照常採集**：Raspberry Pi 先把資料寫進本機 SQLite，恢復連線後自動補傳。雲端寫入資料庫後才回傳收據，重送不會重複入庫。
- **手錶資料自動匯入**：Garmin Health API 推送心率、睡眠、步數與壓力等資料，只收授權名冊內的參與者，每小時入庫。
- **環境與生理疊圖**：任選裝置、參與者、指標與期間，並標出睡眠、活動與缺測的時段。
- **隔日 RHR 預測**：每天輸出機率分布與 80% 區間，並列出睡眠、步數、壓力等因子各推高或拉低多少。
- **遠端管理裝置**：每台 Pi 用自己的憑證連線，憑證效期 7 天，過半就自動更新；上傳頻率可以從雲端調整，失聯約 5 分鐘觸發告警。
- **雲端或筆電都能跑**：AWS 資源以 Terraform 管理。除了 Garmin 接收端，同一組容器可以用 Docker Compose 在本機啟動。

## 畫面

### 自由比較

2026-12-22 一整天，隨身裝置的溫度與聲音疊上攜帶者手錶的心率。紫色是睡眠，綠色是手錶偵測到的活動。三條曲線各自標準化，用來比較變化的時間。

![自由比較頁：一天內的心率、溫度與環境聲音，標出睡眠與活動時段](docs/images/compare.png)

### RHR 預測

以截至 12 月 23 日的紀錄預測 24 日：期望值 49.3 bpm，80% 區間 45 至 53 bpm。右側是各因子的貢獻，下方是最近七天的預測與實際值（紅線）。

![RHR 預測頁：預測分布、因子貢獻，以及最近七天的預測與實際值](docs/report/figures/captures/forecast-2026-12-24.png)

### 裝置

兩組實機，2026-12-15 拍攝。左邊使用開放支架；右邊與行動電源同裝在紙盒內，盒蓋有散熱風扇。每人一套的零件與行動電源約 NT$7,038，不含手錶。

![兩組實機，標出 DHT22、光線、GP2Y1010、MQ-7、麥克風、Arduino UNO、Raspberry Pi、麵包板、行動電源與風扇](docs/images/hardware.jpg)

<details>
<summary><b>其他頁面</b>：六項指標、Garmin 穿戴、資料庫與收件、艦隊與可靠度</summary>

![六項指標、Garmin 穿戴、資料庫與收件、艦隊與可靠度頁的面板](docs/images/pages.png)

</details>

網站畫面都取自正式環境的實測資料，手錶資料屬於作者本人，本人同意展示。[線上展示](https://is.gd/iotfinal2026)在評分期間開放，停在 2026-12-24 18:00，登入帳號在簡報第 13 頁。

## 成果

兩組裝置在 AWS 正式環境運作 11 天（2026-12-13 至 12-24），一組固定在室內，一組隨身攜帶。

![兩組裝置 11 天的狀態：即時上傳、斷線後補傳、韌體過量取樣與沒有資料的時段](docs/images/timeline.png)

| 項目 | 結果 |
|---|---|
| 資料完整率（安裝後） | 室內 98.4%，隨身 99.2% |
| 斷線補傳 | 117 個編號段逐一比對序號，沒有缺漏；最久的延遲 16.3 小時後送達 |
| 非正常重新啟動（安裝後） | 83 次，都自動恢復 |
| 環境資料延遲 | 從 Pi 收到到入庫，中位數 31 秒 |
| 隔日 RHR 預測 | 分布誤差（RPS）比單變量回歸低 6.3%（95% 信賴區間 5.4% 至 7.2%），測試集 20 人中有 19 人誤差較低 |
| 自動化測試 | 1,384 項全部通過（2026-12-29） |

預測模型以 87 位台北高齡者 2020 至 2024 年的去識別手錶資料訓練與測試，單變量回歸只看前一天的 RHR。再加入住家附近測站的環境資料，整體誤差沒有顯著降低，所以上線的模型只用手錶資料；隨身量測的環境資料還不夠多，留待後續檢驗。方法、證據與限制的完整說明在[期末報告](docs/report/report.pdf)。

## 快速開始

不需要硬體、AWS 或 Garmin 帳號。需要 macOS 或 Linux、Docker（含 Compose）與 Python 3.11 以上。

### 1. 用合成資料看儀表板

```bash
git clone https://github.com/Joshua0209/Intelligent-ongoing-Telehealth-release.git
cd Intelligent-ongoing-Telehealth-release/track-a/cloud

# 啟動資料庫、雲端服務與 Grafana；第一次要下載並建立映像，需要幾分鐘
docker compose up -d --build --wait

# 寫入兩台 UNO、兩位手錶使用者，以及一位有隔日預測的示範參與者
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
DB=postgresql://telehealth:telehealth@127.0.0.1:5432/telehealth
python -m tests.insight_demo "$DB" --days 14
telehealth-risk-demo --database-url "$DB" seed
```

開啟 <http://127.0.0.1:3000>，帳號密碼都是 `admin`，要求改密碼時可以按 Skip。首頁是「RHR 預測」，頁首的按鈕可以切到「自由比較」。資料與模型都是合成的，數字沒有意義。

### 2. 用虛擬 UNO 走完整條管線

這一段把 Raspberry Pi 的程式跑在你的電腦上：配對取得憑證，以 mTLS 上傳到剛才啟動的雲端，再到 Grafana 看結果。

<details>
<summary>展開指令</summary>

```bash
# 接續上一段：在 track-a/cloud，服務還在跑，虛擬環境已啟用
admin() { docker compose run --rm -T --no-deps ingest telehealth-cloud admin "$@"; }

# 登記租戶、安裝地點、UNO 與 Pi，取得一次性配對碼與專案根憑證
admin add-tenant t1 --name Demo
admin add-deployment install-042 --tenant t1 --name Home
admin add-device uno-001 --tenant t1
admin add-reporter rp-001 --tenant t1
admin assign --reporter rp-001 --device uno-001 --deployment install-042
export TELEHEALTH_CLAIM_TOKEN=$(admin claim rp-001 | awk '/^claim_token:/ {print $2}')
docker compose cp ca:/home/step/certs/root_ca.crt /tmp/telehealth-root-ca.crt

# Pi 端程式：用配對碼換憑證
cd ../edge && pip install -e .
export TELEHEALTH_DB=/tmp/telehealth-sim.db TELEHEALTH_IDENTITY_DIR=/tmp/telehealth-sim-id
export TELEHEALTH_DEVICE_ID=uno-001 TELEHEALTH_DEPLOYMENT_ID=install-042
export TELEHEALTH_SERIAL_PORT=/tmp/telehealth-uno-sim TELEHEALTH_ORIGIN=simulation
export TELEHEALTH_CLOUD_URL=https://localhost:8443 TELEHEALTH_CLOCK=synced
telehealth-edge enroll --provision-url https://localhost:8444 --reporter-id rp-001 \
    --ca-cert /tmp/telehealth-root-ca.crt

# 三個服務在背景執行，虛擬 UNO 循環播放一段合成的室內外讀值
telehealth-edge collect & telehealth-edge uplink & telehealth-edge heartbeat &
telehealth-edge replay scenarios/walk.scenario --link "$TELEHEALTH_SERIAL_PORT" --loop
```

每 60 秒上傳一批，約兩分鐘後在「Track A 六項指標」選最近 15 分鐘就看得到曲線，「Track A 總覽」會顯示 Pi 在線。按 Ctrl-C 停止播放，再執行 `kill %1 %2 %3` 停掉三個服務。

</details>

### 3. 清除

```bash
cd ../cloud && docker compose down -v     # 連同資料與本機 CA 一起刪除
rm -rf /tmp/telehealth-*                  # 第 2 段的憑證與 SQLite
```

連接埠 3000、5432、5433 與 8443 至 8445 被占用時，用環境變數改，名稱見[雲端 README](track-a/cloud/README.md#啟動配對與試送)。

### 接上實機與部署

依序是[接線與燒錄韌體](track-a/firmware/README.md)、[部署 AWS](track-a/cloud/deploy/aws/README.md)、[安裝 Raspberry Pi](track-a/edge/README.md#部署到-pisystemd)，需要手錶資料時再[部署 Garmin 接收端](track-a/cloud/deploy/garmin/README.md)。

## 系統架構

![系統總架構：隨身裝置與 Garmin 手錶兩條資料路徑，在 AWS 的 TimescaleDB 會合，由 Grafana 呈現](docs/report/figures/diagram-overview.svg)

環境資料（綠色）由 UNO 經 USB 交給 Raspberry Pi，每 60 秒以雙向驗證的 TLS（mTLS）批次上傳。生理資料（橘色）由手錶經手機同步到 Garmin 雲端，再推送到本系統。兩者寫進同一個 TimescaleDB，每日預測與網站都從這裡讀取。

設計取捨，例如用 HTTPS 加收據而不用 MQTT、由 Pi 暫存而不另設佇列，寫在[系統設計](docs/track-a/system-design.md)與報告第 4 節。

## 專案結構

Track A 是量測、雲端與手錶串接，Track B 是 RHR 預測的研究。每個元件各自有 README、相依宣告與測試。

| 目錄 | 內容 | 主要技術 |
|---|---|---|
| [`track-a/firmware`](track-a/firmware/README.md) | UNO 韌體，每 5 秒輸出一行 JSON；附 Wokwi 模擬 | C++、PlatformIO |
| [`track-a/edge`](track-a/edge/README.md) | Raspberry Pi 的採集、上傳與狀態回報服務 | Python、SQLite、systemd |
| [`track-a/cloud`](track-a/cloud/README.md) | 收件、裝置管理、Garmin 入庫、每日預測 | FastAPI、TimescaleDB |
| [`track-a/cloud/grafana`](track-a/cloud/grafana/README.md) | 11 張儀表板（3 張供 AWS 維運）與 8 條告警 | Grafana、ECharts |
| `track-a/cloud/deploy` | [AWS 主系統](track-a/cloud/deploy/aws/README.md)與 [Garmin 接收端](track-a/cloud/deploy/garmin/README.md) | Terraform |
| [`track-b`](track-b/README.md) | RHR 預測的研究實驗，先凍結計畫書再執行 | LightGBM、scikit-learn |
| [`docs`](#文件) | 設計文件、期末報告與簡報 | LaTeX、Python |
| [`tools/ci`](docs/ci.md) | 依變更選擇檢查項目，檢查連結與不該入庫的檔案 | Python |

## 開發與測試

```bash
# Raspberry Pi 端：不需要硬體
(cd track-a/edge && pip install -e '.[dev]' && pytest)

# 雲端：需要一個 TimescaleDB
docker run -d --name telehealth-test-db -e POSTGRES_PASSWORD=pw -p 55432:5432 timescale/timescaledb:2.17.2-pg16
export TELEHEALTH_TEST_DATABASE_URL=postgresql://postgres:pw@localhost:55432/postgres
(cd track-a/cloud && pip install -e '.[dev]' && pytest)

# 韌體編譯、lint 與文件連結
(cd track-a/firmware && uvx --from platformio platformio run -e uno-fast)
uvx ruff@0.14.10 check .
python tools/ci/check_links.py
```

GitHub Actions 依變更的檔案決定要跑哪些檢查，推到 `main` 或 release 分支則全部都跑，規則見 [CI 說明](docs/ci.md)。Track B 的實驗另有[隱私與防洩漏規範](track-b/AGENTS.md)，新增實驗從[模板](track-b/_template/README.md)開始。

## 文件

| 想知道什麼 | 看這裡 |
|---|---|
| 專題全貌、方法與結果 | [期末報告](docs/report/report.pdf)、[簡報](docs/presentation/presentation.pdf)、[講稿與問答](docs/presentation.md) |
| 系統怎麼設計 | [系統設計](docs/track-a/system-design.md)、[UNO 與 Pi](docs/track-a/edge-design.md)、[雲端](docs/track-a/cloud-design.md)、[Garmin 資料](docs/track-a/garmin-design.md)、[雲端供應商選擇](docs/track-a/cloud-selection.md) |
| 預測怎麼做 | [分布預測與模型檔格式](docs/track-a/risk-distribution.md)、[每日排程與換模型](docs/track-a/risk-forecast.md)、[實驗總帳本](track-b/README.md) |
| 隱私與研究規範 | [共同規格](docs/shared.md)、[隱私權政策](docs/track-a/privacy-policy.md) |
| 規格、時程與沒有採用的方案 | [Track A 規格](docs/track-a/spec.md)、[Roadmap](docs/track-a/roadmap.md)、[區域預報提示站（沒有實作）](docs/track-b/spec.md) |

## 限制

- PM2.5、一氧化碳、光線與聲音是未校正的 ADC 原始值，適合比較同一台裝置的變化，不能當成濃度或分貝。溫度讀值受裝置盒內發熱影響。
- 預測模型以高齡者的歷史資料訓練，測試期也用於先前的模型比較，還需要用新資料獨立驗證。因子貢獻說明模型的計算依據，不代表因果關係。
- 告警只顯示在網站上，沒有串接通知。能登入 Grafana 的人看得到所有參與者的資料，要依租戶限制存取得用查詢 API。
- 韌體 0.5.1 有已知的排程錯誤，發生時每秒取樣約 7 次，最長持續約 35 小時，見[韌體說明](track-a/firmware/README.md#已知問題)。
- 研究資料與由它訓練的模型檔不公開，倉庫只附合成資料訓練的示範模型。

## 未來工作

校正現有感測器並加裝二氧化氮感測器，補齊手錶的逐次心跳間隔，邀請 10 位高齡者試用，再檢驗隨身環境資料能否改善預測。各階段的時程、預算與驗收標準在報告第 9 節。

## 團隊與致謝

| 成員 | 負責 |
|---|---|
| 劉仲楷（[@Joshua0209](https://github.com/Joshua0209)） | 韌體與接線、閘道、雲端收件與裝置管理、AWS 部署、Garmin 串接、儀表板與告警、測站比較 |
| 傅學惟（[@WeiFu3024](https://github.com/WeiFu3024)） | 文獻與感測選型、歷史資料盤點、預測模型與評估、模型匯出、雲端預測引擎與排程、RHR 預測頁 |

感謝臺大醫院陳啟信醫師與團隊提供題目、去識別的研究資料與手錶，以及「IoT 導論」課程借用的器材。研究背景來自團隊的兩篇論文：[交通空污與靜息心率（2024）](https://doi.org/10.1016/j.ecoenv.2024.117140)、[熱調適行為與靜息心率（2025）](https://doi.org/10.2196/67721)。

程式、文件與圖稿的草稿使用 Anthropic Claude 與 OpenAI GPT 系列模型，由組員核對並負責。使用的第三方軟體與服務列在報告附錄 C。

## 授權

團隊自己寫的程式與文件以 [MIT 授權](LICENSE)發布。第三方內容不在此限，維持各自的授權：架構圖的圖示見[圖示清單](docs/presentation/icons/README.md)。
