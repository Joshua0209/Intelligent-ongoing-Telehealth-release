# 用 Grafana 看遙測

Grafana 是瀏覽器前端，有兩種跑法：本機用 `docker compose up`（見[雲端 README](../README.md) 的「瀏覽器前端與 Query API」，埠 3000 只綁 loopback，這裡不重複），或跑在 AWS 上，任何網路的瀏覽器都能開。AWS 的入口是 CloudFront 的預設網址（`terraform output grafana_url`，形如 `https://dxxxx.cloudfront.net`，有公開憑證，不需要自己的網域）：

```mermaid
flowchart LR
  Browser -->|"HTTPS"| CF["CloudFront"]
  CF -->|"VPC origin"| ALB["內部 ALB（兩個私有子網，無對外路由）"]
  ALB --> G["Grafana（Fargate，一個工作）"]
  G -->|"telehealth_reader，唯讀"| T[("EC2：TimescaleDB 遙測庫")]
  G -->|"telehealth_reader，唯讀"| C[("RDS：控制庫")]
  G -->|"任務角色，唯讀"| CW["CloudWatch 指標與日誌"]
```

Terraform 在 [`deploy/aws/grafana.tf`](../deploy/aws/grafana.tf)。映像是自己建的（[`Dockerfile`](Dockerfile)，Grafana 13.3.2，儀表板與資料來源已烤進去），由 `push-image.sh` 推到 ECR 的 `<name>-grafana`，標籤與雲端映像相同。這個資料夾放：`provisioning/` 與 `dashboards/`（Track A 儀表板，compose 與 AWS 共用）、`provisioning-aws/` 與 `dashboards-aws/`（只在 AWS：CloudWatch 資料來源與三份 AWS 儀表板）。ALB 沒有公開位址，CloudFront 是唯一入口，所以擋在最前面的是 Grafana 的登入。

## 第一次使用

```bash
cd track-a/cloud/deploy/aws
export AWS_PROFILE=telehealth
./push-image.sh                                                   # 雲端與 Grafana 兩個映像，同一個標籤
terraform apply -var image_tag=<標籤> -var-file=local.tfvars      # CloudFront 約要 10 到 15 分鐘
./run-task.sh migrate                                             # 在兩個庫建立或更新 telehealth_reader 的登入

# 登入：帳號 admin，密碼在 Secrets Manager
terraform output grafana_url
aws secretsmanager get-secret-value --region ap-southeast-2 \
  --secret-id "$(terraform output -raw grafana_admin_password_secret)" \
  --query SecretString --output text
```

不需要另外建唯讀角色：`telehealth-cloud migrate` 用 `TELEHEALTH_READER_PASSWORD`（Secrets Manager 的 `<name>/reader-password`，`admin` 任務定義帶著它）在兩個庫設定 `telehealth_reader` 的登入。`migrate` 之前 Grafana 的資料來源會顯示連線失敗，之後不必重啟。

## 儀表板

左上角的 Dashboards 切換，「RHR 預測」是預設首頁（`Dockerfile` 的 `GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH`；網址 `/d/telehealth-insight` 沒變，原本的「每日脈絡」收進這張的「背景」列）。

| 資料夾 | 儀表板 | 資料來源 | 內容 |
|---|---|---|---|
| Track A | Track A 總覽 | PostgreSQL（遙測庫與控制庫） | Pi 在線狀態（含 Pi 時鐘是否同步與配置錯誤）、UNO 掛接、每個 UNO 的最新讀值、最近的回補請求、各 stream 的對帳（Pi 回報的已送達筆數、尚未送達、Pi 時鐘不可信時存下的無時間樣本、不符起始時間）。每 30 秒刷新。 |
| Track A | Track A 裝置時間軸 | PostgreSQL（範圍超過 6 小時改讀 `telemetry_5m`） | 選部署、UNO、時間基準與指標：每個指標一張圖、時間桶樣本數、品質統計、事件與原始樣本。`edge_received` 是 Pi 收件時間，`cloud_received` 是 Pi 時鐘未同步時的雲端收件時間，兩者不混算。每 30 秒刷新。 |
| Track A | Track A 六項指標 | PostgreSQL（`telemetry_point`、`telemetry_5m`、`latest_metric`） | 六個指標的時間序列（依時間範圍自動分桶取平均，範圍超過 6 小時改讀 5 分鐘彙整 `telemetry_5m`，只畫 `quality = 'valid'`，缺值處斷線）。光線、粉塵、一氧化碳（MQ-7）與聲音都是未校正的 ADC 計數，不換算單位，也不是安全讀值。這台 UNO 的裝置事件（開機、USB 掛接與中斷、Pi 時鐘同步與否）標在圖上。每 30 秒刷新。 |
| Track A | Track A 艦隊與可靠度 | PostgreSQL（`telemetry_point`、`telemetry_5m`、`device_event`） | 選部署與時間基準（範圍超過 6 小時改讀 5 分鐘彙整 `telemetry_5m`），同一部署的所有 UNO 並排：同一指標的比較、無效與缺測比例的趨勢（只畫出現過非有效讀值的 UNO 與指標）與品質統計、UNO 開機後經過的時間（掉回接近 0 是重啟）、重啟與 USB 中斷次數、各事件的次數、Pi 時鐘不可信（`cloud_received`）的樣本比例。每 30 秒刷新。 |
| Track A | Track A 資料庫與收件 | PostgreSQL（`ingest_batch`、`latest_metric`、`stream_watermark`） | 收件量與延遲、各 UNO 收件狀況、無效與缺測比例（UNO 可多選，圖依 UNO 分色；讀 `ingest_batch`，每個收下的批次一列，不掃 `telemetry_point`）；遙測庫與控制庫的大小、連線數、快取命中率、Hypertable 與背景工作。每 30 秒刷新。 |
| Track A | Garmin 穿戴 | PostgreSQL（三個歸屬視圖：`wearable_sample_attributed`、`wearable_sleep_effective`、`wearable_summary_attributed`；三個狀態視圖：`wearable_summary_status`、`wearable_loader_status`、`wearable_conflict_review`） | 心率、呼吸、壓力、Body Battery、步數的時間序列（只畫 `quality = 'valid'`）；壓力讀值的有效比例與無法量測的原因（沒戴、動作太大等）；每日靜息心率與步數；每晚睡眠、睡眠階段時間軸、睡眠中呼吸與評分細項；每日摘要（熱量、距離、心率與壓力的最低平均最高、壓力時數、Body Battery 充放電、強度分鐘、體適能年齡）；Move IQ 自動偵測的活動；每位參與者每種指標最新到哪（看同步是否落後）；資料庫實際收過哪些 summary 類型；loader 狀態與待檢查的版本衝突。時間是手錶量測時間。每 5 分鐘刷新。 |
| Track A | RHR 預測（預設首頁） | PostgreSQL（`risk_distribution_attributed`、`wearable_summary_attributed`；「背景」列另讀 `insight_day`、`insight_series`、`insight_metric`、`insight_sleep`） | 隔天 RHR 的分布預測（模型是 Track B Wave 12 的 D1，細節見[設計](../../../docs/track-a/risk-distribution.md)）。選參與者與對照分布（我自己最近的分佈（最多 28 天），或全體平均分佈；沒有個人分布的那天自動改用後者，卡片上會註明），時間選擇器決定看最近幾天（預設 14 天）。兩張卡：平常 RHR（對照分布的期望值）與預測日的 RHR 期望值（比平常高低多少、P10–P90，副標題寫著被預測的日期）；左圖是預測日的分布（預測 vs 平常，橫軸是絕對 bpm，兩端是 `≤` 與 `≥` 的截尾），把游標移到一格上看預測、平常、差與各因子貢獻（單位一律 `%`）；右圖是各因子把 RHR 期望值推了多少 bpm；下圖是最近每天預測的熱圖（縱軸是絕對 RHR），疊上 RHR 期望值、P10／P90 與實際 RHR（取被預測那天的 `dailies`：RHR 在 20 到 200 bpm 之間且當天步數大於 0 才算，其餘當作沒有；還沒到的日子沒有），游標移到一格看那天那格的因子貢獻。收合的兩列：「預測紀錄」（每天的 RHR 期望值、P10／P90、依據天數、產生時間，不顯示模型版本）與「背景」（原本的每日脈絡，查詢與連結沒改：每位參與者與每台 UNO「今天 vs 平常」的表——平常是前 14 個日曆日的中位數，至少 7 天有值——、最近 14 天的每日矩陣、睡眠期間與白天（08:00 到 20:00）的環境；UNO 與參與者各自選，系統不把人和 Pi 配對）。圖用 Business Charts 外掛畫（見下面「範圍與限制」）。上方兩張卡、分布圖和因子推力顯示「預測日」選單選的那一天（預設最新；選項直接寫被預測的日期；在熱圖上點一天也會選它），時間範圍只決定熱圖畫幾天。每 5 分鐘刷新。 |
| Track A | 自由比較 | PostgreSQL（`insight_series`、`insight_metric`、`insight_sleep`；標註另讀 `wearable_summary_attributed`、`device_event`） | 選 UNO（多選）、參與者（多選）與指標（多選，Pi、手錶與每日值混在一起選），尺度（原始值、標準化 z、相對自己的中位數），週期（例如 `1 day`、`12 hours`）與往前幾期。疊圖：第一個指標左軸、其餘右軸，虛線是前期平移到同一條時間軸；並排：每個指標一張圖，同一指標的所有對象畫在一起，十字線共用；摘要表：本期與前期的值、差、樣本數與覆蓋率；標註可開關：睡眠區間、Move IQ 活動、Pi 事件。頁首的按鈕是預設（只換指標、尺度、週期與時間，沿用目前選的 UNO 與參與者）。這張儀表板不可編輯，自由設定只存在網址裡，要分享就存網址。 |
| AWS | AWS 服務與日誌 | CloudWatch | 各 API 健康與不健康的 target 數、請求數、4xx、5xx、p99 回應時間、ALB 層的錯誤與 4xx、連線數、處理流量、日誌事件數與位元組、拒收原因摘要（Logs Insights）；Grafana 自己入口的 CloudFront（us-east-1）請求數、錯誤率與流量。 |
| AWS | AWS 基礎設施 | CloudWatch | ECS 各服務 CPU、記憶體與執行中任務數、控制庫 RDS 的 CPU、連線數、剩餘儲存、可用記憶體、IOPS、讀寫延遲與磁碟佇列、遙測主機 EC2 的 CPU、CPU 額度、狀態檢查、網路、EBS 吞吐量、讀寫次數與佇列長度。 |
| AWS | AWS Garmin 穿戴管線 | CloudWatch | 兩個 Garmin Lambda 的呼叫、錯誤、執行時間、節流與並行數；Garmin API Gateway 的請求、4xx、5xx 與延遲；綁定表 DynamoDB 的讀寫量與延遲；原始資料桶的大小與物件數（每天一筆）；loader 的排程觸發；`Telehealth/Garmin` 的警報指標與三個警報的狀態變化（標在圖上）；近期錯誤日誌。 |

AWS 資料夾的儀表板不自動刷新（最短 5 分鐘），要看最新就按刷新鈕：每次刷新都會呼叫計費的 CloudWatch API。

**用合成資料看這兩張儀表板。** 起一個空的本機資料庫（`migrate` 之後，不要用真正的資料庫），在 `track-a/cloud` 跑 `python -m tests.insight_demo postgresql://…@localhost:<埠>/<資料庫> --days 14`：寫入兩台 UNO（`demo-uno-1`、`demo-uno-2`）與兩位參與者（`demo-a`、`demo-b`）的假資料，每晚 03:10 有一次聲音與呼吸的突增。它拒絕不是本機的主機（含連線字串的 `?host=` 與環境的 `PGHOSTADDR`），也拒絕任何已經有遙測或穿戴資料的資料庫；`deploy/aws/tunnel.sh` 也聽在 localhost，不要把它指向那個連接埠。測試用同一份資料（`tests/test_insight_dashboards.py`）。

**自由比較與「RHR 預測」的「背景」列（原本的每日脈絡）讀的是同一組視圖，定義只寫一次**（`012_insight_views.sql`）。`insight_series` 把 Pi 樣本（只取 Pi 時鐘 `edge_received` 的有效樣本，`cloud_received` 不是量測當時的時間，不進來）、歸屬後的手錶讀值、睡眠時數與評分、靜息心率相對平常，合成一張 `(時間, 來源, 對象, 指標, 值)` 的表；`insight_metric` 是指標目錄（名稱、單位、加總方式、能不能跨裝置比：Pi 的 ADC 計數只能看相對自己的變化）；`insight_day` 是函式，回傳每個對象每個台北日曆日的值、平常與差。平常的定義各只寫一處：前幾天是 `insight_usual_days()`（14 個日曆日），規則是 `insight_baseline`（至少 7 天有值，取中位數）。時間比較（今天 vs 昨天）是自己用 SQL 平移，沒有用 Grafana 13.3.2 的原生「Time settings」比較：原生功能 Viewer 在不可編輯的儀表板上也能用，但只有「前一天、前一週、前一個月」三個固定選項、一次只比一期，設定不會寫進網址、不能用變數或按鈕控制，也沒有摘要表。 **Pi 的每日值不在查詢時彙總。** UNO 每天寫入約兩百萬列，一天加上 14 天的平常遠超過唯讀角色的 15 秒逾時（正式環境上 `insight_day` 對 Pi 任何窗口都逾時），所以 `013_insight_pi_day.sql` 的資料表 `insight_pi_day`（每台裝置、指標、台北日一列）由資料庫內的排程工作維護：今天與昨天每 10 分鐘重算，最近 9 天每天重算（Pi 補傳最多晚 8 天）。Pi 的「今天」因此最多落後 10 分鐘；`insight_series`（自由比較的疊圖與覆蓋率）仍讀原始樣本。`014_insight_pi_5m.sql` 再加一張 `insight_pi_5m`（五分鐘一格，同一個工作維護，每日表由它加總），「睡眠期間與白天的環境」讀它，窗口邊界只準到五分鐘。`015_insight_series_5m.sql` 的視圖 `insight_series_5m`（Pi 用五分鐘桶，手錶照舊）給自由比較的疊圖、摘要、並排讀：任何範圍都在逾時內，疊圖的解析度是五分鐘，平均依每格的樣本數加權，「樣本數」仍是樣本。`insight_series` 保留原始樣本，不再有儀表板讀它。手動重算：`CALL insight_refresh_pi_day(0, '{"days": N}')`，N 不可超過最舊樣本，因為它會取代那 N 天。

**Pi 原始樣本只在 6 小時以內直接讀。** UNO 一天寫入約兩百萬列（六個指標），每個指標的圖都要讀完那台 UNO 所有指標的列，所以耗時跟著那台 UNO 的資料量走：運轉很久的 UNO 拉到 7 天會很慢，剛加入的 UNO 還是快的。`telemetry_5m`（`016_ingest_batch_telemetry_5m.sql`）把每個點依 UNO、部署、時間基準、指標、品質分成 5 分鐘一列（筆數、值的和與筆數、最小、最大、`uptime_ms` 最大值），和 `insight_pi_5m`、`insight_pi_day` 由同一個背景工作 `insight_refresh_pi_day` 重算（原始樣本只讀一次）：「六項指標」「裝置時間軸」「艦隊與可靠度」在範圍超過 6 小時時讀它，6 小時以內仍讀原始樣本，兩邊用同一個條件互斥（沒被選中的那一半不會執行）。代價：最新約 10 分鐘還沒計入，一個點是 5 分鐘的平均，「裝置時間軸」的時間桶樣本數取各指標列數的最大值，不是不重複的 (stream, seq)。`ingest_batch` 是收件那一側：每個收下的批次一列（點數、非有效點數、送達延遲的和、筆數與最大值），與點在同一筆交易寫入，「資料庫與收件」依 `received_at` 的面板讀它；`telemetry_point` 沒有任何索引或 chunk 邊界跟著 `received_at`，直接篩選它每次都讀完整個保留期限。

**時間桶不能比資料的間隔細。** 缺測處斷線靠的是 `$__timeGroupAlias(…, NULL)`：Grafana 在每個空的時間桶補一個空值，折線就斷在那裡。資料比桶稀（5 分鐘一列的彙整配 5 秒的桶、每分鐘一批的 `ingest_batch` 配 5 秒的桶）時，每兩點之間都是空桶，折線變成沒連起來的散點。所以讀彙整的圖（六項指標、裝置時間軸、艦隊與可靠度）的最小間隔用隱藏變數 `min_interval`：範圍超過 6 小時是 `5m`，否則 `5s`，隨時間範圍重算，與「超過 6 小時讀彙整」同一個門檻；讀 `ingest_batch` 的兩張圖（收件點數、送達延遲）固定 `5m`。「自由比較」的疊圖與並排也固定 `5m`，原因稍有不同：它的 SQL 不補空值，但 Grafana 把同一張圖的所有序列併到同一組時間上，手錶心率一分鐘一點、Pi 五分鐘一點時，Pi 在中間四分鐘都是空值，一樣畫成散點；代價是手錶讀值也以 5 分鐘平均。新增讀彙整或 `ingest_batch` 的時間序列面板，也要設這個最小間隔。

Garmin 資料是歸屬後的：每筆值屬於量測當時有效授權期間的參與者，期間之外的值不在視圖裡，與[設計](../../../docs/track-a/garmin-design.md)「分析只讀歸屬視圖」一致。`wearable_summary_attributed` 只開放有資料而且儀表板會畫的 summary 類型（`dailies`、`moveIQActivities`、`userMetrics`）：`activities` 與 `activityDetails` 帶 GPS，`epochs` 要先做 `epoch_steps` 的對帳才能加總，新類型有面板要畫時才加進視圖。

**只畫確實收到資料的東西。** 加面板之前先查過實際資料庫（2026-12-14，AWS 上的遙測庫、控制庫與 CloudWatch）：Garmin 的血氧（`spo2_pct`、`spo2_spot_pct`）、HRV（`hrv_rmssd_ms`）、睡眠中血氧（`timeOffsetSleepSpo2` 全空）、午睡（`totalNapDurationInSeconds` 全為 0），以及 `bodyComps`、`healthSnapshot`、`bloodPressures`、`skinTemp`、`nutrition`、`hydration`、`breathingVariations`、`activities`、`activityDetails`、`manuallyUpdatedActivities` 都沒有收過任何一筆，所以沒有面板；回補請求目前是零筆，所以「回補請求」表是空的。「Garmin 收件類型」面板即時列出實際收過哪些類型，哪天有新類型出現，那裡會先看到，再決定要不要加面板。`device_presence.config_error` 目前全是空的（沒有 Pi 拒絕過配置），它的欄位與告警是故障訊號，不是資料。

## 告警

[`provisioning/alerting/telehealth.yaml`](provisioning/alerting/telehealth.yaml) 供應八條規則，每條一個 SQL 查詢加一個門檻，依 Pi、UNO 或參與者各自發出一個警報：

| 規則 | 條件 | 持續 |
|---|---|---|
| Pi 失聯 | 距離最後一次 heartbeat 超過 3 個 heartbeat 週期（從沒回報過的啟用中 Pi 也算） | 2 分鐘 |
| Pi 待傳批次堆積 | `pending_batches` 超過 10 | 5 分鐘 |
| Pi 憑證 24 小時內到期 | Pi 在憑證有效期一半時自己換證，剩不到 24 小時還沒換表示換證失敗或 Pi 離線太久 | 5 分鐘 |
| Pi 拒絕套用期望配置 | heartbeat 帶回的 `config_error` 不是空的 | 2 分鐘 |
| 回補後仍對不上 | 過去 24 小時內有回補請求以 `unmatched` 結案（資料無法再從 Pi 復原） | 立即 |
| UNO 超過 5 分鐘沒有新樣本 | `latest_metric` 最新樣本距今超過 300 秒 | 5 分鐘 |
| UNO 讀值一小時內超過兩成非有效 | 過去一小時某個 UNO 某個指標的 invalid 加 missing 超過 20% | 10 分鐘 |
| Garmin 資料超過 24 小時沒有更新 | 某位參與者最新的有效讀值距今超過 24 小時 | 1 小時 |

查詢沒有回傳資料列時規則是 Normal（`noDataState: OK`）：沒有可比較的東西不是事故，儀表板會顯示那種情況。**目前沒有設定 contact point**，Grafana 預設的 email 接收端沒有 SMTP，所以規則觸發只會出現在 Alerting 的規則列表，不會通知任何人；接收端與通知政策含收件地址或 webhook，不放在這個公開儲存庫，要通知就在介面或另一份只放在部署環境的供應檔加上。規則查詢與儀表板一樣用唯讀角色，`tests/test_dashboards.py` 以這個角色執行每一條規則的 SQL。

## 範圍與限制

- **登入只有一道。** Grafana 內建帳密：關閉註冊與匿名存取，cookie 只走 HTTPS，登入失敗過多會被 Grafana 暫時鎖定。沒有 MFA、WAF 與來源 IP 限制；靠夠長的隨機密碼擋暴力破解。密碼外洩就等於這份資料外洩，不要貼在聊天或程式碼裡。要限制時，下一步是 CloudFront 前加 WAF，或改用 Cognito／OIDC 登入（都還沒做）。
- **Grafana 使用者是跨租戶的維運者。** Grafana 只有一個組織，任何 Viewer 都能對 `telehealth_reader` 可讀的表與視圖下任意 `SELECT`，看得到所有部署與租戶。要依租戶限制存取請用 Query API（見[雲端 README](../README.md)），不要發 Grafana 帳號。
- **唯讀角色。** `telehealth_reader`（遙測庫 migration `006_reader_role.sql`、控制庫 `005_query_access.sql`）只能 `SELECT`：遙測庫的 `metric_catalog`、`sample_context`、`telemetry_point`、`device_event`、`latest_metric`、`stream_watermark`、`ingest_batch`、`telemetry_5m`（`016_ingest_batch_telemetry_5m.sql`），以及七個 wearable 相關視圖：歸屬視圖 `wearable_sample_attributed`、`wearable_sleep_effective`、`wearable_summary_attributed`（`010_wearable_review_views.sql`）與 `risk_distribution_attributed`（`017_risk_distribution.sql`，隔天 RHR 的分布，依預測所據那一天的區間歸屬，不含 Garmin 使用者識別與模型輸入 `features`），與不含使用者識別的狀態視圖 `wearable_summary_status`、`wearable_loader_status`（只有筆數與時間，沒有 S3 物件鍵）、`wearable_conflict_review`（沒有使用者與 digest），再加 `012_insight_views.sql` 的視圖 `insight_metric`、`insight_sleep`、`insight_series` 與函式 `insight_day`（它們只讀上面的歸屬視圖與 `telemetry_point`，不自己做歸屬，所以不是 security barrier：barrier 只讓 leakproof 的條件進得了掃描，對欄位做時間桶或區間運算的條件會變成讀完所有 chunk 之後才套用；它們靠下層的歸屬視圖是 barrier，`tests/test_insight_views.py` 檢查這一點）；不能讀 `wearable_*` 基底表、`batch_payload`、`batch_receipt`、`rule_outbox`。設定有上限（連線數、`statement_timeout` 等，見 migration）。查詢上限與其餘限制見[雲端 README](../README.md) 的已知限制。
- **CloudWatch 權限。** 任務角色 `<name>-grafana-task` 只能讀指標；Logs Insights 只有 `StartQuery`、`GetQueryResults`、`GetLogEvents`、`GetLogGroupFields`，且只對日誌群組 `/<name>` 與 `/aws/lambda/<name>-garmin-*`；沒有 `StopQuery`；`DescribeLogGroups` 對 `*`。一次性 `admin` 任務的日誌群組 `/<name>-admin` 讀不到。token 不進 CloudWatch（見 [`deploy/aws/README.md`](../deploy/aws/README.md#發出的-token)）。
- **密碼與輪換。** 唯讀角色密碼是 Terraform 產生的 `<name>/reader-password`，admin 密碼是 `<name>/grafana-admin-password`，也在 Terraform state 內（state 加密、放 S3）。輪換唯讀密碼：`terraform apply -replace=random_password.reader_db`，再 `./run-task.sh migrate`（把新密碼設到兩個庫），再強制 Grafana 重新部署（`aws ecs update-service --force-new-deployment`）。
- **狀態不持久，只有一個工作。** Grafana 的內建資料庫（SQLite）在工作的磁碟上，重啟後介面做的修改與登入階段會消失；儀表板與資料來源由映像重建，要改儀表板就改 `dashboards*/*.json`、重新 `push-image.sh` 並 `terraform apply`；新的 Garmin 面板讀 `010` 建立的視圖、「背景」列與「自由比較」讀 `012` 建立的視圖、「RHR 預測」讀 `010` 與 `017` 建立的視圖，所以這次更新要先 `./run-task.sh migrate` 再換 Grafana 映像，順序反了時那幾個面板會顯示「relation does not exist」，migrate 之後不必重啟。因為狀態在單一磁碟上，部署時先停舊工作再起新的，更新期間 Grafana 短暫不可用。
- **遙測庫連線沒有 TLS。** 遙測庫的 PostgreSQL 在 VPC 內用 `sslmode=disable`（與 Ingest 相同）；控制庫 RDS 用 `sslmode=require`。
- **Business Charts 外掛。** 「RHR 預測」的五張圖是 `volkovlabs-echarts-panel`（Business Charts，Apache ECharts），因為原生面板的提示框畫不了長條，熱圖也不能疊線與點。映像在建置時用 `grafana cli plugins install volkovlabs-echarts-panel 7.3.0` 裝上，版本固定，升版是一次要檢查畫面的變更；外掛放在 `/usr/share/grafana-plugins`（`GF_PATHS_PLUGINS`），不在 compose 掛載資料卷的 `/var/lib/grafana` 底下，否則舊的資料卷會把它蓋掉。外掛由 Grafana 簽署，所以沒有開 `GF_PLUGINS_ALLOW_LOADING_UNSIGNED_PLUGINS`，匿名存取與註冊也都維持關閉；執行時不連網安裝（沒有 `GF_INSTALL_PLUGINS`）。圖的 JavaScript 寫在儀表板 JSON 的 `options.getOption` 裡，由映像帶進來、儀表板不可編輯，不從資料庫或使用者輸入來；它只用資料框的欄位名稱取值，不看位置，欄位與型別由 `tests/test_dashboards.py` 對照 SQL 的實際輸出檢查。
- **版本。** 映像在 Dockerfile 固定為 Grafana 13.3.2、Business Charts 7.3.0。這個服務直接面向網際網路，要定期查 Grafana 的安全公告，升版時改 Dockerfile、重新推映像並檢查儀表板。
- **費用。** 內部 ALB 約 US$0.025／小時，加上 Grafana 工作（`grafana_cpu` 512、`grafana_memory` 1024，即 0.5 vCPU、1 GB）與它的公網位址，合計約 US$0.06／小時（約 US$1.4／日）；CloudFront 在這個流量下可忽略。CloudWatch 的 `GetMetricData` 每千個指標 US$0.01、Logs Insights 每 GB 掃描 US$0.005：AWS 儀表板因此不自動刷新，正常使用每日不到幾美分。`service_desired_count = 0` 只停 Fargate，ALB 照計。
- **停止或移除。** `terraform destroy -target=aws_cloudfront_distribution.grafana` 先拆入口，或整個 `terraform destroy`。
