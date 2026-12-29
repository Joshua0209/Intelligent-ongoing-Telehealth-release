# Track A System Design：Cloud

[端到端架構圖](system-design.md#端到端架構) · [Endpoint／Edge Device](edge-design.md) · [雲端供應商選擇](cloud-selection.md) · [Track A 規格](spec.md)

本文件是雲端的正式設計，已以 C1–C5 切片交付（見 [Roadmap](roadmap.md#雲端交付與-pi-端平行)），不列入 UNO＋Pi 本機 PoC（M2）驗收。Pi 把已保存的 USB serial 紀錄以 HTTPS 上報；欄位、確認語意與在線狀態以[共同契約](system-design.md#邊緣與雲端的共同契約)為準。本期以 AWS 託管服務為主，每個元件另列開源備案，供日後遷至 Kubernetes 時參考。

**設計前提：Pi 已有持久待傳佇列，重試窗口 7 日。** 邊緣就是緩衝層，雲端不再另設一層；過載時以 `429`／`503` 把壓力推回邊緣。雲端的責任集中在裝置身分、正確入庫、查詢，以及管理現場裝置。

## 1. 架構總覽

```mermaid
flowchart LR
  Pi["Pi gateway"] -->|"mTLS：遙測批次"| Ingest["Ingest API × N"]
  Pi -->|"mTLS：heartbeat、憑證更新"| Device["Device API × N"]
  Pi -->|"TLS＋claim token：首次配對"| Prov["Provisioning API"]
  Ingest -->|"單一交易"| TS[("遙測庫：PostgreSQL＋TimescaleDB")]
  Ingest -.->|"授權快取"| Ctrl[("控制庫：PostgreSQL")]
  Device <-->|"在線快照、期望配置、回補請求"| Ctrl
  Prov --> CA["專案 CA"]
  Prov --> Ctrl
  Browser["使用者瀏覽器"] --> Grafana["Grafana 前端（CloudFront＋內部 ALB）"]
  Grafana -->|"唯讀角色：時間序列"| TS
  Grafana -->|"唯讀角色：裝置狀態"| Ctrl
  Client["程式化用戶端"] -->|"bearer token"| QueryAPI["Query API（8445）"]
  QueryAPI -->|"唯讀，限租戶"| TS
  QueryAPI -->|"唯讀，限租戶"| Ctrl
  TS -->|"批次本文"| Archiver["歸檔工作"] --> Obj[("物件儲存")]
  TS -->|"通知 outbox"| Rules["規則評估、過時掃描、回補比對"]
  Ctrl <--> Rules
  Rules --> Notify["通知發送"]
```

- **資料面與控制面分庫。** 遙測庫承擔大量寫入與歷史查詢；控制庫保存註冊、授權、在線狀態、期望配置與通知狀態。遙測寫入塞滿時，heartbeat、撤銷與配置下發仍可運作；控制庫故障時，收件只在授權快取期限內繼續。
- **裝置服務是無狀態副本。** Ingest、Device、Provisioning 是同一套 FastAPI 程式的不同程序池，各有連線池、併發上限與擴縮規則，不使用 sticky session。
- **裝置與使用者入口分開。** `device.<domain>` 是 mTLS 入口，依路徑把遙測與 heartbeat 分到不同服務與目標群組；`provision.<domain>` 只做首次配對，不要求用戶端憑證。Grafana 經 CloudFront 與內部 ALB 提供，不經裝置入口；`app.<domain>` 憑證只用於裝置 ALB 的 8445 Query API 監聽。

## 2. 元件對照

下表是設計時的方案。實際部署較精簡：遙測庫是 EC2 上自管的 TimescaleDB，裝置 CA 是 step-ca，控制庫是單可用區的 RDS；連線池、批次歸檔、通知、指標服務與遙測收集器沒有做，維運儀表板併在同一個 Grafana。差異與理由見 [AWS 部署](../../track-a/cloud/deploy/aws/README.md#與本機-compose-的對應)。

| 元件 | AWS（本期） | 開源／Kubernetes 備案 |
|---|---|---|
| 容器執行 | ECS on Fargate | Kubernetes Deployment；定時工作用 CronJob |
| 裝置入口與 mTLS | Application Load Balancer 的 mTLS verify 模式＋trust store，可附 CRL；憑證資訊以 `X-Amzn-Mtls-Clientcert-*` 標頭轉給服務 | Envoy Gateway（Gateway API）驗證用戶端憑證，以 `x-forwarded-client-cert` 標頭轉給服務 |
| 裝置 CA | AWS Private CA；模式與費用取捨見[供應商選擇](cloud-selection.md#aws-上仍須決定的服務) | step-ca 或 HashiCorp Vault PKI |
| 控制庫 | Amazon RDS for PostgreSQL，Multi-AZ | CloudNativePG 叢集 |
| 遙測庫 | Tiger Cloud（AWS 區域）＋HA replica | CloudNativePG 搭配 TimescaleDB 映像；自管前確認 Timescale License 條款 |
| 連線池 | Tiger Cloud 內建 pgBouncer；控制庫用 RDS Proxy | PgBouncer（CloudNativePG Pooler） |
| 原始批次歸檔 | Amazon S3，以生命週期規則轉冷儲存 | S3 相容物件儲存（Ceph RGW、SeaweedFS 等） |
| 有保留期的 log（升級路徑） | Kinesis Data Streams＋Amazon Data Firehose 寫 S3 | Apache Kafka（Strimzi operator）＋Kafka Connect S3 sink |
| 背景工作 | ECS 常駐服務；定時工作用 EventBridge Scheduler | Deployment、CronJob |
| 通知發送 | Amazon SES（email）、Amazon SNS（簡訊、行動推播） | SMTP 中繼、webhook，行動推播接各平台服務 |
| 指標 | Amazon Managed Service for Prometheus | Prometheus（kube-prometheus-stack） |
| 日誌 | CloudWatch Logs | Grafana Loki，chunks 放物件儲存 |
| 使用者前端（已部署到雪梨） | 自建映像的 Grafana（Fargate，CloudFront 加內部 ALB），以唯讀角色查兩個庫 | 自管 Grafana |
| 維運儀表板與告警（規劃） | Amazon Managed Grafana | Grafana、Alertmanager |
| 遙測收集器 | AWS Distro for OpenTelemetry Collector | OpenTelemetry Collector |
| 秘密 | AWS Secrets Manager | External Secrets Operator＋Vault |
| 基礎設施 | Terraform | Terraform＋Helm 或 Kustomize |

應用程式只依賴 PostgreSQL 協定、S3 API、OTLP 與 HTTP 標頭。換成右欄時改部署設定與憑證標頭的解析，不改資料模型與裝置契約。AWS IoT Core 不在本期資料路徑上，理由見[供應商選擇](cloud-selection.md#iot-平台評估)。

## 3. 裝置身分與註冊

控制庫的註冊模型：

| 表 | 內容 |
|---|---|
| `tenant`、`deployment` | 租戶與部署（一次安裝情境）。查詢授權以部署為單位。 |
| `reporter` | 一台 Pi：狀態（`pending`、`active`、`disabled`）、有效憑證的序號與到期時間、群組標籤（分批推配置用）。 |
| `device` | 一台 UNO 的配對身分，不是 USB 埠。 |
| `assignment` | `(reporter_id, device_id, deployment_id, valid_from, valid_to)`。換派是結束舊列、新增新列，不改舊列的部署。同一裝置的期間不重疊，由資料庫的排除約束保證。 |
| `claim` | 一次性配對碼：只存雜湊、綁定預先建立的 reporter、短效（測試預設 24 小時）、用過即失效。 |

```mermaid
sequenceDiagram
  participant Op as 管理者
  participant Pi
  participant Prov as Provisioning API
  participant CA as 專案 CA
  participant Reg as 控制庫
  Op->>Reg: 建立 reporter 與 claim
  Op->>Pi: 輸入 claim token
  Pi->>Pi: 產生私鑰與 CSR
  Pi->>Prov: claim token＋CSR（TLS，無用戶端憑證）
  Prov->>Reg: 驗證並作廢 claim
  Prov->>CA: 簽發憑證，subject 帶 reporter_id
  Prov->>Reg: 記錄憑證序號與到期時間，reporter 轉為 active
  Prov-->>Pi: 憑證鏈
```

- **更新。** 憑證剩一半有效期時，Pi 以現有憑證經 mTLS 呼叫 `POST /v1/certificates/renew` 送新 CSR；新舊憑證在重疊期間都有效。heartbeat 回報到期時間，維運指標統計即將到期的數量。
- **撤銷。** 主要靠註冊狀態：Ingest 與 Device 服務以憑證序號查 reporter 狀態，結果快取 60 秒，停用後在快取期限內拒收。CA 能產生 CRL 時再掛到 trust store 作第二層；短效憑證模式沒有 CRL，靠到期限縮風險。
- **授權。** 每批的 `device_id`、`deployment_id` 必須是該 reporter 的指派，紀錄時間也要落在指派期間內；指派結束後，重試窗口內的積壓仍可收，雲端的期限比 Pi 的 7 天重試窗口多一天，超過即拒收。授權結果帶 TTL 快取在服務內，期限從讀取開始時起算；控制庫故障時沿用未過期的快取，過期即回 `503`，不放寬權限。
- **私鑰保護。** Pi 4 沒有安全晶片；私鑰檔只給上報程序的帳號讀取。若要防範 SD 卡被複製，另評估外接安全元件，不在本期範圍。

## 4. 遙測收件

### 本期：同步寫入

1. **入口檢查。** 負載平衡器完成 mTLS，服務讀取憑證序號並查授權快取。限制單批筆數、壓縮與解壓後大小、每台與每租戶速率，以及每個副本的同時處理數；超額回 `429`，下游不可用回 `503`，都帶 `Retry-After`。
2. **驗證與指紋。** 解壓、驗證 schema、計算 `batch_digest`，檢查重試窗口與部署授權。不通過就回拒收原因，不寫入任何紀錄；拒收原因記入維運日誌。
3. **合併提交。** 每個副本把 20 至 50 ms 內通過驗證的批次併成一個交易，每批一個 savepoint，一批衝突只回滾該批。交易內容：
   - `batch_receipt`：以批次鍵插入。已有同鍵時比對 digest，相同就回原收據並略過其餘步驟，不同就回 `409 digest_conflict`。同一批次被並行重送時，唯一索引讓後到者等先到者提交，再回同一張收據。
   - `telemetry_point`、`device_event`：以 `ON CONFLICT DO NOTHING` 插入。被略過的紀錄再與既有內容比對：相同視為已存（回補時的正常情況）；不同就回滾該批並回 `409 record_conflict`。
   - `latest_metric`、`stream_watermark`、`rule_outbox`、`batch_payload`：見[資料模型](#5-資料模型)。
4. **提交後才回應。** 交易提交後回 `200 accepted`。提交後、回應前中斷時，Pi 逾時重送，取得同一張收據。

**為什麼不放佇列。** 擋在資料庫前的元件不會提高資料庫的持續寫入量；它能換到的是吸收突發、合併寫入、多個消費者與重播。突發已由 Pi 待傳佇列吸收，合併寫入由第 3 步在程序內完成，目前也只有一個消費者。少一個有狀態叢集，也就沒有「已排隊、未入庫」的中間狀態與收據輪詢。

### 升級路徑：有保留期的 log

任一條件經實測成立，才把確認點從資料庫移到 log：

| 觸發條件 | 說明 |
|---|---|
| 合併提交後，遙測庫的提交、WAL 或 I/O 仍長時間飽和 | loader 可用更大的 `COPY` 批次寫入。若資料庫本身已到上限，改走下方「資料庫到上限」。 |
| 需要第二個獨立消費者 | 例如分析、模型特徵或外部匯出，各自按自己的進度讀同一份資料。 |
| 收件延遲主要由資料庫提交決定，且超出目標 | 確認點前移後，收件延遲與資料庫解耦。 |
| 需要短時間內重播原始流量，歸檔已不敷使用 | 例如要從任意位置快速重建投影。 |

```mermaid
flowchart LR
  Pi["Pi 待傳佇列"] --> Ingest["Ingest"]
  Ingest -->|"1. 收據：pending，衝突回 409"| PG[("遙測庫")]
  Ingest -->|"2. 寫入 log，多副本確認"| Log["Kinesis／Kafka（partition key = device_id）"]
  Ingest -->|"3. 收據改 accepted，回 200"| PG
  Log --> Loader["Loader：批次 COPY，依紀錄鍵冪等"] --> PG
  Log --> Sink["Firehose／Kafka Connect"] --> Obj[("物件儲存")]
  Log -.-> Other["其他消費者"]
```

- **確認點前移，Pi 契約不變。** 收據先寫 `pending`，log 確認後改 `accepted` 再回應。重送遇到 `pending` 時再寫一次 log；loader 冪等，重複寫入無害。
- **資料庫成為投影。** loader 依分區讀取數千筆，以 `COPY` 寫入暫存表，再依紀錄鍵冪等合併進 hypertable，可安全重播。
- **歸檔改由 log 寫出。** Firehose 或 Kafka Connect 從同一條 log 寫物件儲存，取代第 7 節的歸檔工作與 `batch_payload`。
- **新增的監控與保留責任。** 「接收到可查」的延遲以最舊未處理紀錄的年齡衡量（Kinesis 為 `GetRecords.IteratorAgeMilliseconds`）。log 保留期必須長於「發現資料庫問題並完成重播」所需的時間。
- **不選 quorum queue、SQS 或 Redis。** 前兩者在消費確認後就刪除訊息，Redis 不提供需要的持久性；三者都無法作為確認點，只能退回「已排隊」與「已入庫」兩段確認。

**資料庫到上限。** 前面放什麼元件都不會提高持續寫入量。依序評估加大主庫、調整 columnstore 與保留期、按 `device_id` 分片（同裝置的紀錄、收據與水位在同一分片），最後才考慮換成欄式儲存。

## 5. 資料模型

遙測庫的表：

| 表 | 形狀與鍵 |
|---|---|
| `telemetry_point` | Hypertable，按 `timeline_at` 每日一個 chunk。每筆樣本的每個指標一列：`tenant_id`、`device_id`、`deployment_id`、`time_basis`、`timeline_at`、`stream_id`、`seq`、`metric_id`、`value`、`quality`、`error_code`、`edge_received_at`、`received_at`、`uptime_ms`、`context_id`、`batch_id`。唯一索引 `(device_id, stream_id, seq, metric_id, timeline_at)`；查詢索引 `(device_id, deployment_id, time_basis, timeline_at DESC, stream_id DESC, seq DESC)`。全部指標讀取失敗的樣本仍要寫入，各指標品質為 `missing`。 |
| `metric_catalog` | `metric_id`、名稱、單位、合法範圍、可用的彙總方式。新增感測器只新增目錄列，不改表結構與彙總定義。ADC 指標的單位是原始值，不換算 lux；`dust_raw` 的單位是 `raw_count`，不換算 µg/m³，也不當成 PM2.5 質量濃度；`co_raw`（MQ-7 一氧化碳模組的原始 ADC）同樣是 `raw_count`，不換算 ppm，不是 CO 濃度，也不是安全讀值；`sound_raw`（MAX4466 麥克風模組類比輸出一個取樣視窗的 RMS 計數，經遷移 `004_sound_metric.sql` 加入目錄）同樣是 `raw_count`，不換算 dB、dB SPL 或 dBA，也不是響度；尺度取決於放大器（MAX4466 的增益由微調電阻決定；韌體 0.5.0 的 MAX9814 有 AGC），只在同一個 `sensor_revision` 內比較。雲端沒有也不收任何音訊。目前目錄為 `temp_c`、`rh_pct`、`light_raw`、`dust_raw`、`co_raw` 與 `sound_raw`（ADC 類皆為 0–1023，彙總 `min`、`max`、`avg`）。批次沒有 `co_raw` 或 `sound_raw` 時照樣接受，該指標視為缺值。 |
| `sample_context` | `(firmware_version, sensor_revision, config_version)` 的維度表。樣本以 `context_id` 引用，圖表據此標出版本變化。 |
| `device_event` | Hypertable。唯一索引 `(device_id, event_id, timeline_at)`；查詢索引 `(device_id, deployment_id, timeline_at DESC)`。 |
| `batch_receipt` | Hypertable，按 `batch_created_at` 分 chunk。唯一索引 `(device_id, deployment_id, batch_id, batch_created_at)`；`batch_created_at` 在凍結本文內，重送一定落在同一個 chunk。保留 14 日。 |
| `batch_payload` | 已接收批次的壓縮本文，按接收時間每小時一個 chunk，歸檔確認後刪除。 |
| `latest_metric` | 每個 `(device_id, deployment_id, metric_id)` 一列，只以 `edge_received` 且較新的有效讀值更新；晚到批次不把時間往前挪。總覽讀這張表。 |
| `stream_watermark` | 每個 `(device_id, deployment_id, stream_id)` 一列：新插入的樣本數與最大 `seq`，供回補比對。 |
| `rule_outbox` | 每個接收批次一列，供通知評估取用。 |

**去重分兩層，不另設全域身分表。** 批次層由 `batch_receipt` 擋住重送；紀錄層由 hypertable 的唯一索引擋住回補或邊緣錯誤造成的重複。Timescale 的唯一索引必須包含分區時間欄；`edge_received` 紀錄的 `timeline_at` 由 Pi 凍結、重送不變，可以直接當鍵。`cloud_received` 紀錄的 `timeline_at` 是批次首次接收時間，只受批次層保護，所以回補不涵蓋這類紀錄。

**為什麼一個指標一列。** 每個指標各有值、品質與錯誤碼；附錄的氣體感測器也會讓不同部署的指標集合不同。窄表讓新增指標只動目錄，連續彙總也只需要一套定義。代價是列數等於樣本數乘以指標數，近期未壓縮 chunk 的索引較大；舊資料轉 columnstore（`segmentby device_id, metric_id`）後成本會降下來。

原始明細以樣本為單位分頁：先取一頁樣本鍵，再取這些樣本的全部指標。`tenant_id` 與 `deployment_id` 須符合服務端授權，同台裝置的兩次部署不共用查詢範圍。游標固定同樣的裝置、部署、時間基準與半開時間窗 `[from,to)`，不用深頁 `OFFSET`。晚到資料可能改變結果，互動分頁不承諾跨請求快照。

```sql
WITH page AS (
  SELECT DISTINCT timeline_at, stream_id, seq
  FROM telemetry_point
  WHERE device_id = $1 AND deployment_id = $2 AND time_basis = $3
    AND timeline_at >= $4 AND timeline_at < $5
    AND (timeline_at, stream_id, seq) < ($6, $7, $8)
  ORDER BY timeline_at DESC, stream_id DESC, seq DESC
  LIMIT $9
)
SELECT p.timeline_at, p.stream_id, p.seq, p.metric_id, p.value, p.quality,
       p.error_code, p.edge_received_at, p.received_at
FROM telemetry_point AS p
JOIN page USING (timeline_at, stream_id, seq)
WHERE p.device_id = $1 AND p.deployment_id = $2 AND p.time_basis = $3
  AND p.timeline_at >= $4 AND p.timeline_at < $5
ORDER BY p.timeline_at DESC, p.stream_id DESC, p.seq DESC, p.metric_id;
```

## 6. 時間序列查詢與彙總

| 要回答的問題 | 資料與查詢路徑 |
|---|---|
| 這台裝置過去 30 天的溫濕度怎麼變？哪些時段缺測？ | Grafana 以唯讀角色查遙測庫，範圍超過 6 小時改讀 5 分鐘彙整。 |
| Garmin 穿戴資料在這段時間怎麼變？ | Grafana 查授權範圍內的 `wearable_*_attributed` 歸屬資料。 |
| 溫度突然跳變時，裝置是否重啟、換探頭或改採樣間隔？ | `device_event` 與 `sample_context`，依裝置與時間查並與曲線對齊，不從 debug log 反推歷史。 |
| 這台裝置的 serial timeout 或某批寫入錯誤發生在哪裡？ | 受權限管控的日誌查詢，見第 7 節。 |

使用者登入 Grafana，由 Grafana 的 PostgreSQL 資料來源查詢資料（已部署：儀表板含 Track A 與 Garmin 歸屬視圖，見 [`grafana/README.md`](../../track-a/cloud/grafana/README.md)）。Grafana 只有一個組織，無法依租戶限制，登入者是跨租戶的維運者；因此另有已建成的 Query API（`telehealth-cloud serve --role query`，裝置 ALB 的 8445 埠），給程式化、依租戶的存取：bearer token 有到期時間、可撤銷、限定租戶，時間軸有點數上限（端點見[雲端 README](../../track-a/cloud/README.md)）。Timescale 的連續彙總與每租戶資料來源只有設計，**沒有建**：Grafana 在範圍超過 6 小時時讀排程工作維護的 5 分鐘彙整表（[說明](../../track-a/cloud/grafana/README.md#儀表板)），其餘範圍與 Query API 在查詢時從原始列計算。時間軸可依部署、指標、時間區間和 `time_basis` 篩選；樣本明細及事件沿用相同篩選。預設畫 Pi 收件序列；Pi 時鐘未知的紀錄可另選雲端收件序列，兩者不在同一桶混算。選擇符合每序列 1,200 點、每圖表查詢 6,000 點預算的最細尺度，原始資料另有硬上限，匯出使用獨立的查詢預算。

| 範例（單一指標、對齊 UTC 時間桶） | 回應資料 |
|---|---|
| 單裝置 2 小時，60 秒取樣 | 120 個原始樣本，包含時間品質與故障空窗。 |
| 單裝置 24 小時 | 約 288 個 5 分鐘桶，取代 1,440 個原始樣本。 |
| 單裝置 30 天 | 約 720 個 1 小時桶，取代 43,200 個原始樣本。 |
| 20 台比較 30 天 | 約 600 個 1 日桶，共用結果預算；縮小範圍或裝置數後才回更細。 |

- **桶不是一個平均值。** 每指標存 `min/max/sum/valid_count` 與樣本數；上卷以總和除以有效筆數。Pi 記錄的 USB 斷線和序號缺口用來解釋缺測；不能從收件時間推定精確採樣時間，也不能以補傳證明資料新鮮。沒有有效值的桶回空值，不補零，也不跨缺口連線。
- **彙總用 Timescale 內建機制。** 5 分鐘彙總直接讀 raw；1 小時與 1 日彙總疊在下一層之上（hierarchical continuous aggregate）。開啟 real-time aggregate（`materialized_only = false`），尚未物化的尾端由 Timescale 從 raw 即時補算。晚到資料由 invalidation log 標記，下次刷新只重算受影響的桶，不必自建重算佇列。圖表標示桶寬與涵蓋範圍。
- **日桶的時區。** 日桶預設對齊 UTC；要以台灣日界顯示時，1 日彙總改用帶時區參數的 `time_bucket`。

```sql
CREATE MATERIALIZED VIEW telemetry_5m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT device_id, deployment_id, time_basis, metric_id,
       time_bucket(INTERVAL '5 minutes', timeline_at) AS bucket,
       min(value) FILTER (WHERE quality = 'valid') AS v_min,
       max(value) FILTER (WHERE quality = 'valid') AS v_max,
       sum(value) FILTER (WHERE quality = 'valid') AS v_sum,
       count(*)   FILTER (WHERE quality = 'valid') AS valid_count,
       count(*) AS sample_count
FROM telemetry_point
GROUP BY device_id, deployment_id, time_basis, metric_id, bucket;
```

| 物件 | 初始設定，需以代表性資料驗證 |
|---|---|
| `telemetry_point` | raw 保留 30 日；10 日後轉 columnstore（`segmentby device_id, metric_id`，`orderby timeline_at DESC`）。 |
| `telemetry_5m` | 每 5 分鐘刷新，`start_offset` 8 日、`end_offset` 5 分鐘；保留 90 日。 |
| `telemetry_1h`、`telemetry_1d` | 疊在下一層之上，刷新回看 8 日以上；保留 1 年。 |

三個期限要互相配合：
- 刷新回看（8 日）涵蓋重試窗口（7 日）加一個批次週期，晚到資料一定會被重算。
- 刷新窗口短於 raw 保留期（30 日），刷新時不會遇到已刪 raw 的區間而清空彙總。
- columnstore 延遲（10 日）長於刷新回看與回補窗口，重送與回補不會寫進已壓縮的 chunk。

**如何調效能。** 用代表性 30 天資料和混合寫入，跑 `EXPLAIN (ANALYZE, BUFFERS)` 看裁剪了哪些 chunk、掃描與回傳列數及 disk I/O；另量資料來源回傳 bytes、儀表板暖／冷 P95/P99、連線池、WAL 與刷新延遲。先限制時間、裝置數、點數和慢查詢併發，再考慮按已授權範圍快取已完成的桶；禁止跨租戶快取。讀取副本只服務允許明示落後時間的歷史查詢。

## 7. 原始批次歸檔與診斷日誌

**原始批次歸檔。** `batch_payload` 在收件交易內寫入，所以只要收據是 `accepted`，本文就一定在庫內。
- 歸檔工作每小時把已滿一小時的 chunk 匯出成 `raw/v1/date=YYYY-MM-DD/hour=HH/part-N.jsonl.zst`，附 manifest（批次數與各批 digest）。讀回並核對 manifest 後才刪除該 chunk；失敗就保留 chunk 並告警。
- 用途：修正正規化錯誤後重建資料、稽核，以及在 PITR 之後補回回補窗口以外的資料。重建時依紀錄鍵冪等寫入。
- 物件的保留期與存取權依[共同規格](../shared.md#研究資料與隱私)辦理，生命週期規則把舊物件轉冷儲存。歸檔不取代資料庫備份。

**診斷日誌。** 維運日誌不進遙測庫。Pi 與各服務經 OpenTelemetry Collector 送日誌後端（AWS 用 CloudWatch Logs；備案用 Loki）。索引標籤只用環境、服務等低基數欄位；`device_ref`、`batch_id`、`trace_id` 放在結構化欄位，不當成 stream label。Pi 的診斷日誌依期望配置的額度限量，可採樣或丟棄並計數；它不能取代產品事件或原始量測。查詢一律限制時間窗、掃描量與併發。例如在故障前後 15 分鐘內查一台裝置的 serial timeout：

```logql
{env="prod", service_name="edge-uploader"} |= "serial_timeout" | device_ref="d-018"
```

CloudWatch Logs Insights 的等價查詢以 `filter service_name = "edge-uploader" and device_ref = "d-018"` 縮小範圍。若常態需求是跨裝置查某類事件，在 `device_event` 加對應索引，不靠日誌全文搜尋。

## 8. Heartbeat、期望配置與回補

**在線狀態。** 控制庫的 `device_presence` 每個 reporter 一列，保存 `last_seen_at`、有界的子裝置觀測列表、已套用的配置版本、待傳積壓與憑證到期時間。並行 upsert 拒絕較舊的快照；查詢時子裝置按各自的 `observed_at` 判斷過期。Device API 只讀寫控制庫，不碰遙測庫。10,000 台每分鐘一次約 167 次 upsert/s，以 HOT 更新（調低 fillfactor）處理，不需 Redis；只有實測確認瓶頸在狀態讀寫時才評估 Redis，屆時 TTL 消失或 failover 遺失只能顯示 `UNKNOWN`。

**期望配置。**
- `desired_config` 以版本保存，指派給單台 reporter 或群組；heartbeat 回應帶目前應套用的版本與設定。
- 上報相位由雲端依 `reporter_id` 雜湊在批次週期內分散指派，取代各裝置自行亂數。
- 推新配置時先套用到小群組，看 `device_presence` 的已套用版本收斂且錯誤率正常，再擴大範圍；回退就是改回舊版本。
- Pi 程式更新可沿用同一機制：期望配置帶目標版本、物件儲存的下載網址與簽章，Pi 驗證簽章後才安裝。UNO 韌體燒錄不在本期範圍。若日後改用 AWS IoT Jobs，見[供應商選擇](cloud-selection.md#iot-平台評估)。

**回補。** 回補比對工作每幾分鐘執行一次，用 heartbeat 回報的各 stream 已被雲端接收的樣本數（`delivered_count`，在途批次不算，所以不必另外判斷待傳是否清空）比對 `stream_watermark`。兩邊都以 `(device_id, deployment_id, stream_id)` 計數：Pi 只數綁定目前部署的紀錄，雲端的筆數若跨部署相加，舊部署的樣本就會蓋住新部署的缺口。當 Pi 的數字大於雲端、且持續兩個 heartbeat 週期以上，就在控制庫建立回補請求（部署、stream 與 seq 範圍）；Device API 在下一次 heartbeat 回應中帶給 Pi，且只帶該 reporter 目前仍依 C4 有效期間指派的裝置與部署的請求。Pi 只以新批次重送該部署的原紀錄，已存在且內容相同的紀錄在收件時視為已存；雲端的筆數追上後請求結案（`matched`）。Pi 回報重送完畢而雲端仍較少時也結案（`unmatched`，例如 Pi 時鐘不可信時收下的樣本無法還原），同樣的差距之後不再重複要求，差距變大才會有新的請求。stream 不再出現在 heartbeat，或裝置在該部署已不在指派期間內時，請求以 `withdrawn` 結案，不佔用 Pi 回應的名額。比對先讀 Pi 回報的狀態，再讀遙測庫，所以 Pi 的 `done` 不會和更舊的筆數配成 `unmatched`。回補窗口 7 日，只涵蓋 `edge_received` 紀錄。

## 9. 產品通知

範圍是環境讀值與裝置狀態的通知，給使用者或照護者。這不是健康警報，也不推論健康風險（見[規格](spec.md#驗收與限制)）。

- **規則。** 控制庫保存規則：適用範圍（租戶或部署）、指標、條件、門檻、持續時間、恢復門檻（避免反覆觸發）與靜音時段。狀態規則另有：Pi 為 `STALE`、UNO 斷開、超過一段時間沒有有效讀值。
- **評估。** 規則評估器以 `FOR UPDATE SKIP LOCKED` 取用 `rule_outbox`，讀 `latest_metric` 與近期資料，更新控制庫的 `alert_state` 並寫入 `notification_outbox`，最後刪除已處理的 outbox 列。處理是至少一次，`alert_state` 依 `(rule, device, deployment)` 冪等更新。
- **只有新鮮資料能觸發即時通知。** `timeline_at` 超過新鮮度門檻（測試預設兩個採樣週期）的補傳或晚到資料，只在歷史上標記，不發通知。
- **「沒有資料」要靠掃描。** 狀態規則無法由到達的資料觸發；過時掃描每 30 秒檢查 `device_presence` 與 `latest_metric`。
- **發送。** 通知發送以 `(alert_id, transition)` 去重，失敗退避重試並記錄送達結果。
- **與維運告警分開。** Grafana 告警只看服務健康；metrics 刻意不帶裝置 ID，所以逐台裝置的通知只能由這裡產生。

## 10. 多租戶、配額與讀取

- **授權。** 目前 Grafana 資料來源使用唯讀角色 `telehealth_reader`，只能 `SELECT` 指定的表與歸屬視圖，不能讀 `batch_payload`、`batch_receipt` 與 Garmin 基底表；但不限租戶，登入者看得到所有部署（Query API 才依租戶）。以下為尚未建的設計：資料來源只能讀取已限定租戶、部署與授權對象的視圖，不能直接讀取原始表。不同存取範圍分開資料來源與憑證，並限制各群組能查哪些資料來源。儀表板變數及查詢中的篩選條件只供互動，不是授權邊界。
- **配額。** 每台與每租戶的收件額度以各副本本地的 token bucket 執行，額度按副本數分攤。查詢併發、點數預算與匯出預算按租戶計算。要精確的全域限流需要共享計數器，目前不需要。
- **總覽更新。** Grafana 總覽從 `latest_metric` 與 `device_presence` 的唯讀視圖取值，先以 30 秒為刷新週期。

## 11. 可觀測性與可用性

**指標。** metrics label 不用裝置、批次或請求 ID。
- 收件：請求大小與速率、`accepted` 延遲 P50/P99、`409`／`4xx`／`429`／`503` 次數、合併提交的批次數與耗時、連線池等待。
- 遙測庫：WAL 速率、提交延遲、彙總刷新延遲、columnstore 工作；控制庫：heartbeat 寫入延遲。
- 裝置群：由定時工作從控制庫彙總，包括各在線狀態的裝置數、待傳積壓與最舊待傳年齡的分布、48 小時內到期的憑證數、配置收斂比例、未結案的回補請求數。
- 其他：歸檔延遲、通知送達延遲。
- **Canary：** 一台持有真實憑證的合成 Pi 每分鐘送批次與 heartbeat，檢查資料可查且在線狀態正確。

**可用性與持久性分開看。**
- 單一區域，服務副本跨可用區。遙測庫的 HA replica 預設是非同步；要讓 `accepted` 的資料在單一可用區失效時不遺失，須選一個同步加一個非同步 replica 的配置，代價是寫入延遲與費用。若採非同步，就要明示遺失窗口，並由 7 日內的邊緣回補補齊。
- 控制庫用 Multi-AZ。
- 遙測庫失效：收件回 `503`，Pi 保留待傳；heartbeat、配置下發與在線狀態照常；歷史查詢暫停。
- 控制庫失效：在線狀態顯示 `UNKNOWN`；收件在授權快取期限內繼續，之後回 `503`；配對暫停。
- 兩個資料庫都以備份加 WAL 做 PITR。遙測庫還原到較早時點後，該時點之後的收據與紀錄會消失，而 Pi 已清掉這些批次；回補比對會發現筆數差異並要求回補。超過回補窗口的部分從歸檔重建。備份能還原，不代表服務不會中斷。

## 12. 驗收情境

| 情境 | 量測與初始目標，尚未驗證 |
|---|---|
| 10,000 台穩態混合讀寫 | 20 QPS 總覽加 20 QPS 歷史，含單裝置與 20 裝置的長窗，冷／暖快取都量；單裝置 24 小時、30 天圖表 P95 ≤750 ms；`accepted` P99 ≤1 秒，`accepted` 的資料立即可查。 |
| 同秒齊發、正常錯峰、長時間持續上報 | 量入口 requests/s、連線、合併提交大小與最忙的寫入資源。超額只回帶 `Retry-After` 的 `429`／`503`；流量回到可持續範圍後，Pi 積壓在預期時間內清空。 |
| 打滿遙測入口、暫停遙測庫寫入 | 至少 99% 入口接收的 heartbeat 於 2 秒內寫成可讀狀態；遙測庫恢復後積壓清空，無重複紀錄。 |
| 在提交前、提交後回應前中止 Ingest；並行重送同一批 | 不誤回 `accepted`；重送取得同一張收據；無重複紀錄。同鍵不同內容回 `409`。 |
| Pi 收件與雲端收件、重送、晚到與換派 | UNO 可依 `edge_received` 查長窗；Pi 時鐘未知時有分開標示的 `cloud_received`。驗證半桶、同時刻分頁、晚到刷新與部署隔離；舊資料不刷新在線狀態、不觸發即時通知。 |
| 憑證：未知 CA、過期、撤銷、到期前更新 | 前三者被拒；撤銷在 60 秒內生效；更新期間不中斷上報。 |
| 推送新配置 | 群組內的已套用版本在兩個 heartbeat 週期內收斂；套用失敗的裝置回報原因並維持舊配置。 |
| 遙測庫還原到較早時點 | 回補請求在三個 heartbeat 週期內發出，筆數比對一致後結案，無重複紀錄。 |
| 通知 | 超過門檻並持續指定時間只發一次；恢復後發一次恢復通知；補傳資料不發通知；過時裝置在掃描週期內被偵測。 |
| 重啟服務副本、模擬單一可用區失效 | 無黏性會話；分別量資料遺失與恢復時間，RTO ≤5 分鐘為測試目標。裝置入口及 Grafana 查詢以月可用性 99.9% 起步，合法且在額度內卻被回 `429`／`503` 的請求計為失敗。正式上線前分別演練 failover 與 PITR。 |

## 參考

- [PostgreSQL 複合索引](https://www.postgresql.org/docs/current/indexes-multicolumn.html)、[Timescale 唯一索引](https://www.tigerdata.com/docs/build/performance-optimization/hypertables-and-unique-indexes/)、[連續彙總](https://www.tigerdata.com/docs/learn/continuous-aggregates/)、[Real-time aggregates](https://www.tigerdata.com/docs/learn/continuous-aggregates/real-time-aggregates)、[Hierarchical continuous aggregates](https://github.com/timescale/docs/blob/latest/use-timescale/continuous-aggregates/hierarchical-continuous-aggregates.md)、[刷新與 invalidation](https://www.tigerdata.com/blog/continuous-aggregate-refresh-demystified)、[Tiger Cloud HA](https://www.tigerdata.com/docs/deploy/tiger-cloud/tiger-cloud-aws/high-availability/high-availability)
- [ALB mutual TLS](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html)、[AWS Private CA 定價](https://aws.amazon.com/private-ca/pricing/)、[Kinesis Data Streams 監控](https://docs.aws.amazon.com/streams/latest/dev/monitoring-with-cloudwatch.html)、[Kafka Design](https://kafka.apache.org/42/design/design/)
- [Loki LogQL](https://grafana.com/docs/loki/latest/query/log_queries/)、[Grafana 資料來源](https://grafana.com/docs/grafana/latest/datasources/)
