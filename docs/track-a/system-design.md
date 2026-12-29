# Track A System Design

[產品規格與驗收](spec.md) · [Endpoint／Edge Device](edge-design.md) · [Cloud](cloud-design.md) · [雲端供應商選擇](cloud-selection.md)

**本期以 Arduino UNO＋Raspberry Pi 4 PoC 為核心，雲端上報另列切片同期交付。** UNO 經 USB serial 交給 Pi，完成本地保存；Wokwi 與虛擬序列埠重播用來在通電前驗證 Pi 端，不能取代實機驗收。M2 的本機驗收不依賴雲端，也不依賴 Track B；雲端按[Roadmap](roadmap.md#雲端交付與-pi-端平行)的 C1–C5 驗收，不做 Kubernetes。

| 文件 | 責任 |
|---|---|
| [Track A 規格](spec.md) | 量哪些值、呈現與操作要求、預算、限制與通過條件。 |
| [UNO／Pi 本機設計](edge-design.md) | 感測、USB serial、Pi 收件時間與序號、本地保存，以及選配的雲端上報端。 |
| [Cloud](cloud-design.md) | 裝置身分與註冊、同步收件、時間序列與彙總、期望配置與回補、產品通知、可觀測性與擴容路徑；每個元件列出 AWS 方案與開源備案。 |
| [Garmin 穿戴資料](garmin-design.md) | 路徑 A 已實作，接收服務與入庫排程已部署：Garmin Health API push 經 API Gateway、授權過濾與 S3 落地區入庫；資料模型、更新規則與時間基準；授權、退出與保存期限；Personal API 與 Labfront 匯出列為備案，不實作；範圍與時程風險。 |
| [風險預測](risk-forecast.md) | 隔天靜息心率預測的排程與營運：模型檔放哪、怎麼換版本；2026-12-23 在 AWS 上線，每天 07:00 執行（`risk.tf`）；在自己的系統裡算、不交給第三方，依隱私政策可對真實資料跑。預測的是隔天 RHR 的分布（`wearable predict`，表 `risk_distribution`，格式見[分布預測](risk-distribution.md)）。 |
| [雲端供應商選擇](cloud-selection.md) | AWS、Google Cloud、Azure 與 IoT 平台的比較，AWS 初步方向及 Kubernetes 遷移條件。 |
| [Roadmap](roadmap.md) | 實作順序、里程碑與退出條件；雲端切片的順序與期限。 |

## 端到端架構

### 採集與入庫

圖中依職責分區，不按 Terraform 部署邊界分區。[Pi 雲端服務與共用遙測庫](../../track-a/cloud/deploy/aws/README.md)及 [Garmin 接收服務](../../track-a/cloud/deploy/garmin/README.md)已部署到 AWS 雪梨（`ap-southeast-2`）。讀取端另見[使用者雲端查詢與維運](#使用者雲端查詢與維運)。

![採集與入庫：Pi 雲端接收在左，Garmin 接收在右；兩側連到下方的共用 TimescaleDB](intake.svg)

[Mermaid 原稿](intake.mmd)
<!-- 在倉庫根目錄更新圖檔：mmdc -i docs/track-a/intake.mmd -o docs/track-a/intake.svg -->

- **不依賴 AWS 的本機路徑。** Pi 本機流程先以虛擬序列埠重播驗證；2026-12-13 起兩台實機 Pi 以 systemd 運作。本機故障情境只以 pytest 與重播驗證，不做實機演練。雲端服務也可用本機 compose 演練，入口是 nginx。
- **雲端驗收。** Garmin：兩位研究者的帳號已授權，push、S3 落地與 loader 入庫持續運作。Pi：兩台實機 Pi 已經 ALB 配對，以 mTLS 上報與送 heartbeat，用戶端憑證已在正式環境自動更新（[2026-12-20 查詢](../../track-a/cloud/deploy/aws/README.md#實機-pi-在-aws-上運作2026-12-20-查詢)）；還沒有逐項對照 P3 紀錄。
- **不在圖內。** [隔天靜息心率預測](risk-forecast.md)每天從遙測庫讀手錶資料，再把結果寫回同一個庫。產品通知只有[設計](cloud-design.md#9-產品通知)，沒有實作。

### 使用者雲端查詢與維運

[使用者雲端查詢](cloud-design.md#6-時間序列查詢與彙總)使用 **Grafana 作前端**。瀏覽器經 CloudFront 與內部 ALB 登入 Grafana，Grafana 以唯讀角色查兩個庫，Track A 共八張儀表板，預設首頁是「RHR 預測」。首頁的「背景」列與「自由比較」讀資料庫的 `insight_*` 視圖（Pi 的 `edge_received` 樣本與歸屬後的手錶讀值合成一張序列表，「平常」與日曆日的定義只寫在資料庫），UNO 與參與者由使用者各自選，系統不以 `deployment_id` 把人和 Pi 配對；已部署到雪梨（2026-12-20 以兩台 UNO 與兩位參與者的資料查詢確認；「RHR 預測」於 2026-12-23 上線）。Grafana 無法依租戶限制，所以另有已建成的 Query API（`telehealth-cloud serve --role query`，8445 埠）：bearer token 有到期時間，依租戶限定範圍，給程式化存取。每租戶資料來源與連續彙總仍是設計，尚未建。CloudWatch 的日誌與服務指標屬維運，在同一個 Grafana 裡另有三張 AWS 儀表板。

```mermaid
flowchart TB
  subgraph ProductQuery["使用者雲端查詢 · 已部署（雪梨）"]
    User["使用者瀏覽器"] -->|"登入"| UserGrafana["Grafana · 使用者前端<br/>量測時間軸與裝置總覽"]
  end

  UserGrafana -->|"唯讀 · 環境與穿戴時間序列"| Telemetry[("共用 TimescaleDB")]
  UserGrafana -->|"唯讀 · 裝置狀態與歸屬"| Control[("RDS · 裝置控制庫")]

  subgraph Observability["維運查詢"]
    Operator["維運人員"]
    Operator -->|"Logs Insights／告警"| CloudWatch["CloudWatch · 已部署<br/>服務日誌與指標、Garmin 告警"]
  end

  UserGrafana -->|"唯讀 · 三張 AWS 儀表板"| CloudWatch

  PiCloud["Pi 雲端服務"] -->|"ECS 日誌"| CloudWatch
  GarminCloud["Garmin 接收與入庫"] -->|"Lambda／loader 日誌"| CloudWatch
```

其他維運元件：ECR 保存容器映像，Cloud Map 提供內部服務解析，Secrets Manager 管理機密，另有一次性 Fargate 任務執行 `admin` 與 `migrate`。

## IoT 特化：實體世界的狀態不能靠 HTTP 成功率推斷

| Track A 特有問題 | 設計要求與驗收例 |
|---|---|
| **USB 中斷與連外中斷不同。** UNO 沒有持久緩存。 | 拔 USB 或 Pi 停機造成的缺口不能補回。只有 Pi 已保存的資料，才能在啟用雲端後重送或回補。 |
| **收件時間不是採樣時間。** UNO 只提供相對 uptime 與序號。 | 分開 Pi／雲端收件時間。Pi 無可信時鐘須標出；重啟或換連線不能把相同序號當成同一筆。 |
| **Pi 在線不代表 UNO 持續量測。** | 分別呈現 Pi 可達性、USB 掛接、最後收件與各感測器品質；實測拔 USB 和探頭失效。 |
| **同型裝置會同時行動。** 共用整點排程、停電恢復、AP 重啟或雲端恢復後的補傳，都可把瞬間流量放大數十倍。 | 雲端在 heartbeat 回應指派上報相位；過載時回 `429`／`503` 並帶 `Retry-After`，Pi 依此退避並加抖動。補傳速率與診斷日誌都有上限，heartbeat 從邊緣到雲端保留容量。用齊發與持續高流量驗證，不只看平均 QPS。 |
| **數值需要量測脈絡。** 擺位、自熱、故障、換探頭或韌體更新都可能造成統計斷點。 | 原值與派生值分開，保留單位、時間／指標品質、感測器與韌體版本、採樣配置與可取得的校正或安裝紀錄。ADC 不換名為 lux，粉塵 ADC 不換名為 µg/m³ 或 PM2.5 質量濃度，MQ-7 的 ADC 不換名為 ppm 或 CO 濃度，麥克風的 RMS 計數不換名為 dB、dB SPL 或響度，缺測不填零。把重啟、換探頭與配置變更顯示在圖表上，讓使用者能回查變化的原因。 |
| **換機不能改寫歷史。** | USB 埠不是裝置身分。每台 Pi 以自己的憑證上報；註冊庫記錄 Pi、UNO 與部署的歸屬期間，雲端只接受該 Pi 在該期間有權上報的紀錄，積壓資料不得改掛新部署。 |
| **現場裝置要能遠端管理。** 上報節奏、診斷額度與憑證不能靠到現場改檔。 | 雲端保存每台 Pi 的期望配置，經 heartbeat 回應下發；Pi 回報實際套用的版本。憑證到期前自動更新，撤銷後在授權快取期限內失效。 |
| **雲端資料可能比邊緣少。** 資料庫切換或還原可能遺失已確認的批次，而 Pi 已清掉待傳項目。 | Pi 在回補窗口內保留本地歷史，並回報各 stream 已保存的筆數；雲端比對後要求回補。回補沿用原紀錄鍵，不產生重複。 |

## 邊緣與雲端的共同契約

啟用選配雲端後，Pi 是唯一 HTTPS 上報端。[Edge](edge-design.md) 負責採集、保存與上報，[Cloud](cloud-design.md) 負責身分、收件、持久化、查詢與裝置管理。UNO 只走 USB serial。以下條款不增加本期驗收項目。

### 裝置身分

| 項目 | 規則 |
|---|---|
| 憑證 | 每台 Pi 在本機產生私鑰，私鑰不離開 Pi。配對時以一次性 claim token 換取專案 CA 簽發的 X.509 用戶端憑證；之後遙測、heartbeat 與憑證更新都走 mTLS。`reporter_id` 只取自憑證，不取自請求本文。 |
| 歸屬 | 註冊庫是 Pi（reporter）、UNO（`device_id`）、`deployment_id` 與租戶歸屬的唯一依據。指派有起訖時間；換派是結束舊指派、建立新指派，不改寫舊期間。 |
| 失效 | 憑證過期、被撤銷或 reporter 被停用時拒收。撤銷在雲端授權快取期限內生效，測試預設 60 秒。 |
| 端點 | Pi 只設定固定的服務網域（裝置 API 與配對 API 各一個），不綁定負載平衡器或雲端供應商的網域；更換雲端入口時裝置不必改設定。 |

### 樣本、事件與時間

| 欄位 | 來源與不變量 |
|---|---|
| `device_id`, `stream_id`, `seq` | 樣本鍵。`device_id` 是配對身分，不是 USB 埠號。Pi 在 USB 重連或序號重置時建立新 `stream_id`，保留收到的 `seq`；首筆不一定為 0。重送與回補都沿用原鍵。 |
| `deployment_id` | Pi 接收時綁定每筆紀錄的部署。每批只含同裝置、同部署；未綁定的紀錄只留本地，不自動補上現行部署。換派時先結束舊連線，歸屬不明的紀錄隔離。 |
| `edge_received_at`, `received_at` | 前者是 Pi 首次收件 UTC；後者是該批次第一次被雲端接收（`accepted`）的時間，重送同一批次不改變它。UNO 無可信採樣 UTC；Pi 時鐘無效時 `edge_received_at` 為 `null`。樣本以 Pi 收件時間為 `timeline_at`（`time_basis=edge_received`），無可信 Pi 時間才用雲端收件時間（`cloud_received`）。兩者都不當成採樣時間。 |
| `metrics` | 每個指標獨立保存數值與 `quality`（`valid`、`invalid`、`missing`）。讀取失敗值為 `null` 並保留原因；超界的原值可保留，但不進有效統計。不得用單一 `sensor_ok` 抹去其他指標。單位由雲端的指標目錄定義，另保留韌體、感測器及採樣配置版本。 |
| `kind=event`, `event_id`, `event_type` | Pi 觀察到的接上、拔除、重啟或配置變更另存事件，以 `(device_id, event_id)` 冪等。保留觀測時間及其品質；它不是數值樣本或可限額丟棄的診斷日誌。 |
| `batch_id`, `batch_created_at` | Pi 在每個批次週期把已保存、尚未入批的紀錄凍結成批，不等連線恢復才組批。每筆紀錄只屬於一個批次，重送沿用同一份位元組。例外只有兩種：整批被拒後經人工確認，以新批次重送其中的合法紀錄；或雲端要求回補時，以新批次重送原紀錄。兩者都保留原紀錄鍵與部署。 |

範例是 **Pi 正規化後的雲端批次**。濕度讀取失敗，光線 ADC `0` 是合法讀值（不是缺值）；`dust_raw`、`co_raw` 與 `sound_raw` 是未校正的 ADC，`co_raw` 不是 ppm，`sound_raw` 是一個取樣視窗的 RMS 計數，不是 dB（也沒有任何音訊離開 UNO）；時間欄是 Pi 收件時間，沒有 UNO 採樣 UTC。

```json
{
  "schema": "envhealth.batch.v1",
  "device_id": "uno-018",
  "deployment_id": "install-042",
  "batch_id": "batch-017",
  "batch_created_at": "2026-11-25T06:30:01Z",
  "records": [
    {
      "kind": "sample",
      "stream_id": "serial-003",
      "seq": 12,
      "uptime_ms": 720000,
      "edge_received_at": "2026-11-25T06:30:00Z",
      "firmware_version": "0.5.1",
      "sensor_revision": "dht22-ldr-gp2y-mq7-max4466-r5",
      "config_version": "sample-60s-v1",
      "metrics": {
        "temp_c": {"value": 28.0, "quality": "valid"},
        "rh_pct": {"value": null, "quality": "missing", "error_code": "SENSOR_TIMEOUT"},
        "light_raw": {"value": 0, "quality": "valid"},
        "dust_raw": {"value": 512, "quality": "valid"},
        "co_raw": {"value": 300, "quality": "valid"},
        "sound_raw": {"value": 42, "quality": "valid"}
      }
    }
  ]
}
```

### 交付確認與失敗

`POST /v1/telemetry/batches` 的回應就是收據，沒有另外的收據查詢端點。Pi 建批時凍結 JSON UTF-8 位元組；雲端以解壓後本文的 SHA-256 小寫十六進位為 `batch_digest`。收據以 `(device_id, deployment_id, batch_id)` 為鍵，載明這三欄、`batch_digest`、`status`，以及 `accepted_at` 或拒收原因。

| 回應 | 意思 | Pi 的處理 |
|---|---|---|
| `200`，`status=accepted` | 整批已持久接收，最終可查。重送同一批得到同一張收據。 | 收據的 `batch_digest` 與本地相符，才清該批待傳項目；不刪本地歷史。 |
| `409`，`digest_conflict` 或 `record_conflict` | 同批次鍵已有不同內容，或批內某筆紀錄鍵已有不同內容。 | 移入可見隔離，不重試、不清理。 |
| `403`／`413`／`422`，`status=rejected` 附原因 | 授權、部署歸屬、大小、格式或重試窗口不符。整批不寫入任何紀錄。 | 移入可見隔離；確認原因後，才可依上節規則以新批次重送合法紀錄。 |
| `429`／`503` 附 `Retry-After`、逾時或連線失敗 | 暫時不能接收。 | 保留原批，依 `Retry-After` 加抖動退避，再重送同一份位元組。 |

**`accepted` 表示「持久接收」，不綁定由哪個雲端元件完成。** 本期設計在資料庫提交後才回應；日後收件改為先寫入有保留期的 log 時，Pi 端契約不變。「接收後多久可查」另訂服務目標，不是 Pi 清理待傳的條件。

自 `batch_created_at` 起 7 日是自動重試窗口的測試預設；雲端拒收超過窗口的批次（`retry_window_expired`）。收據保留期必須長於重試窗口（測試預設 14 日），所以收據過期後不會因同批次重送而產生重複。批內一筆永久錯誤就整批拒收；同鍵不同內容不得覆寫，伺服器的 `received_at` 不參與比對。

### 在線狀態與期望配置

`POST /v1/heartbeat` 只由 Pi 上報，身分取自憑證。請求是 Pi 當下的觀測快照，回應是雲端的期望配置。

| 方向 | 內容 |
|---|---|
| Pi 到雲端 | `sent_at`；授權範圍內每台 UNO 的 `device_id`、`deployment_id`、`link_state`（`attached`、`disconnected` 或 `unknown`）、Pi 實際觀察掛接狀態的 `observed_at` 與最後收件時間；待傳批次數與最舊待傳批次的建立時間；回補窗口內、綁定該部署的各 stream 的 `first_seq`、`last_seq`，以及已保存且已被雲端接收的樣本數 `delivered_count`（其中在 Pi 時鐘不可信時收下、無法回補的另計為 `untimed_count`）；已套用的 `config_version`、Pi 程式與 UNO 韌體版本；憑證到期時間。每個文字欄位不超過 128 字元，雲端建立配置版本時以同一上限檢查。 |
| 雲端到 Pi | `server_time`；期望的 `config_version` 及其設定（上報相位、批次週期、heartbeat 週期、補傳速率上限、診斷日誌額度）；待執行的回補請求（裝置、部署、stream 與 seq 範圍）。 |

Heartbeat 不走待傳佇列，也不改寫舊觀測時間。雲端僅以新鮮、順序正確的快照更新 `last_seen_at`，值為服務端入口時間；`sent_at` 只用於檢查時效及順序。子裝置狀態按各自的 `observed_at` 和觀測期限判斷；找不到觀測或觀測已過期則顯示未知，不因 Pi 的新 heartbeat 自動延長。

常開 Pi 測試預設每 60 秒錯峰上報，180 秒未見且路徑可觀察時為 `STALE`，無觀測或系統故障時為 `UNKNOWN`。UNO 的掛接、感測故障與最近讀值各自判定；Pi 在線或從待傳佇列上傳舊資料，都不證明 UNO 正在採樣。

期望配置以版本號冪等：Pi 只在版本變更時套用，並在下一次 heartbeat 回報已套用的版本；無法套用時回報原因並維持舊配置。本期 UNO 不接受序列指令，期望配置只改變 Pi 端行為；要遠端改 UNO 採樣間隔，需另做韌體支援。

## 容量假設

以下是雲端擴充的壓測模型，不是 PoC 規模。假設每組 UNO＋Pi 每 60 秒有一筆六指標（溫度、濕度、光線、粉塵 ADC、一氧化碳 ADC、聲音 RMS）樣本、一個批次與一次 heartbeat；批次週期可由期望配置調長，以延遲換取較少的請求數。

| 活躍裝置 | 樣本／秒 | 指標列／日 | 批次請求／秒 | heartbeat／秒 | 同秒齊發的請求數 |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 17 | 864 萬 | 17 | 17 | 2,000 |
| 10,000 | 167 | 8,640 萬 | 167 | 167 | 20,000 |
| 100,000 | 1,667 | 8.64 億 | 1,667 | 1,667 | 200,000 |

10,000 台是第一個雲端壓測目標，不是容量聲明。30 天約 25.92 億指標列；以每樣本 450 bytes 粗估（六指標），原始批次本文約 194.4 GB，未含索引、WAL、彙總、備份及複寫。TLS 建連、診斷日誌 bytes/s 與 Web 讀取 QPS 另量。**先跑代表性時間軸查詢，再用相同資料混入持續寫入、齊發與單可用區失效。** 依先到瓶頸的資源決定擴容位置；收件何時改走 log，見 [Cloud 的升級路徑](cloud-design.md#升級路徑有保留期的-log)。
