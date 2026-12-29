# Track A 雲端：收件、遙測庫、裝置身分、heartbeat、查詢 API 與 Grafana 前端（C2、C3、C4；AWS 部署見 C5）

[Roadmap](../../docs/track-a/roadmap.md#雲端交付與-pi-端平行) 的 C2、C3 與 C4 切片。語義以[雲端設計](../../docs/track-a/cloud-design.md#4-遙測收件)（收件）、[裝置身分與註冊](../../docs/track-a/cloud-design.md#3-裝置身分與註冊)、[heartbeat、期望配置與回補](../../docs/track-a/cloud-design.md#8-heartbeat期望配置與回補)與[共同契約](../../docs/track-a/system-design.md#邊緣與雲端的共同契約)為準。

| 元件 | 內容 |
|---|---|
| `telehealth-cloud serve` | FastAPI Ingest：`POST /v1/telemetry/batches`、`GET /healthz`。`--role provisioning` 改跑配對與憑證更新服務；`--role device` 改跑 Device API（`POST /v1/heartbeat`）；`--role query` 改跑唯讀的 Query API（見下方「瀏覽器前端與 Query API」）。 |
| `telehealth-cloud reconcile` | 回補比對：每個週期比較各 Pi 回報「已被雲端接收」的樣本數與遙測庫的 `stream_watermark`（兩邊都以裝置、部署、stream 計數），差距持續兩個 heartbeat 週期就建立回補請求；stream 不再回報或裝置已不在指派期間內的請求以 `withdrawn` 結案。 |
| `telehealth-cloud migrate` | 套用遙測庫（`migrations/`，PostgreSQL＋TimescaleDB）與控制庫（`migrations_control/`，PostgreSQL）的 schema。 |
| `telehealth-cloud admin` | 操作者的註冊指令：租戶、部署、裝置、Pi、指派、claim token、停用，以及期望配置（`add-config`、`assign-config`、`set-group`）與 `status`（在線、配置是否收斂、回補請求），和 Query API 的 token（`issue-query-token`、`list-query-tokens`、`revoke-query-token`）；`revoke-claims` 作廢某台 Pi 尚未使用的 claim。`claim` 與 `issue-query-token` 預設把 token 印到終端機一次；加 `--deliver-to-secret <id>` 改成把 token 寫進一個新的 AWS Secrets Manager secret，輸出只有 secret 名稱（AWS 部署的 `run-task.sh` 自動這樣做，見 [AWS 部署](deploy/aws/README.md#發出的-token)）。配置版本名稱 1 至 128 字元（Pi 的 heartbeat 要把它帶回來）；`status` 把 Pi 回報的文字中的控制字元寫成跳脫序列。直接連控制庫，網路上沒有對應端點。 |
| `telehealth-fake-pi` | 假 Pi 客戶端：凍結批次位元組、依契約重送、核對收據 digest；可帶用戶端憑證。 |
| `telehealth-cloud wearable` | Garmin 穿戴資料的操作指令（[設計](../../docs/track-a/garmin-design.md)）：`issue-code`（發給參與者的單次登錄碼）、`load`（把 receiver 存在 S3 的原始物件解碼入遙測庫的 `wearable_*` 表）、`refresh-tokens`（續期快到期的 Garmin token）、`withdraw`（參與者退出：結束授權期間、向 Garmin 解除註冊、刪 token，加 `--delete-data` 才刪資料）。要 AWS 認證與 `TELEHEALTH_WEARABLE_*` 環境變數（名稱見 `wearable_cli.py`）。 |
| [`deploy/garmin`](deploy/garmin/README.md) | Garmin 資料的 receiver 堆疊（AWS，與 C5 分開部署）：API Gateway HTTP API 加兩個 Lambda（`telehealth_cloud/garmin_*.py`）：同意頁與 OAuth callback、Health API push receiver；S3 原始物件、DynamoDB 授權名冊、Secrets Manager。已部署到雪梨（2026-12-12）。 |
| `compose.yaml` | `db`（遙測庫）、`control-db`（控制庫）、`migrate`、`ca-init`（一次性建 CA）、`ca`（step-ca）、`provisioning`、`ingest`、`device`、`query`、`grafana`、`reconciler`、`gateway`（nginx，mTLS 終端）。 |
| `grafana/` | Grafana OSS 映像：兩個唯讀資料來源（遙測庫、控制庫）與八張 Track A 儀表板（RHR 預測、自由比較、總覽、裝置時間軸、六項指標、艦隊與可靠度、資料庫與收件、Garmin 穿戴）和一組告警規則都由檔案供應；`provisioning-aws` 另加 CloudWatch 資料來源與三張 AWS 儀表板（「AWS 服務與日誌」：各 API 的健康與請求層指標、日誌量與摘要；「AWS 基礎設施」：ECS、RDS、遙測主機；「AWS Garmin 穿戴管線」：兩個 Lambda、Garmin API Gateway、綁定表 DynamoDB、原始資料桶、排程觸發、警報指標與錯誤日誌），只給 AWS 部署用。AWS 上跑在 Fargate，經 CloudFront 的預設網址（有公開憑證）從任何網路開啟，內部 ALB 沒有公開位址（[`deploy/aws/grafana.tf`](deploy/aws/grafana.tf)，[說明](grafana/README.md)）。 |

## 做了什麼，沒做什麼

| 已做 | 還沒做（所屬切片） |
|---|---|
| 同步收件：收據、批次層與紀錄層冪等、`409`、`413`／`422` 拒收、`429`／`503` 加 `Retry-After`。 | 每台、每租戶的速率限制；20–50 ms 合併提交（規模化時才需要，C6）。 |
| 遙測庫：`telemetry_point`、`device_event`、`batch_receipt`、`batch_payload`、`latest_metric`、`stream_watermark`、`rule_outbox`、`sample_context`、`metric_catalog`。保留與壓縮：原始 30 日、10 日後轉 columnstore、收據 14 日。指標目錄 `metric_catalog` 有六項：`temp_c`、`rh_pct`、`light_raw`、`dust_raw`（粉塵，未校正 ADC，單位 `raw_count`，0–1023，不換算成 µg/m³）、`co_raw`（一氧化碳 MQ-7，未校正 ADC，單位 `raw_count`，0–1023，不換算成 ppm，也不是警報或安全讀值）、`sound_raw`（環境聲音，MAX4466 麥克風放大器（韌體 0.5.0 為 MAX9814）一個取樣視窗的交流分量 RMS，未校正 ADC，單位 `raw_count`，0–1023，不是 dB、dB SPL 或響度；尺度取決於放大器（MAX4466 的增益由模組上的微調電阻決定，MAX9814 有自動增益控制），只在同一個 `sensor_revision` 內比較；不錄音、不儲存、不傳送音訊，只有每個間隔一個數字；對聲音的反應沒有測試）；`dust_raw` 與 `co_raw` 由遷移 `003` 加入，`sound_raw` 由遷移 `004` 加入，缺其中任何一項的舊 Pi 批次照常收。 | [每租戶的唯讀資料來源與連續彙總](../../docs/track-a/cloud-design.md#6-時間序列查詢與彙總)、批次歸檔工作、規則評估（期末後）。 |
| 裝置身分（C4）：claim token 配對、專案 CA（step-ca）簽發、mTLS、控制庫的註冊與指派、`401`／`403`、60 秒授權快取、憑證更新、停用即撤銷。 | 單張憑證的撤銷與 CRL：撤銷的單位是 Pi（停用 reporter），不是某一張憑證。AWS Private CA（C5 改用 step-ca，見下一列）。 |
| 單一副本的同時處理上限（`429`）。 | |
| AWS 簡易部署（C5）：[Terraform 模組](deploy/aws/README.md)（ALB mTLS、ECS on Fargate、RDS 控制庫、EC2 上的 TimescaleDB、step-ca）、`bootstrap-pki.sh`、`push-image.sh`、`run-task.sh`，離線測試與 tflint 通過。 | 2026-12-12 部署到雪梨，2026-12-13 至 12-24 兩台實機 Pi 經 ALB 的 mTLS 上報；ALB 對重複憑證標頭的行為沒有驗證。AWS Private CA、多可用區、可觀測性與 Kubernetes 不做。 |
| Heartbeat（C3）：Device API 只讀寫控制庫，快照以較新者為準，回應帶期望配置、上報相位與回補請求；期望配置依 reporter、群組、預設的順序指派、版本不可變；回補比對與請求。 | 通知規則與過時掃描（讀 `device_presence`）、Pi 程式更新、診斷日誌額度、每台與每租戶的 heartbeat 速率限制（期末後）。 |
| 瀏覽器前端與查詢：Grafana 經唯讀角色 `telehealth_reader` 讀兩個庫；JSON Query API（`/api/metrics`、`overview`、`devices/{id}/timeline`、`samples`、`events`）以每租戶的 bearer token 限定範圍，每序列 1,200 點、每請求 6,000 點，點數太多時改回時間桶（最小值、最大值、平均、有效筆數與樣本數；缺測的桶沒有平均，沒有資料的桶不出現，不補零）。 | 沒有連續彙總：Query API 的時間桶在查詢時從原始列算，歷史受原始保留的 30 日限制；Grafana 在範圍超過 6 小時時讀 5 分鐘彙整（[說明](grafana/README.md#儀表板)）。Grafana 只有一個組織，登入的人看得到所有部署（Query API 才依租戶）。匯出沒有獨立的查詢預算。 |

## 安裝與測試

資料庫測試要一台 TimescaleDB（標準 PostgreSQL 沒有 `create_hypertable`）。用 compose 的同一個映像；控制庫的測試用同一台伺服器上的另一個暫時資料庫：

```bash
docker run -d --name telehealth-test-db -e POSTGRES_PASSWORD=pw -p 55432:5432 timescale/timescaledb:2.17.2-pg16
cd track-a/cloud
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
export TELEHEALTH_TEST_DATABASE_URL=postgresql://postgres:pw@localhost:55432/postgres
pytest
```

測試在該伺服器上建暫時的資料庫並在結束時刪除。沒設 `TELEHEALTH_TEST_DATABASE_URL` 時，資料庫測試會略過（`CI` 環境變數存在時改為失敗，避免漏測卻顯示通過）。`tests/test_batch.py` 不需要資料庫。

`tests/test_stack.py` 起一整套 compose（step-ca、nginx、兩個資料庫、Ingest、Device API、provisioning、Query API、Grafana 與 reconciler）驗收憑證情境、heartbeat 的閘道路徑、Query API 經閘道以租戶 token 回資料，以及 Grafana 五張 Track A 儀表板的每一條 SQL（面板、事件標註、變數）都對兩個庫執行成功；另送入一批晚到的回補與一台換過部署的 UNO，檢查收件面板依收件時間計入回補、各 UNO 收件狀況每個（UNO、部署）一列。要 Docker、會建映像，約 2 分鐘，所以要明確開啟：

```bash
TELEHEALTH_STACK_TESTS=1 pytest tests/test_stack.py -s
```

## 啟動、配對與試送

Pi 只經 `gateway` 進來：`8443` 是 mTLS（遙測、heartbeat、憑證更新），`8444` 是只要 TLS 的配對入口。Ingest、Device API 與 provisioning 沒有對外連接埠，這是它們信任 `gateway` 轉送的憑證標頭的前提。

```bash
cd track-a/cloud
docker compose up -d --build --wait

# 操作者登記：租戶、部署、UNO、Pi，並把 UNO 指派給這台 Pi 與部署
A="docker compose run --rm -T --no-deps ingest telehealth-cloud admin"
$A add-tenant t1 --name Demo
$A add-deployment install-042 --tenant t1 --name Home
$A add-device uno-001 --tenant t1
$A add-reporter rp-001 --tenant t1
$A assign --reporter rp-001 --device uno-001 --deployment install-042
$A claim rp-001            # 印出 reporter_id 與一次性 claim_token；只顯示這一次

# 取專案根 CA，交給 Pi（用於配對入口與之後所有連線的信任根）
docker compose cp ca:/home/step/certs/root_ca.crt ./root_ca.crt
```

Pi 端以 `telehealth-edge enroll` 完成配對（見 [edge README](../edge/README.md#上報雲端c1-待傳與組批)），之後可用假 Pi 對 mTLS 入口試送：

```bash
telehealth-fake-pi --url https://localhost:8443 --identity identity.pem --ca root_ca.crt \
    --device-id uno-001 --deployment-id install-042 --batches 3 --samples-per-batch 12
telehealth-cloud admin disable-reporter rp-001      # 撤銷：快取期限（預設 60 秒）內生效
docker compose down -v                              # 連資料與 CA 一起刪
```

`gateway` 的憑證預設涵蓋 `device.telehealth.test`、`provision.telehealth.test`、`localhost` 與 `127.0.0.1`。展示時 Pi 以筆電的熱點位址連線，要在**第一次**啟動前加上：`TELEHEALTH_EXTRA_SANS="192.168.4.2" docker compose up -d`（CA 已建立後再改要先 `down -v`）。`TELEHEALTH_DEVICE_PORT`、`TELEHEALTH_PROVISION_PORT`、`TELEHEALTH_DB_PORT`、`TELEHEALTH_CONTROL_DB_PORT`、`TELEHEALTH_DB_PASSWORD` 可改連接埠與密碼。

**升級已經在跑的 compose。** 這一版把收件與對帳的鎖從 advisory lock 改成資料表的行鎖，新舊 ingest 與 reconciler 不互相排斥，換版時同時跑會讓同一個批次被記兩次。所以不要在服務還在跑時 `docker compose up -d --build`：先 `docker compose down`（不帶 `-v`，資料與 CA 保留），再 `docker compose up -d --build --wait`；`migrate` 在所有服務之前跑完（新增兩個 migration：鎖表與唯讀角色的加強，控制庫另有 `query_token.expires_at`，既有的 token 從遷移起算 90 天後到期）。只想先遷移也可以：`docker compose stop ingest reconciler device query provisioning`，`docker compose run --rm migrate`，再 `up`。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `TELEHEALTH_DATABASE_URL` | `postgresql://telehealth:telehealth@localhost:5432/telehealth` | 遙測庫。 |
| `TELEHEALTH_CONTROL_DATABASE_URL` | `postgresql://telehealth:telehealth@localhost:5433/telehealth_control` | 控制庫（註冊、憑證、指派、claim）。 |
| `TELEHEALTH_AUTH_CACHE_TTL_S` | `60` | 註冊庫答案的快取期限。停用的 Pi 最久在這段時間後被拒；控制庫故障時，過期的答案不沿用，收件回 `503`。 |
| `TELEHEALTH_BACKFILL_WINDOW_S` | `691200`（8 天） | 指派結束後，期間內的積壓還能送進來的時間。Pi 對一批最多重試 7 天，所以多給一天；之後該指派的批次回 `403 backfill_expired`。 |
| `TELEHEALTH_MAX_INFLIGHT` | `32` | 每個服務程序同時處理的請求數；超過回 `429`。Ingest 與 Device API 各自計算。 |
| `TELEHEALTH_RECONCILE_INTERVAL_S` | `30` | 只在 compose：`reconciler` 兩次比對之間的秒數（`telehealth-cloud reconcile --interval`）。 |
| `TELEHEALTH_POOL_MAX` | `10` | 每個資料庫的連線池上限。 |
| `TELEHEALTH_POOL_TIMEOUT_S` | `2` | 等不到連線就回 `503` 的秒數。 |
| `TELEHEALTH_RETRY_AFTER_S` | `5` | `429`／`503` 的 `Retry-After`。 |
| `TELEHEALTH_TRUSTED_PROXY_HOPS` | `1` | 只有 Query API：前面有幾層會把所見對端附加到 `X-Forwarded-For` 的代理（ALB 是 1，本機 compose 的 nginx 是 1）。用戶端位址取由右數來的第這麼多個，其餘是用戶端自己寫的，不採信。直接對外而前面沒有代理時設 `0`，改用 socket 對端；否則用戶端可以偽造 `X-Forwarded-For` 來洗掉失敗額度。 |
| `TELEHEALTH_QUERY_TENANT_INFLIGHT` | `8` | 只有 Query API：每個租戶同時處理的請求數；與 `TELEHEALTH_MAX_INFLIGHT`（全部租戶合計）先到者回 `429`。 |
| `TELEHEALTH_QUERY_VERIFY_INFLIGHT` | `4` | 只有 Query API：同時進行的 token 查詢數，獨立於上面的處理上限；滿了回 `429`，一波格式正確的錯誤 token 最多佔住這麼多條控制庫連線。 |
| `TELEHEALTH_QUERY_AUTH_FAILURES`、`TELEHEALTH_QUERY_AUTH_WINDOW_S`、`TELEHEALTH_QUERY_AUTH_MAX_SOURCES` | `20`、`60`、`10000` | 只有 Query API：同一來源在一個時間窗內可以送幾次缺少、格式錯誤或不認得的 token；用完後到時間窗結束為止一律回 `429`，不查資料庫。最多記住這麼多個來源，滿了就忘掉最舊的時間窗，記憶體不隨攻擊者數量成長。 |
| `TELEHEALTH_READER_PASSWORD` | 無（compose：`telehealth-reader`） | 唯讀角色 `telehealth_reader` 的登入密碼。`migrate` 在兩個庫上設定；沒設就沒有登入，Grafana 連不上。Grafana 容器也讀這個變數。 |
| `TELEHEALTH_GRAFANA_ADMIN_PASSWORD`、`TELEHEALTH_GRAFANA_PORT`、`TELEHEALTH_QUERY_PORT` | `admin`、`3000`（只綁 127.0.0.1）、`8445` | 只在 compose：Grafana 管理員密碼、Grafana 與 Query API 對外的連接埠。 |
| `TELEHEALTH_TOKENS_TO_SECRET_ONLY` | 無 | 只在 AWS 的 `admin` 任務設為 `1`：設了之後 `claim` 與 `issue-query-token` 沒有 `--deliver-to-secret` 就拒絕執行，不印 token。這是護欄，不是邊界：能對 `admin` task definition 呼叫 `ecs:RunTask` 的人可以覆寫它。 |
| `TELEHEALTH_CA_URL`、`TELEHEALTH_CA_ROOT`、`TELEHEALTH_CA_PROVISIONER`、`TELEHEALTH_CA_PROVISIONER_KEY` | `https://ca:9000`、無、`pi-provisioning`、無 | 只有 provisioning 用：step-ca 的位址、根憑證、provisioner 名稱與簽 token 的私鑰。 |

## 瀏覽器前端與 Query API

**Grafana**（`http://127.0.0.1:3000`，帳號 `admin`，密碼見上表）是瀏覽器前端，取代自製網頁。預設首頁「RHR 預測」（隔天靜息心率的分布與各因子的貢獻；每位參與者與每台 UNO 的今天 vs 平常、最近 14 天的每日矩陣、睡眠期間與白天的環境收在下方的收合列，模型與資料流見[隔天靜息心率的分布預測](../../docs/track-a/risk-distribution.md)）與「自由比較」（疊圖或並排看選定的 UNO、參與者與指標，可和前幾期比）讀 `012_insight_views.sql` 的視圖，UNO 與參與者各自選，不用 `deployment_id` 配對；「Track A 總覽」列出 Pi 在線狀態（含 Pi 時鐘與配置錯誤）、UNO 掛接、每個 UNO 的最新讀值、最近的回補請求與各 stream 的對帳（Pi 回報的已送達筆數與無時間樣本）；「Track A 裝置時間軸」選部署、UNO、時間基準與指標，每個指標一張圖（平均、最小、最大，缺測處斷線不補零）、每個時間桶的樣本數、品質統計、事件與原始樣本，裝置事件同時標在圖上。圖依樣本時間（`timeline_at`）排列，回補送來的舊樣本出現在它原本的時間；這個時間是 Pi 收件時間，不是 UNO 採樣時間；ADC 指標是未校正的原始計數。第一次登入 Grafana 會要求改掉預設密碼，展示時可跳過；其他環境先設 `TELEHEALTH_GRAFANA_ADMIN_PASSWORD`。

「Track A 六項指標」把一台 UNO 的六個指標畫在同一頁（同樣依部署、UNO 與時間基準選，只畫有效值，缺測處斷線；光線、粉塵、MQ-7 一氧化碳與聲音都是未校正的 ADC 計數，不是物理單位，也不是安全讀值）；「艦隊與可靠度」把同一部署的所有 UNO 並排：同一指標的比較、無效與缺測比例、開機後經過的時間、重啟與 USB 中斷、事件統計、時間基準比例。「Garmin 穿戴」畫每位參與者的心率、呼吸、壓力（含無法量測的原因）、Body Battery、步數、每日靜息心率、睡眠（階段時間軸、睡眠中呼吸、評分細項）、每日摘要、Move IQ 活動，以及資料最新到哪、實際收過哪些 summary 類型、loader 狀態與版本衝突；只讀歸屬後的三個視圖（`wearable_sample_attributed`、`wearable_sleep_effective`、`wearable_summary_attributed`）與三個不含使用者識別的狀態視圖，讀不到授權期間之外的值，也讀不到 `wearable_*` 基底表。只畫確實收到資料的類型，沒有資料的（血氧、HRV 等）不放面板。

「Track A 資料庫與收件」看系統本身的狀況：收件量、無效比例與送達延遲（依雲端收件時間 `received_at`，回補送來的舊樣本算在它被收下的時間；這幾個面板讀 `ingest_batch`，每個收下的批次一列，收件時由同一筆交易寫入，所以範圍拉長也不會變慢；UNO 可以多選，圖依 UNO 分色，遷移 016 把之前收下的批次補進去）、各 UNO 與部署的最後樣本時間和累計樣本數（每個 UNO 與部署一列）；遙測庫（TimescaleDB）的大小、連線、快取命中率、每張 hypertable 的大小與壓縮、保留策略、背景工作與 chunk；控制庫的大小、連線與註冊資料筆數。這張儀表板只讀資料庫，所以只能從資料判斷收件正不正常。**各 API 自己的請求數、4xx／5xx 與回應時間沒有指標來源，本機 compose 看不到；**AWS 部署的 ALB 每個服務一個 target group，這些在「AWS 服務與日誌」儀表板。

日誌是裝置數乘上上報頻率的函數，所以「AWS 服務與日誌」另有日誌區：日誌事件數與位元組（CloudWatch 的 `AWS/Logs` 指標）、各服務的筆數與其中請求存取行的占比、依原因計數的拒收摘要、依服務與等級計數的警告與錯誤摘要、拒收與錯誤的趨勢，以及用 Logs Insights 的 `pattern` 把相似訊息歸類。服務拒收請求時會記一行 `rejected <狀態碼> <原因>: <細節>`，細節含裝置與部署編號，所以摘要只依原因計數。**服務的 INFO 日誌要由 `serve` 設定 logging 才會輸出；舊版沒有設定，拒收原因整個沒有被記下來（`tests/test_service_logging.py` 檢查）。**

Grafana 用唯讀角色 `telehealth_reader` 連兩個庫。**Grafana 是跨租戶的營運主控台，不是租戶介面。** Grafana 讓每個組織成員（Viewer 也是）透過資料來源送任意 SQL，所以能登入的人就能對這個角色讀得到的一切下任意 SELECT：所有租戶與部署的遙測、註冊資料與在線狀態。Grafana 只有一個組織，沒有依租戶的限制；租戶只能用 Query API，不要給租戶 Grafana 帳號。

角色的保證是權限，不是設定。下面每一項寫明它保證什麼、不保證什麼；「測試」指 `tests/test_reader_role.py`：

- **讀得到的只有儀表板要看的表。** 讀不到 claim、憑證、Query API token、批次本文、收據、規則佇列與協調用的表（`schema_migrations`、`batch_lock`、`coordination_lock`）；不能寫入、建立或刪除物件、`COPY` 進資料表或出到伺服器檔案與程式、切換成別的角色，也不能中止或取消別的角色的連線。測試逐項檢查。
- **應用程式自己的協調鎖，唯讀角色取不到。** 應用程式不用 advisory lock：`migrate` 鎖 `schema_migrations`，收件鎖 `batch_lock` 的一列（批次鍵的雜湊分到 1,024 列，重送同一批次排隊，不同批次幾乎不互相等），對帳鎖 `coordination_lock` 的一列。取這些行鎖與表鎖都要對該表有 UPDATE 或更高的權限，唯讀角色一個也沒有。測試讓唯讀連線持有舊的固定鍵、批次鍵與三千多個各種形式的 advisory lock，`migrate`（兩個同時跑）、收件與對帳照常完成。這一項保證的是「不會被它卡住」，不是「它不能耗資源」。
- **advisory lock 本身，只有 `migrate` 以 superuser 執行的資料庫擋得住。** 函式預設 PUBLIC 可執行，權限在 `pg_catalog` 的函式上（每個資料庫各一份），只有 superuser 撤得掉，對別人 `REVOKE` 只會警告。`migrate` 以 superuser 執行時（本機 compose 的兩個庫、AWS 的遙測庫，`POSTGRES_USER` 是 superuser）會撤銷，測試確認唯讀角色呼叫十六種 advisory lock 函式都被拒。**RDS 的 master 不是 superuser（RDS 本身沒驗證），撤銷不會生效；測試用非 superuser 的資料庫擁有者確認：`migrate` 跑得完、撤銷被略過、唯讀角色仍取得到 advisory lock。** PostgreSQL 把 advisory lock 與一般的表鎖、行鎖放在同一個共用鎖表，容量是整台伺服器共用的。所以在撤銷不了的資料庫（RDS 控制庫），唯讀連線可以把共用鎖容量用盡：本機實測，一句 `SELECT pg_advisory_lock(g) FROM generate_series(1, 200000) g` 得到 `out of shared memory`，鎖留到連線結束，期間連新連線都失敗（連 superuser 也一樣）。這個情境沒有寫成測試，也沒有被擋下；上面「取不到」那一項不能防它。能排除的只有把該資料來源指到唯讀副本（鎖表獨立，沒做）或限制誰能登入 Grafana。撤銷了 advisory lock 的資料庫，仍有一般查詢的表鎖：一個交易只鎖它讀的表與 chunk，量遠小於上述，但沒有量過，也沒有測試。
- **逾時與連線數只約束沒有惡意的使用。** 角色預設唯讀、語句 15 秒、鎖等待 5 秒、交易閒置 30 秒、連線閒置 15 分鐘、最多 12 條連線；測試確認這些預設值存在。它們只是預設值，連線自己可以 `SET` 掉（任意 SQL 能送 `SET statement_timeout = 0`），所以不是保證。Grafana 的資料來源另外限制每個庫最多 5 條連線、閒置 2 條；`connMaxLifetime`（300 秒）只限制連線被**重複使用**的年齡，不會中止一條已經借出、正在執行的連線，所以擋不了一個一直在跑的工作階段。惡意的 Viewer 可以長時間開著一個讀取交易（持有表的 ACCESS SHARE），延後那張表上的 DDL 與 Timescale 的壓縮、保留工作；`migrate` 的 DDL 等鎖最多 10 秒就失敗，不會讓排在它後面的寫入一起卡住，把該交易斷掉後重跑即可（測試確認）。它也能建暫存表占磁碟，這沒有擋。

**Query API**（`https://localhost:8445`，TLS 加 `Authorization: Bearer <token>`，不要求用戶端憑證）給 Grafana 以外的用戶端。token 只屬一個租戶，只存雜湊；每個 token 都會過期（`--ttl-days`，預設 90，上限 365），過期與撤銷對撤銷提交之後才開始的授權查詢生效（已經通過授權、正在處理的請求不受影響）；服務不快取 token 的答案，60 秒的授權快取只用在 Pi 的憑證；別的租戶的裝置與部署一律回 `404`，不證實它們存在。服務對兩個庫都以唯讀交易連線。

**進入順序與上限**（`telehealth_cloud/admission.py`，都在記憶體內、有上界）：請求先過不碰資料庫的檢查，再查 token，最後才佔處理名額。(1) 沒有 `Authorization: Bearer`、或 token 不是我們簽發的格式（`secrets.token_urlsafe(32)`：43 個字元，只含 `A-Z a-z 0-9 - _`）直接回 `401`，不查資料庫，也不佔任何名額。(2) 每個來源有失敗額度：時間窗內第 20 次缺少、格式錯誤或不認得的 token 之後，該來源回 `429`（`too_many_auth_failures`），`Retry-After` 是到時間窗結束的秒數，不查資料庫；別的來源與成功的驗證不受影響（同一個來源，包括 NAT 後面共用一個位址的用戶端，共用同一份額度）。(3) token 查詢有自己的小池（預設 4），滿了回 `429`（`verification_busy`）；它與處理名額分開，所以一波格式正確的錯誤 token 搶不走正常請求的名額。(4) 驗證通過後，每個租戶同時最多 8 個請求（`tenant_overloaded`），全程序合計最多 `TELEHEALTH_MAX_INFLIGHT`（`overloaded`）；超過都回 `429`，所以單一租戶佔不滿所有 worker。上述 `429` 都帶 `Retry-After`，`overloaded` 類是 `TELEHEALTH_RETRY_AFTER_S`。token 是否有效不做任何快取，只記失敗次數。

來源是 `X-Forwarded-For` 由右數來第 `TELEHEALTH_TRUSTED_PROXY_HOPS` 個位址（IPv6 以 /64 為一個來源），缺少或不是位址時退回 socket 對端。ALB 把真正的對端附加在最後，本機 gateway 直接把標頭改寫成 `$remote_addr`，所以用戶端自己寫的值不會被採信。**Query API 前面沒有代理時必須把它設為 `0`。**

```bash
$A issue-query-token t1 --label demo      # 印出 token_id、token 與到期時間；token 只顯示這一次
$A issue-query-token t1 --label ci --ttl-days 30
$A list-query-tokens                      # id、租戶、標籤、到期與狀態（active、expired、revoked），不含 token
curl --cacert root_ca.crt -H "Authorization: Bearer $TOKEN" \
    "https://localhost:8445/api/devices/uno-001/timeline?deployment_id=install-042&from=2026-12-08T00:00:00Z&to=2026-12-08T06:00:00Z"
$A revoke-query-token 1
$A revoke-claims rp-001                   # 作廢 rp-001 尚未使用的 claim；Pi 本身不受影響，需要時再 claim
```

AWS 的 `admin` 任務輸出是 CloudWatch 日誌，所以那裡的 `claim` 與 `issue-query-token` 一律以 `--deliver-to-secret` 把 token 交給 Secrets Manager，不印出（`TELEHEALTH_TOKENS_TO_SECRET_ONLY`，見下表）；token 先寫進 secret，之後才在短交易裡登記雜湊（寫入 AWS 時不持有資料庫鎖，停用 reporter 不會被擋）；沒登記成功就沒有可用的 token，留下的 secret 是無害的孤兒，錯誤訊息會印出它的名稱，請刪除（`tests/test_issued_tokens.py`）。Secrets Manager 在操作者刪除之前一直存著明文。`TELEHEALTH_TOKENS_TO_SECRET_ONLY` 是防止出錯的護欄，不是邊界：能呼叫 `ecs:RunTask` 的人可以覆寫環境變數，見 AWS README。

| 路徑 | 參數 | 回傳 |
|---|---|---|
| `GET /api/metrics` | | 指標目錄。 |
| `GET /api/overview` | | 租戶的部署、指派中的 UNO 與最新讀值、Pi 在線狀態（超過 3 個 heartbeat 週期沒回報是 `stale`）。帶 `ETag`，`If-None-Match` 相符回 `304`。 |
| `GET /api/devices/{id}/timeline` | `deployment_id`（必填）、`time_basis`（`edge_received`、`cloud_received`）、`from`、`to`（要帶 UTC 偏移或 `Z`，預設最近 24 小時，最長 31 天）、`metrics`、`max_points`（100 至 1,200） | 每個指標一條序列。原始點數放得下就回原始點（`resolution: raw`），否則回能放進預算的最細時間桶（`resolution: bucket`、`bucket_width_s`）。 |
| `GET /api/devices/{id}/samples` | 同上，加 `limit`（1 至 500）、`cursor` | 樣本新到舊，每個樣本帶全部指標與韌體、感測器、配置版本；`next_cursor` 固定同一個裝置、部署、時間基準與時間窗。 |
| `GET /api/devices/{id}/events` | `deployment_id`、`from`、`to`、`limit`、`cursor` | 裝置事件新到舊。 |

錯誤是 `{"status": "rejected", "reason": …, "detail": …}`：`401`（`token_required`、`token_invalid`，帶 `WWW-Authenticate: Bearer`）、`404`（`deployment_not_found`、`device_not_found`）、`422`（`invalid_parameter`、`invalid_window`、`unknown_metric`、`invalid_cursor`、`cursor_mismatch`）；`429`（`too_many_auth_failures`、`verification_busy`、`tenant_overloaded`、`overloaded`，見上，含義是「現在不行，稍後同樣的請求可以」）；資料庫不可用或單一查詢超過 5 秒是 `503`，都帶 `Retry-After`。

## 回應

請求本文是 Pi 凍結的 JSON UTF-8 位元組（`envhealth.batch.v1`），可用 `Content-Encoding: gzip`。壓縮後上限 1 MiB，解壓後 4 MiB、1,000 筆。`batch_digest` 是**解壓後**位元組的 SHA-256，與是否壓縮無關。

| 狀態 | `status` | `reason` | 寫入 |
|---|---|---|---|
| `200` | `accepted` | | 已提交。重送同一批得到同一張收據（`accepted_at` 不變）。 |
| `401` | `rejected` | `client_certificate_required`、`client_certificate_invalid` | 無。請求沒有經過 `gateway`，或轉送的憑證資訊讀不出來。在讀本文之前就拒絕。 |
| `403` | `rejected` | `certificate_unknown`、`certificate_expired`、`certificate_subject_mismatch`、`reporter_not_active`、`not_assigned`、`outside_assignment`、`backfill_expired` | 無。前四項在讀本文之前拒絕；後三項是這批的 `device_id`／`deployment_id` 不在該 Pi 的指派內、有紀錄時間落在指派期間外，或該紀錄所屬的指派已結束超過 `TELEHEALTH_BACKFILL_WINDOW_S`。 |
| `409` | `conflict` | `digest_conflict`：同批次鍵已有不同內容。`record_conflict`：批內某筆紀錄鍵已有不同內容。 | 無；後者整批回滾。 |
| `413` | `rejected` | `payload_too_large`、`too_many_records` | 無 |
| `422` | `rejected` | `invalid_json`、`invalid_encoding`、`unsupported_encoding`、`schema_violation`、`duplicate_record`、`unknown_metric`、`retry_window_expired` | 無 |
| `429`／`503` | `unavailable` | `overloaded`／`database_unavailable` | 無；回應帶 `Retry-After`，Pi 重送同一份位元組。 |

Pi 對 `401`／`403` 與其他 4xx 一樣把批次隔離，不重試（共同契約）。停用的 Pi 在快取期限後的每一批都會被隔離，本文與待傳項目仍留在 Pi 上。憑證本身被 `gateway` 在握手拒絕（沒有憑證、CA 不明、已過期）時，Pi 看到的是連線被關閉，會依一般中斷重試，不隔離。

## 裝置身分

```mermaid
sequenceDiagram
  participant Pi
  participant G as gateway（nginx）
  participant P as provisioning
  participant CA as step-ca
  participant R as 控制庫
  participant I as Ingest
  Pi->>G: 8444 TLS：claim token＋CSR
  G->>P: /v1/provision
  P->>R: 鎖定 claim、檢查
  P->>CA: OTT＋CSR（JWK provisioner）
  CA-->>P: 憑證
  P->>R: claim 作廢、記錄序號、reporter 轉 active（同一交易）
  P-->>Pi: 憑證與簽發鏈
  Pi->>G: 8443 mTLS：批次
  G->>G: 驗證用戶端憑證，覆寫序號與 subject 標頭
  G->>I: 批次＋X-Amzn-Mtls-Clientcert-*
  I->>R: 序號 → reporter、指派（快取 60 秒）
  I-->>Pi: 收據
```

- **私鑰不離開 Pi。** Pi 產生私鑰與 CSR，只送 CSR。憑證的 common name 是操作者登記的 `reporter_id`；CSR 必須已帶這個名字，否則 `422 csr_subject_mismatch`，claim 不作廢。provisioning 把 CSR 交給 step-ca 之後，還要核對簽回來的憑證是同一把公鑰、同一個名字，否則 `502`、不記錄。
- **claim 只能用一次，且只存雜湊。** 兌換時鎖住 claim 那一列，直到「作廢 claim、記錄憑證序號、reporter 轉 `active`」同一個交易提交；CA 失敗時 claim 仍可再用。同時兌換同一個 claim 的 6 個請求，恰好 1 個成功（`test_simultaneous_redemptions_of_one_claim_issue_one_certificate`）。
- **mTLS 在服務前面終止，服務讀標頭。** `gateway` 驗證用戶端憑證是否由專案 CA 簽發且未過期，再以 ALB 同名的 `X-Amzn-Mtls-Clientcert-Serial-Number`、`-Subject` 轉給 Ingest，並**覆寫**用戶端自己送的同名標頭（`test_headers_a_client_sends_are_replaced_by_the_gateway`）。服務另外把重複出現的憑證標頭當成偽造，回 `401 client_certificate_invalid`（`tests/test_identity.py`）：AWS 沒有文件說明 ALB 會怎麼處理用戶端自己送的同名標頭，所以不靠「第一個值」或「最後一個值」判斷。換成 AWS ALB 時只換終端，程式不變。驗證失敗時 `gateway` 直接關閉連線而不回 HTTP 4xx，免得 Pi 因身分問題把整批隔離。
- **授權分兩步。** 讀本文之前：憑證序號必須屬於 `active` 的 reporter、未過期、subject 必須是該 reporter。讀本文之後：批次的裝置與部署必須是該 reporter 的指派，每筆紀錄的時間（沒有 Pi 時鐘的紀錄以現在計）必須落在某個指派期間內。指派結束後，期間內的積壓在 `TELEHEALTH_BACKFILL_WINDOW_S`（預設 8 天）內仍可收，過了就是 `403 backfill_expired`；期間外與別的部署一律 `403`。一台 UNO 在任何時間只屬於一個指派：資料庫以排除約束（`btree_gist`）禁止同一裝置的期間重疊，含已結束的期間，換派要先 `end-assignment`，新的期間從舊的結束時開始。新增指派和停用一樣要等快取到期才生效，之前送到的批次會被 `403` 而被 Pi 隔離，所以先登記指派，再讓 Pi 開始上報。
- **撤銷是停用 reporter。** 結果在每個服務副本快取 `TELEHEALTH_AUTH_CACHE_TTL_S` 秒（預設 60），從讀取開始時起算，不是從控制庫回覆時起算：回覆再慢，在停用提交之前開始讀的答案，也在停用提交後最久 TTL 秒內失效；同一個憑證較早開始、較晚回來的讀取不會蓋掉較新的答案。已經拿到答案、正在處理的那個請求不受影響。stack 測試實測：停用後 60.9 秒首次被拒（快取 60 秒加 2 秒輪詢間隔）。
- **憑證更新。** `POST /v1/certificates/renew`（mTLS，由 provisioning 服務處理，`gateway` 在 8443 轉過去）：以現有憑證送新 CSR，新舊憑證在舊的到期前都有效。step-ca 的 provisioner 預設與上限都是 7 日；Pi 在半衰期更新，過期後只能重新配對。
- **控制庫與遙測庫分開。** 控制庫故障時，快取內的答案到期前照常收件，到期後回 `503`，不放寬權限。控制庫需要 `btree_gist` 擴充：`migrate` 會執行 `CREATE EXTENSION IF NOT EXISTS btree_gist`，官方 `postgres` 映像內建，RDS 由資料庫擁有者建立即可。

## 驗收

M2C（`tests/test_acceptance.py`）以真實的 Ingest 程序與假 Pi 客戶端執行[雲端驗收情境](../../docs/track-a/cloud-design.md#12-驗收情境)中的兩項。服務以 `tests/serve_under_test.py` 啟動，在指定位置 `os._exit`（等同 `kill -9`，不執行任何清理），服務程式碼本身沒有故障開關。程序是直接連線的，所以測試自己帶 `gateway` 會轉送的憑證標頭。

| 情境 | 結果 |
|---|---|
| 提交前中止 | Pi 收不到回應；資料庫沒有收據也沒有任何紀錄；新程序啟動後重送得到 `200`，紀錄恰好一份。 |
| 提交後、回應前中止 | 資料庫已有收據與全部紀錄；重送得到同一個 `accepted_at`，筆數與 `stream_watermark` 不變。 |
| 並行重送同一批（12 條） | 全部 `200`、同一張收據、一份紀錄。 |
| 並行送同一批次鍵的 8 種內容 | 恰好一個 `200`，其餘 `409 digest_conflict`，資料庫內容是勝者的。 |

C4（`tests/test_stack.py`）對真實 step-ca、nginx 與兩個服務執行憑證情境：

| 情境 | 結果 |
|---|---|
| 配對後以 mTLS 上報 | claim 兌換成功，批次入庫；reporter 轉 `active`，記錄憑證序號。 |
| claim 重複使用 | `403 claim_used`。 |
| 沒有憑證、未知 CA（攻擊者自己的 CA 簽出同名憑證） | 連線被關閉，沒有 HTTP 回應，不入庫；真實身分不受影響。 |
| 過期的憑證（專案 CA 自己的中繼憑證簽出、有效期在過去） | 連線被關閉。對照組：同樣方式簽出、期間有效的憑證通過握手，被 Ingest 以 `403 certificate_unknown` 拒絕，所以握手拒絕的原因確實是過期。 |
| 撤銷 | 停用 reporter 後，60.9 秒內開始 `403 reporter_not_active`。 |
| 偽造標頭 | 以攻擊者的憑證、帶受害者的序號與 subject 標頭，仍以攻擊者論：`403 not_assigned`。 |
| 各入口只服務自己的路徑 | 配對入口不轉遙測，裝置入口不收配對；皆 `404`。 |
| 憑證更新 | 新舊憑證都能上報。 |

## 實作上的幾個決定

- **一個批次一個交易，提交後才回應。** 收據、紀錄、`latest_metric`、`stream_watermark`、`batch_payload`、`rule_outbox` 同進同出；提交前後中止 Ingest，Pi 重送都得到同一個結果。
- **批次層冪等用行鎖序列化**，不只靠唯一索引：`batch_receipt` 的唯一索引必須含分區欄 `batch_created_at`，擋不住「同批次鍵、不同 `batch_created_at`」；批次鍵 `(device_id, deployment_id, batch_id)` 的雜湊對應 `batch_lock` 的一列，鎖住後先查收據，並行重送的後到者等先到者提交再讀到它的收據。不用 advisory lock，因為任何角色都能取、唯讀角色也能（見上面的 Grafana 一節）。
- **紀錄層：樣本的指標集合也是身分的一部分。** 同鍵紀錄重送時，值、品質、錯誤碼、時間、`uptime_ms`、版本脈絡與部署都要相同，且指標集合相同（少一個或多一個指標視為不同內容），否則 `409 record_conflict`。伺服器的 `received_at` 與 `batch_id` 不參與比對，所以回補（新批次、原紀錄）正常通過。授權讓一台 UNO 同時只在一個部署內，這條檢查現在只在註冊庫出錯時才會觸發，仍保留。
- **沒有 Pi 時鐘的樣本**（`edge_received_at` 為 `null`）以批次首次接收時間為 `timeline_at`、`time_basis=cloud_received`；它們只受批次層保護，也不更新 `latest_metric`。
- **`409` 與 `422` 不會消耗任何狀態**，連 `batch_receipt` 都不寫；Pi 把它們隔離，不重試。
