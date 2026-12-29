# Track A Pi 端

收集 UNO 的序列協定 v2、存入 SQLite，選配上報雲端。語義以[規格](../../docs/track-a/spec.md)與[本機設計](../../docs/track-a/edge-design.md)為準。

| 程序 | 命令 | 職責 |
|---|---|---|
| 收集 | `telehealth-edge collect` | 開序列埠，逐行存原文再解析，寫入 SQLite（WAL）。 |
| 重播 | `telehealth-edge replay` | 沒有 UNO 時，以虛擬序列埠播放場景檔。 |
| 上報 | `telehealth-edge uplink` | 選配。把待傳項目凍結成批、送到雲端並依回應處理；與收集分開執行，雲端或網路故障不影響收集。 |
| Heartbeat | `telehealth-edge heartbeat` | 選配。定期把 Pi 觀察到的狀態送到雲端，套用回應中的期望配置，領取回補請求；與上報分開執行，批次積壓或退避不會延遲 heartbeat。 |

## 安裝與測試

```bash
cd track-a/edge
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest
```

## 量測指標

`sample` 行除 `seq`、`uptime_ms` 外有六個指標，各自帶 `quality`（`valid`、`invalid`、`missing`）。韌體 0.4.0 起多了粉塵與一氧化碳（MQ-7），韌體 0.5.0 起多了環境聲音；0.5.0 用 MAX9814 麥克風放大模組（`sensor_revision` 為 `dht22-ldr-gp2y-mq7-max9814-r4`），0.5.1 起改用 MAX4466（`dht22-ldr-gp2y-mq7-max4466-r5`）；協定仍稱 v2，是加欄位，換麥克風不改欄位。

| 指標鍵 | 名稱 | 值 | 有效範圍 | `null` 的意思 |
|---|---|---|---|---|
| `temp_c` | 溫度 | 浮點數（°C） | −40 至 80 | 探頭讀取失敗 |
| `rh_pct` | 相對濕度 | 浮點數（%） | 0 至 100 | 探頭讀取失敗 |
| `light_raw` | 光線（未校正 ADC） | 整數 | 0 至 1023 | 讀取失敗 |
| `dust_raw` | 粉塵（未校正 ADC） | 整數，粉塵感測器的原始 ADC | 0 至 1023 | 讀取失敗 |
| `co_raw` | 一氧化碳 MQ-7（未校正 ADC） | 整數，MQ-7 模組類比輸出 AO 的原始 ADC | 0 至 1023 | 讀取失敗 |
| `sound_raw` | 聲音（未校正 ADC，RMS） | 整數，一個視窗（256 次連續取樣，約 27 ms）內交流成分的均方根 | 0 至 1023 | 讀取失敗 |

- 範圍外的值保留原值、標為 `invalid`；`null` 存成 `missing`，不補值。
- `dust_raw`、`co_raw` 與 `light_raw` 一樣是未校正的 ADC 計數，不換算成 lux、濃度或 ppm，資料庫與雲端批次都不另行標示物理單位。
- `sound_raw` 是韌體在一個取樣視窗內，扣掉視窗平均後的均方根（RMS），整數 ADC 計數，與 `light_raw` 一樣是未校正的計數：**不是分貝（dB、dB SPL、dBA），不是響度計，也不是與聲壓成線性關係的量**。MAX4466 沒有自動增益控制，增益由模組背面的微調電阻決定（25 倍到 125 倍），所以計數的尺度取決於微調電阻的位置，聲音大到輸出碰到電源軌時也會削波，曲線的高低不能直接當作音量比例。韌體 0.5.0 的 MAX9814 有 AGC（偏壓約 1.25 V），與 0.5.1 起的 MAX4466（偏壓約 2.5 V）不是同一個尺度，`sensor_revision` 不同的 `sound_raw` 不要接在一起比較。`0` 是合法讀值；`1024` 保留原值並標為超界。整條路徑 2026-12-13 起在兩組實機運作，對聲音的反應與削波沒有測試。
- **隱私：不錄音。** 韌體每個間隔只送這一個 RMS 數字；視窗內的取樣與平均都不離開 UNO，Pi 的資料庫與雲端批次也只有這個數字，沒有音訊，也無法從中還原聲音或說話內容。
- `co_raw` 的限制：模組加熱器固定接 5 V（資料表為了 ppm 精度會以 5 V 與 1.4 V 輪替加熱，這裡沒有）；開機後最初幾分鐘讀值會漂移，第一次使用需要較長的預熱（burn-in）；只有原始 ADC，沒有校正；**不是一氧化碳警報，也不是安全裝置**，任何以這個數字畫出的曲線都不能當作濃度或安全讀值；DO 腳不接，沒有使用。
- **舊格式的行照常收下。** 沒有 `dust_raw`、`co_raw`、`sound_raw` 這幾個鍵的 v2 行（舊韌體、已錄的資料、`probe-failure`、`corrupt-lines`、`usb-events` 場景；韌體 0.4.0 的行只缺 `sound_raw`）仍被接受，其餘指標照常入庫（缺任何一個可省略的鍵，其他鍵照常入庫），樣本序號與時間不受影響，所以不會出現假的缺口，也不會被拒收。缺的鍵存成值 `NULL`、品質 `NULL`（「未回報」），與裝置回報 `null` 的 `missing`（讀取失敗）不同：韌體沒有這個感測器，不該被當成感測器壞了。後果：
  - 上報雲端的紀錄在 `metrics` 裡直接省略未回報的指標（不送 `missing`），雲端不會替舊韌體產生假的缺值。
  - 既有資料庫升級後，升級前的樣本在新欄位（`dust_raw`、`dust_quality`、`co_raw`、`co_quality`、`sound_raw`、`sound_quality`）上都是 `NULL`，即「未回報」。

## 沒有 UNO 也能走完整條路

收集程序用 `serial.serial_for_url` 開埠：實機、Wokwi（`rfc2217://localhost:4000`）與虛擬序列埠走同一段程式，沒有模擬專用的分支。兩個終端機，**先啟動收集程序**（它會等到埠出現）：

```bash
# 1. 收集
telehealth-edge collect --port /tmp/telehealth-uno-sim --db /tmp/sim.db \
    --device-id uno-sim --origin simulation --clock synced
# 2. 播放場景
telehealth-edge replay scenarios/walk.scenario --link /tmp/telehealth-uno-sim
```

用 `sqlite3 /tmp/sim.db 'SELECT seq, temp_c, temp_quality, rh_pct, light_raw FROM samples'` 之類的查詢看結果（欄位見〈資料庫〉）。`--origin simulation` 會讓每個 stream 標示「模擬」。

場景檔每行一步：一般行原樣送出，`#` 開頭是註解，`@sleep 秒`、`@partial 文字`（不含換行）、`@unplug`、`@plug` 是指令。每送出一行就等一個採樣間隔（取自最近的 `boot` 行）；剛接上的埠先靜默 `--plug-delay` 秒，像 UNO 還在開機載入程式。`--speed` 壓縮所有等待，`--loop` 重複播放。

| 場景 | 對應的故障演練 | 預期 |
|---|---|---|
| `walk` | 室內、遮蔭、日照、室內的時間軸（韌體 0.5.1 格式） | 溫濕度、光線、粉塵隨階段變化（日照階段粉塵計數較高）；`co_raw` 從約 420 緩降到約 300（模擬開機後漂移），最後階段有一小段合成的上升，只用來測試極端值；`sound_raw` 在安靜處約 10 至 16，日照階段較高，最後階段有一小段合成的大聲事件並在之後幾筆回落（模擬聲音逐漸消失）；一筆濕度、一筆粉塵、一筆 `co_raw` 與一筆 `sound_raw` 為缺值。數值是合成的，光線方向依 Wokwi 模型（越亮越小）。 |
| `dust-co-faults` | 粉塵與一氧化碳的異常值（韌體 0.5.1 格式，`sound_raw` 全程有效） | 粉塵缺值但 `co_raw` 與其他指標有效、`co_raw` 缺值但粉塵有效；兩者為 `0` 都保留為有效；`1024` 保留原值並標為超界。 |
| `sound-faults` | 聲音的異常值（韌體 0.5.1 格式） | `sound_raw` 缺值但其他指標有效；`0` 保留為有效；`1024` 保留原值並標為超界。 |
| `probe-failure` | 探頭失敗（舊 v2 格式，沒有粉塵與一氧化碳欄位） | 連續 5 筆溫濕度缺值（不是零）、光線仍有效，`light_raw` 為 `0` 的樣本保留；粉塵與一氧化碳顯示「未回報」。 |
| `corrupt-lines` | 一行 JSON 損壞（舊 v2 格式） | 損壞行與原因留在「被拒收的原始行」，後續樣本照常入庫，兩個遺失的序號顯示為缺口。 |
| `usb-events` | 拔線、重啟、重新接入（舊 v2 格式） | 拔線時的半行保留；缺口；重連與按 reset 各開新 stream；沒有 `boot` 的序號回捲標為不確定。 |

Pi 端的故障用真實程序演練：

| 情境 | 做法 | 預期 |
|---|---|---|
| 收集程序被殺 | `kill -9 $(pgrep -f 'telehealth-edge collect')` 後重新啟動 | 約 30 秒後 heartbeat 回報的 USB 狀態為「未知」（收集程序心跳逾時）；重啟後 `collector_start` 的 `previous_run` 為 `unclean`；先前已提交的紀錄仍可查。 |
| 正常停止 | `kill -TERM` | 留下 `collector_stop`，下次啟動的 `previous_run` 為 `clean`。 |
| Pi 無法連外或時鐘未同步 | 以 `--clock unsynced` 啟動 | 樣本沒有 `edge_received_at`，只有 Pi 開機後的單調時間與收件順序。 |

## 設定

各程序讀同一組環境變數（systemd 的單元共用一個 EnvironmentFile），命令列參數優先。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `TELEHEALTH_DB` | `telehealth.db` | SQLite 檔案。 |
| `TELEHEALTH_SERIAL_PORT` | 無 | 序列埠路徑或網址。實機用 `/dev/serial/by-id/...`，不用 `/dev/ttyACM0`。 |
| `TELEHEALTH_DEVICE_ID` | `uno-001` | 本機設定的裝置身分，不取自 USB 埠。 |
| `TELEHEALTH_ORIGIN` | `hardware` | `hardware` 或 `simulation`；模擬資料不能冒充實測。 |
| `TELEHEALTH_CLOCK` | `timedatectl` | `timedatectl` 讀 `NTPSynchronized`（讀不到視為未同步）；`synced`／`unsynced` 供開發與演練。 |
| `TELEHEALTH_DEFAULT_INTERVAL_MS` | `5000` | 還沒收到 `boot` 行時假設的採樣間隔，用於過時與缺口判定；`uno-field` 設 `60000`。 |
| `TELEHEALTH_DEPLOYMENT_ID` | 無 | 每筆紀錄收件時綁定的部署；設了才會排待傳（收集與上報程序都讀）。 |
| `TELEHEALTH_CLOUD_URL` | 無 | 雲端 Device API 的 `http(s)://` 基底網址（不含 query 與 fragment），由上報與 heartbeat 程序讀取。 |
| `TELEHEALTH_IDENTITY_DIR` | `identity` | 配對後的私鑰、憑證與專案根 CA 所在目錄，由上報與 heartbeat 程序讀取。 |
| `TELEHEALTH_BATCH_INTERVAL_S` | `60` | 組批與送出的週期（5 至 3600 秒），只有上報程序讀。雲端配置套用後以其 `batch_period_s` 為準。 |
| `TELEHEALTH_BATCH_MAX_RECORDS` | `500` | 每批筆數上限（1 至 1000），只有上報程序讀。 |
| `TELEHEALTH_HEARTBEAT_INTERVAL_S` | `60` | heartbeat 週期（5 至 3600 秒），只有 heartbeat 程序讀。雲端配置套用後以其 `heartbeat_period_s` 為準。 |

## 資料庫

`samples` 的鍵是 `(device_id, stream_id, seq)`，欄位對齊[共同契約](../../docs/track-a/system-design.md#樣本事件與時間)。

| 表 | 內容 |
|---|---|
| `raw_lines` | 每一行的原始位元組、收件資訊、接受或拒收與原因。先寫入，再解析。 |
| `samples` | 六個指標（`temp_c`、`rh_pct`、`light_raw`、`dust_raw`、`co_raw`、`sound_raw`）各自的值與 `quality`（`valid`、`invalid`、`missing`；舊格式的行沒有後三者，品質為 `NULL`）、`edge_received_at`（時鐘未同步時為 `NULL`）、Pi 開機後的單調時間、韌體與感測器版本。 |
| `streams` | 每次開埠、`boot` 或序號回捲開一個；記錄開啟原因、來源（`origin`）與埠。 |
| `events` | 接上、拔除、UNO 開機、序號回捲、收集程序啟停、時鐘同步狀態變化。 |
| `collector_state` | 收集程序的心跳與 USB 觀察，heartbeat 據此回報 USB 狀態與收集程序是否在運作。 |
| `uplink_outbox`、`uplink_batches` | 待傳項目與已凍結的批次及其狀態（`pending`、`accepted`、`quarantined`），見下方〈上報雲端〉。 |
| `edge_config`、`backfill_jobs` | 套用中的雲端期望配置（一列）與雲端交辦的回補工作，見下方〈Heartbeat、期望配置與回補〉。 |

- 一筆寫入若失敗，整個交易回滾：原文、樣本與事件都不會留下一半，記憶體狀態也不前進，所以缺的序號在 `samples` 裡留下缺口。
- 超出感測器物理範圍的讀值（溫度 −40 至 80 °C、濕度 0 至 100 %、ADC 0 至 1023）保留原值、標為 `invalid`。
- 未同步時沒有時間戳，只有 `id` 順序與 Pi 開機後的單調時間；Pi 重新開機之間的紀錄一律視為有缺口。
- 版本 2 只新增 `uplink_batches` 與 `uplink_outbox`；舊的版本 1 檔案開啟時自動補表，既有紀錄不動。
- 版本 3 為 `samples` 與 `events` 加 `deployment_id`，並新增 `edge_config`、`backfill_jobs`。當時仍在待傳佇列的紀錄從佇列補上部署；已送出且沒有部署的紀錄不會被回補。
- 版本 4 在舊版 collector 尚未停止時也能保留新紀錄的部署，並從待傳佇列補上尚未寫入的部署。舊版 collector 重新啟動前須先更新程式。舊版回補工作尚未確認的批次會捨棄，已接收的收據和已隔離的批次會保留；尚未結案的工作由下一次 heartbeat 重新領取。
- 版本 5 為 `samples` 加 `dust_raw INTEGER`、`dust_quality TEXT`、`co_raw INTEGER`、`co_quality TEXT`（皆可為 `NULL`）。升級前的樣本保留原樣，新欄位為 `NULL`（未回報）；從版本 1 至 4 的檔案都能直接升到 5。
- 版本 6 為 `samples` 加 `sound_raw INTEGER`、`sound_quality TEXT`（皆可為 `NULL`）。升級前的樣本保留原樣，新欄位為 `NULL`（未回報）；從版本 1 至 5 的檔案都能直接升到 6。
- 舊檔開啟時自動升級。多個程序同時開啟時，只有一個程序執行升級，其他在取得鎖後重新確認版本。升級若失敗，整次變更都會回滾。

## 部署到 Pi（systemd）

2026-12-13 已在實機 Pi（Raspberry Pi OS，Python 3.13）上跑過：安裝、與 AWS 配對、重新開機後三個服務自動啟動，上報的批次被 ALB 後面的 Ingest 接收。

`deploy/install-pi.sh` 在 Pi 上以 root 執行，做完整個部署；`deploy/push-to-pi.sh` 在你的電腦上把 `track-a/edge` 與專案根 CA 複製到 Pi 再呼叫它。

`--host` 直接交給 `ssh`、`rsync`、`scp`，所以可以用 `~/.ssh/config` 的主機別名。下例的 `rpi` 就是別名，使用者與金鑰都在別名裡設定；沒有別名時改用 `--host user@位址 --key 金鑰檔`。

```bash
# 先在雲端登記 Pi 並取得 claim token：track-a/cloud/deploy/aws/register-pi.sh（或 --claim-only）
cd track-a/edge
./deploy/push-to-pi.sh --host rpi \
    --root-ca ../cloud/deploy/aws/.pki/root_ca.crt \
    -- --device-id uno-001 --deployment-id install-042 --reporter-id rp-001 \
       --cloud-url "$(terraform -chdir=../cloud/deploy/aws output -raw device_url)"
# 腳本在 Pi 上以靜默提示要 claim token；標準輸入不是終端機時，改讀其第一行
```

腳本依序：建 `telehealth` 系統使用者（加入 `dialout`）；在 `/opt/telehealth-edge/.venv` 安裝程式；寫 `/etc/telehealth-edge.env`（序列埠取 `/dev/serial/by-id/` 下唯一的 Arduino，找不到或不只一個時用 `--serial-port`；資料庫在 `/var/lib/telehealth-edge/telemetry.db`）；安裝專案根 CA；以 claim token 配對（身分存在 `/var/lib/telehealth-edge/identity`，已有身分時略過，`--re-enroll` 才重配）；安裝 `telehealth-collector`、`telehealth-uplink`、`telehealth-heartbeat` 並 `enable` 與重啟。重跑是安全的：會重裝程式、覆寫環境檔、重啟三個服務。

- `--cloud-url` 必須是 mTLS 入口（`:8443`）；配對入口取同一主機的 `:8444`。
- 常用指令：`journalctl -u telehealth-collector -u telehealth-uplink -u telehealth-heartbeat -f`、`systemctl status telehealth-collector`。
- 環境檔只在服務啟動時讀取，手動改完要 `sudo systemctl restart telehealth-collector telehealth-uplink telehealth-heartbeat`。收集程序要有 `TELEHEALTH_DEPLOYMENT_ID` 才排待傳，所以先裝上雲端設定再收集；設定之前收下的紀錄只留在本機。
- 開機後時鐘還沒同步時，收集程序先存檔，同步後才補上 `clock_synced`；上報在時鐘同步前不組批（見〈上報雲端〉）。
- Pi 上沒有網頁。本機資料用 `sqlite3 /var/lib/telehealth-edge/telemetry.db` 查；要在瀏覽器看，用[雲端的 Grafana](../cloud/grafana/README.md)。

## 上報雲端（C1 待傳與組批）

選配，不列入 M2 本機驗收。語義以[共同契約](../../docs/track-a/system-design.md#交付確認與失敗)與[本機設計](../../docs/track-a/edge-design.md#3-選配由-pi-上報雲端)為準；對端是 [`track-a/cloud`](../cloud/README.md) 的 Ingest，經 mTLS 入口連線。

```bash
# 1. 配對（一次）：操作者先在雲端登記 Pi 並給你 reporter id、一次性 claim token 與專案根 CA（cloud README）
sudo -u telehealth TELEHEALTH_CLAIM_TOKEN=... telehealth-edge enroll \
    --provision-url https://provision.telehealth.test:8444 --reporter-id rp-001 \
    --ca-cert root_ca.crt --identity-dir /var/lib/telehealth-edge/identity

# 2. 上報：collect 設了部署才會排待傳；uplink 是另一個程序，讀寫同一個資料庫
telehealth-edge collect --deployment-id install-042 ...
telehealth-edge uplink --cloud-url https://device.telehealth.test:8443
sudo systemctl enable --now telehealth-uplink     # install-pi.sh 已設好 /etc/telehealth-edge.env 與服務；手動部署才需自己設 TELEHEALTH_DEPLOYMENT_ID、TELEHEALTH_CLOUD_URL 與 TELEHEALTH_IDENTITY_DIR
sudo systemctl restart telehealth-collector       # 已在跑的 collector 不會重讀環境，要重啟才開始排待傳
```

- **配對與憑證。** `enroll` 在本機產生私鑰與 CSR，只送 CSR 與 claim token；成功才寫檔，失敗（token 不明、已用過、過期）什麼都不留。`--provision-url` 必須是 `https://`，否則 `enroll` 在送出任何東西之前就以錯誤結束，claim token 不走明文；回應若轉址也不跟隨。`--identity-dir`（`TELEHEALTH_IDENTITY_DIR`）下有 `identity.pem`（私鑰、憑證、簽發鏈，權限 `0600`，目錄 `0700`）與 `ca.pem`（專案根 CA）。簽回來的憑證必須是本機那把私鑰的、common name 必須是這台 Pi 的 `reporter_id`；新檔先寫在旁邊並載入成 TLS 身分，確認簽發鏈讀得進來才取代舊檔。私鑰檔只給上報程序的帳號讀取；防範 SD 卡被複製不在本期範圍。`reporter_id` 是操作者登記的名字，寫進憑證的 common name，與 `TELEHEALTH_DEVICE_ID`（UNO）無關。
- **https 的 uplink 啟動時就要有身分。** 沒配對就啟動會以錯誤退出並提示 `enroll`（systemd 每 5 秒重試），不會等到批次被拒。只信任 `ca.pem` 的 CA；沒有這個檔才用系統根憑證。`http://` 的 URL 不帶憑證，只供對沒有閘道的測試用服務連線。
- **更新。** 憑證檢查和批次上傳各有自己的時程。時鐘已同步且憑證有效期過半時，uplink 用現有憑證經同一個 `TELEHEALTH_CLOUD_URL`（必須是 https）送新 CSR（新私鑰），整檔原子替換，下一個請求起使用新憑證。兩者同時到期時先更新憑證，再送積壓的批次。更新失敗（回應中斷、寫檔失敗、簽發鏈載入不了）會記警告，仍可用舊憑證上傳，不等下個批次週期，10 分鐘後再試。憑證過期後要重新 `enroll`（需要新的 claim token），uplink 會記錄這件事。

- **同一交易排隊。** 設了 `TELEHEALTH_DEPLOYMENT_ID`，`samples` 或 `events` 的每一列都在寫入它的交易裡多寫一列 `uplink_outbox`，兩者同進同出。沒設部署的紀錄只留本機，之後設定也不補傳；所以啟用上報後要重啟 collector，重啟前收下的紀錄不會上傳。
- **凍結成批。** 每個週期（`TELEHEALTH_BATCH_INTERVAL_S`）把尚未入批的待傳項目依裝置與部署切成每批至多 `TELEHEALTH_BATCH_MAX_RECORDS` 筆（上限 1000，雲端的限制），寫成 `uplink_batches`：JSON 位元組、SHA-256 與批次時間只算一次，重送一律送同一份位元組。不等雲端恢復才組批；Pi 時鐘未同步時不組批（`batch_created_at` 起算 7 日窗口），項目留在佇列，同步後再凍結。
- **依回應處理。**

| 回應 | 動作 |
|---|---|
| `200`，收據的 `status`、三個鍵、`batch_digest`、`record_count` 都相符 | 刪該批的待傳項目與本文，留收據（`state=accepted`）；`samples`、`events` 不動。 |
| `200` 但收據不符 | `quarantined`（`receipt_mismatch`），不清理。 |
| `409`、`403`、`413`、`422` 與其他 `4xx` | `quarantined`（原因取自回應的 `reason`），不重試、不換 ID。 |
| `429`、`5xx`、重新導向（`3xx`）、逾時、連線失敗（含雲端在握手拒絕憑證）或回應被截斷 | 保留，依 `Retry-After`（上限 1 小時；沒有時指數退避，上限 300 秒）加抖動後送同一份位元組；期間新紀錄照常組批。重新導向不跟隨：跟隨會把 POST 變成 GET，批次到不了 Ingest。 |

- **隔離與逾期。** 自 `batch_created_at` 起 7 日仍未被接收的批次轉 `quarantined`（`retry_window_expired`）。隔離的批次保留本文與待傳項目，可用 `SELECT batch_id, quarantine_reason, last_status, last_error FROM uplink_batches WHERE state = 'quarantined'` 查看；整批被拒後以新批次重送合法紀錄是人工確認後的步驟，本片未提供。
- **沒有開機資料的樣本。** 沒有 `boot` 行的 stream 沒有韌體、感測器與配置版本，雲端要求這些欄位，所以以字串 `unknown` 送出。讀取失敗的指標值為 `null`、品質 `missing`，Pi 不知道原因，不帶 `error_code`。`metrics` 含 `temp_c`、`rh_pct`、`light_raw`、`dust_raw`、`co_raw`、`sound_raw` 六個鍵，形狀都是 `{"value", "quality"}`；來自舊格式行的樣本省略沒有回報的鍵（沒有 `dust_raw`、`co_raw` 的舊行省略這兩個，韌體 0.4.0 的行省略 `sound_raw`）。
- **身分問題與隔離。** 閘道在握手拒絕憑證（沒有憑證、CA 不明、已過期）時關閉連線，批次留在佇列、依退避重試。停用後的 `403 reporter_not_active`、不在指派內的 `403 not_assigned` 是對批次的回應，依上表隔離；整批被拒後以新批次重送是人工確認後的步驟，本片未提供。

## Heartbeat、期望配置與回補（C3）

選配，不列入 M2 本機驗收。語義以[共同契約](../../docs/track-a/system-design.md#在線狀態與期望配置)與[雲端設計](../../docs/track-a/cloud-design.md#8-heartbeat期望配置與回補)為準；對端是 [`track-a/cloud`](../cloud/README.md) 的 Device API，與遙測走同一個 mTLS 入口但不同路徑、不同服務。

```bash
telehealth-edge heartbeat --cloud-url https://device.telehealth.test:8443     # 與 uplink 共用 enroll 產生的身分
sudo systemctl enable --now telehealth-heartbeat                              # 環境檔與 uplink 相同
```

- **獨立的程序與連線。** `heartbeat` 與 `uplink` 只透過資料庫溝通：前者寫 `edge_config` 與 `backfill_jobs`，後者讀它們、執行。批次積壓、退避或卡住的上傳不會延遲 heartbeat；heartbeat 不排隊，連不上時下一次送的是新的觀察。https 時沒有身分就以錯誤退出並提示 `enroll`。
- **快照內容。** 每個裝置一筆：`link_state`（`attached`、`disconnected`、`unknown`）與 Pi 觀察它的時間 `observed_at`、最後收件時間、韌體與感測器版本、各 stream 的 `first_seq`、`last_seq`、`delivered_count` 與 `untimed_count`；另有待傳批次數與最舊待傳批次的建立時間、已套用的配置版本與拒絕原因、憑證到期時間、`clock_synced`。`link_state` 取自 collector 最後一次對 USB 的觀察；collector 沒在跑或心跳過期時是 `unknown`，不憑 Pi 在線推斷 UNO 還接著。時鐘未同步時 `observed_at` 為 `null`。快照在單一讀取交易內產生，所以計數與佇列描述同一個時刻。
- **`delivered_count` 不是「已保存」。** 它只數佇列項目已刪除（雲端已接收）的樣本，不含還在佇列或批次裡的；否則每個在途的批次都會被雲端看成缺口。這是對共同契約「已保存樣本數」的讀法，契約已據此註明。列入的 stream 是該裝置最新的 32 個，且（時鐘可信時）最後一筆樣本在 7 日內；本機歷史實際上不刪。
- **期望配置。** 回應的 `config_version` 與目前不同才套用，版本須為 1 至 128 個字元。三個設定項（`batch_period_s`、`heartbeat_period_s`、`backfill_records_per_min`）都必填、值要在範圍內。不合規的配置會被拒絕，舊設定照舊；每次 heartbeat 會回報被拒的版本與原因（各最多 128 個字元），直到套用了別的版本。雲端日後新增的設定項會被忽略，不是拒絕。套用的結果存在 `edge_config`，重啟後仍在，uplink 每個週期從資料庫讀。沒有配置時以環境變數為準。
- **上報相位。** 回應帶 `report_phase_s`（依 reporter 雜湊，與版本無關）。時鐘可信時，uplink 與 heartbeat 把下一次執行對準「週期的整數倍加相位模該週期」，讓一起重啟的整批 Pi 不在同一秒上報；時鐘未同步時沒有邊界可對，等一個週期。
- **回補。** 雲端會指定部署、stream 與 seq 範圍。uplink 只回補該部署已被接收且有可信時間的紀錄：先是 seq 範圍內的樣本，再是同一 stream 的事件。超過 8 日的紀錄不重送，以免超過雲端預設的回補寬限期而使整批被拒。符合條件的紀錄凍結成**新批次**，保留原紀錄鍵與內容。`backfill_records_per_min` 換算為每週期的組批與傳送額度；待送的回補批次會先占用組批額度。額度用完後，剩餘回補批次留到下一週期，一般遙測不必等它們。
- **工作的結局。** 全部凍結的批次都被接收是 `done`，任一批被隔離是 `failed`；兩者都在 heartbeat 回報（`state`、`resent`），直到雲端不再列出該請求才刪除。雲端先結案時，還沒做完的工作改為 `cancelled`、不再凍結新批次，下一次 heartbeat 後刪除。
- **失敗時的等待。** heartbeat 失敗（連線、`429`、`5xx`、`4xx`、無法使用的回應）時依 `Retry-After`（上限 1 小時），沒有時指數退避（上限 300 秒），加抖動；成功後回到配置的週期。`403`（停用、未指派）也只是記錯誤並以慢速重試，不停止程序。
- **還沒做。** 診斷日誌額度（Pi 還沒有上傳日誌的程式，所以沒有可限額的對象，雲端的配置也沒有這一項）與 Pi 程式更新。
