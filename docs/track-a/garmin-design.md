# Track A System Design：Garmin 穿戴資料

[端到端架構圖](system-design.md#端到端架構) · [Cloud](cloud-design.md) · [Roadmap](roadmap.md) · [Track A 規格](spec.md)

本文件記錄 2026-12-11 對「把 Garmin Vivosmart 5 的資料接到 AWS」的調查與建議架構。2026-12-12 實作路徑 A（Health API push，第 2 節）：receiver、同意頁與 callback、授權名冊、loader、`wearable_*` 資料表與 `telehealth-cloud wearable` 指令都在 [`track-a/cloud`](../../track-a/cloud/README.md)，部署用 Terraform 在 [`deploy/garmin`](../../track-a/cloud/deploy/garmin/README.md)（receiver 堆疊）與 [`deploy/aws`](../../track-a/cloud/deploy/aws/README.md)（loader 的排程任務）。**以本機測試（moto 模擬 AWS、真實 TimescaleDB）與離線 Terraform 測試驗證；receiver 堆疊與 C5（含 loader 排程）已在 2026-12-12 部署到雪梨，已用一個真實帳號授權成功、收到權限變更通知與資料 push 並由 loader 入庫（2026-12-12，`dailies`、`epochs`、`stressDetails`、`allDayRespiration`），也不在 M2、M2C 的驗收內。** redirect URL 沿用第一版最小部署的網址，Garmin app 已核准。B、C 留在本文件當備案，不實作（第 3 節）。已納入 12/16 12:00 鎖定的實作標的；2026-12-20 查詢時，兩位研究者以自己的帳號授權，資料涵蓋 2026-12-12 至 12-20。標 `[INFERENCE]` 的是依文件推論、沒有實測的部分。

## 1. 結論：跳過 Labfront，改從 Garmin Connect 取資料

| 項目 | 調查結果 |
|---|---|
| Labfront 沒有 API | 唯一能用程式取資料的是 [Developer Access](https://help.labfront.com/developer-access)：每 6 小時更新一次的 S3 bucket，起價 US$4,000，超過 [Roadmap](roadmap.md#現況與前提) 的新增支出上限 NT$1,000。 |
| 與現行 Labfront 收集並存 | Labfront 支援同一支手錶同時配對 Garmin Connect 與 Labfront Companion（[雙 App 設定](https://help.labfront.com/participant-onboarding-garmin-and-labfront)），所以加上 Garmin Connect 不會中斷現在的 Labfront 收集。若 Labfront 專案目前只用 Companion，要照該流程重新配對一次。`[INFERENCE]`：依文件推論，未實測。 |
| 單一帳號展示（備案） | Garmin 官方的 [Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)（第 3 節 B）：用自己的帳號產生 API key、依日期查詢，不必等 Health API 審核。它只能讀自己的資料，不能取代參與者授權。已實測，但不實作。 |
| 參與者收集 | Garmin Health API 的 push，接到 AWS（第 2 節）。收資料前要有研究授權與同意書，receiver 也要先上線。 |

Garmin 在 2026-10 推出 **Starter Access**：最多 1,000 位使用者、只有 push、拿不到歷史資料，申請時要有公開網站與隱私權政策（[Start Guide 2.0](https://developerportal.garmin.com/sites/default/files/Garmin%20Developer%20Program_Start_Guide_2.0_0.pdf)）。push 是 Garmin 主動對註冊的網址送 HTTPS POST，資料就是本文裡的 JSON。

### 1.1 架構總覽

第 3 節的三個資料來源（A 至 C）在系統中的位置；A 的內部元件見第 2 節。虛線是備案，不實作。

```mermaid
flowchart LR
  W["Vivosmart 5"] -->|BLE| Phone["手機：Garmin Connect＋Labfront Companion"]
  Phone --> GC["Garmin Connect 雲端"]
  Phone --> LF["Labfront（研究流程不變）"]
  subgraph New["新增元件（A 已實作並部署到雪梨；B、C 備案未實作）"]
    Rx["A：receiver（API Gateway＋Lambda）"]
    Reg[("授權名冊（DynamoDB）")]
    DecA["A：Health API decoder（wearable-loader）"]
    DecB["B（備案）：Personal API 查詢與 decoder"]
    DecC["C（備案）：Labfront CSV decoder"]
    Write["共用寫入層：wearable_* schema、替換交易、歸屬"]
  end
  GC -->|"A：Health API push（參與者）"| Rx
  Rx <-->|"授權過濾、期間變更"| Reg
  Rx -->|"S3 raw/garmin/"| DecA
  GC -.->|"B：依日期查詢（只限本人帳號）"| DecB
  LF -.->|"C：手動匯出 ZIP"| DecC
  DecA --> Write
  DecB -.-> Write
  DecC -.-> Write
  Reg -->|"同步授權期間"| Write
  Write -->|"wearable_*"| TS[("TimescaleDB（既有實例）")]
```

## 2. 參與者收集：Garmin Health API（push）到 AWS

```mermaid
flowchart LR
  User["參與者瀏覽器"] -->|"OAuth 同意，輸入登錄碼"| APIGW["API Gateway HTTP API"]
  GC["Garmin Connect 雲端"] -->|"HTTPS push：summary 與授權變更通知"| APIGW
  APIGW --> Consent["OAuth 同意頁與 callback"]
  Consent -->|"建立授權期間"| Reg
  Consent -->|"token"| SM["Secrets Manager"]
  APIGW --> Rx["Lambda receiver"]
  Rx -->|"查詢與更新期間"| Reg[("DynamoDB 授權名冊 wearable_link")]
  Rx -->|"只寫已授權記錄，PutObject 成功才回 200"| S3[("S3 raw/garmin/，30 天到期")]
  S3 --> Loader["wearable-loader（ECS 排程任務）"]
  Reg -->|"每次執行同步"| Loader
  Loader -->|"替換交易"| TS[("TimescaleDB：wearable_* 表")]
```

穿戴資料與 Pi 遙測共用同一個 TimescaleDB 實例，但入口、資料表與去重規則都分開。授權名冊放在 receiver 同一個堆疊的 DynamoDB 表，不放控制庫：控制庫在 C5 的 RDS 上，而 receiver 要能在 C5 之前上線（見[範圍與時程](#4-範圍與時程)）。

### 2.1 入口不能沿用既有 ALB

既有 listener 開在 8443 與 8444，憑證由專案 CA 簽發（[`deploy/aws/alb.tf`](../../track-a/cloud/deploy/aws/alb.tf)）。Health API 文件寫明只接受標準連接埠的 HTTPS，所以用 API Gateway HTTP API：自帶 AWS 的公開憑證，不需要自己買網域。Garmin 對新網域會做 24 至 48 小時的安全審查。同一個 API Gateway 也收解除註冊與權限變更通知（2.7）。

### 2.2 收件確認：先過濾未授權記錄，回 `200` 代表已授權的記錄已存下

與 Pi 遙測的收據是同一個原則（[交付確認與失敗](system-design.md#交付確認與失敗)）。Garmin 等 30 秒，回應不是 200 就每小時重送一次，最多 7 天（[Health API §4](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=5)）。

驗證來源只能證明送件者是 Garmin，不能證明研究授權。會推到這裡的 `userId` 都在 Garmin 端同意過分享給本應用，但 Starter 要求公開網站，任何人都能走完同意頁，參與者也可能已經退出。所以 receiver 在寫 S3 之前逐筆比對授權名冊（2.7）：記錄的量測區間 `[startTimeInSeconds, startTimeInSeconds + durationInSeconds)` 與該 `userId` 某段授權期間重疊才保留。手動量測的 pulse ox（`onDemand`，duration 為 0）的讀數在 `startTimeInSeconds` 之後的 offset，所以以讀數的時間為區間；空的授權期間（同一秒註冊又解除）不授權任何量測。名冊的快取只用在允許：被快取判定未授權的記錄，丟棄前會再讀一次名冊，因為 200 之後 Garmin 不會重送。Garmin 文件要求回應前不做處理，以免逾時；這裡只取出 `userId` 與時間欄位，是毫秒級的工作，完整解析仍放在 loader。

保留的記錄依使用者分開寫入 `raw/garmin/user=<userId>/<summary_type>/<收件時間>-<uuid>.json`，每筆記錄的 JSON 原樣保留；物件 metadata 記收件時間、原始本文的 SHA-256，以及保留與丟棄的筆數。按使用者分前綴，退出時才能整批刪除。日誌只記筆數、summary 類型與記錄 digest，不記本文；回 `503` 時也記下各記錄的 digest，供 2.4 的衝突複核。

| 情況 | 回應 | 理由 |
|---|---|---|
| 來源 IP 不在 Garmin 公布的網段，或 URL 路徑的秘密 token 不符 | `403` | Health API 2.1 文件裡沒看到簽章欄位，驗證來源只能靠 IP 網段加路徑 token。 |
| 本文超過大小上限 | `413` 並告警 | 上限取平台能收的最大值（Lambda 同步呼叫的請求上限 6 MB），不另設較小的值。Garmin 會重送 7 天且每次都會被擋，期滿資料就遺失，所以一發生就要處理。 |
| 本文不是可解析的 JSON | `400` 並告警 | 確認不了歸屬就不保存。Garmin 重送的 7 天是修正 receiver 的時間。 |
| 授權名冊讀取失敗，且快取已過期 | `503` | 不放寬授權。快取做法比照 [Ingest 的授權快取](cloud-design.md#3-裝置身分與註冊)。 |
| 全部記錄都未授權 | `200`，不寫 S3 | 回非 200 會讓 Garmin 連續重送 7 天。只記丟棄筆數。 |
| 記錄的 summary 類型不在收集清單之內：Health API（[§4.1](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=6)）的 15 種 `dailies`、`epochs`、`sleeps`、`bodyComps`、`stressDetails`、`userMetrics`、`pulseox`、`allDayRespiration`、`healthSnapshot`、`hrv`、`bloodPressures`、`skinTemp`、`nutrition`、`hydration`、`breathingVariations`，加 Activity API（[§4.1](https://developerportal.garmin.com/sites/default/files/Activity_API%202.1.pdf)）的 `activities`、`activityDetails`、`manuallyUpdatedActivities`、`moveIQActivities`。不收 `activityFiles`：它只是 24 小時內只能下載一次的網址，明細已含 GPS 軌跡與全部感測資料 | `200`，不寫 S3 | 不收政策沒列的資料；回非 200 只會讓 Garmin 重送。只記丟棄筆數。 |
| 已授權記錄的 `PutObject` 全部成功 | `200` | 已授權的資料已持久存下，最終可查。 |
| 任一 `PutObject` 失敗 | `503` | 讓 Garmin 依每小時一次重送。已寫入的物件在重送時會再寫一份，由 2.4 的規則 1 吸收。 |

### 2.3 資料模型：不放進 `telemetry_point`

手機每同步一次，同一筆 summary（同類型、同 `startTimeInSeconds`）就會帶著相同或更長的 `durationInSeconds` 再送一次，文件要求用新的蓋掉舊的（[Health API §5.1](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=7)）。Pi 遙測的規則剛好相反：同一個鍵內容不同就回 `409`（[資料模型](cloud-design.md#5-資料模型)）。兩者不能共用表，所以另建：

| 表 | 形狀與鍵 |
|---|---|
| `wearable_summary` | 每筆 Garmin 記錄一列，保存目前採用的原始 JSON、`durationInSeconds`、記錄 digest 與收件時間。鍵 `(source, source_user_id, summary_type, start_time, variant)`（共用寫入層照多來源設計，所以是 `source` 加來源的使用者 ID，不是 `garmin_user_id`）：epochs 的 `variant` 是 `activityType`，pulseox 依 `onDemand` 是 `on_demand` 或 `all_day`，activities 與 activityDetails 是 `deviceName`（同時戴兩支裝置會各開始一筆活動），其他類型為空字串。 |
| `wearable_sample` | Hypertable。唯一鍵 `(source, source_user_id, metric_id, sample_at)`（Timescale 的唯一索引須含分區時間欄），另記來源 summary 的鍵，供 2.4 的替換交易刪除舊樣本，和區間值的長度 `span_s`（瞬時值為 0）。 |
| `wearable_conflict` | 2.4 規則 4 的衝突紀錄：鍵、兩版的 digest 與收件時間。 |
| `wearable_link` | loader 每次執行時從授權名冊同步的副本，查詢時以量測時間 join（2.7）。視圖 `wearable_sample_attributed`、`wearable_sleep_effective` 與 `wearable_summary_attributed`（只含 dailies、moveIQActivities、userMetrics）做這個 join；`wearable_summary_status`、`wearable_loader_status`、`wearable_conflict_review` 是不含使用者識別的狀態視圖（010）。 |
| `wearable_loaded_object` | loader 已讀完的 S3 物件鍵；每次執行只讀新的物件，`--reload` 才重讀（更正授權期間之後）。 |

`variant` 的理由：

- 同一個 15 分鐘 epoch 內，每種活動類型各有一筆記錄，duration 都是 900 秒（[Health API §6.2](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=14)）。只用開始時間當鍵，走路和跑步的記錄會互相覆蓋，步數只剩最後寫入的一筆。
- Pulse Ox 的全天監測與手動量測各產生一筆 summary（[Health API §6.7](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=27)），兩者的樣本也分成不同指標，避免落在同一分鐘時互相覆蓋。

各指標的來源與解析度：

| 指標 | 來源欄位 | 解析度 |
|---|---|---|
| `hr_bpm` | dailies `timeOffsetHeartRateSamples` | 15 秒 |
| `rhr_bpm` | dailies `restingHeartRateInBeatsPerMinute` | 每日（`calendarDate`） |
| `steps_day` | dailies `steps` | 每日（區間值，與 `rhr_bpm` 一樣整段落在同一期間才歸屬，2.7） |
| `stress_level`、`body_battery` | stressDetails `timeOffsetStressLevelValues`、`timeOffsetBodyBatteryValues` | 3 分鐘 |
| `spo2_pct` | pulseox（`onDemand=false`）`timeOffsetSpo2Values` | 1 分鐘；Vivosmart 5 只在睡眠期間量測，最多 4 小時（[手冊](https://www8.garmin.com/manuals/webhelp/GUID-8674F17E-62B2-48DE-927A-251611664658/EN-US/GUID-2D260316-233D-4164-B937-13C7FFEC178F.html)） |
| `spo2_spot_pct` | pulseox（`onDemand=true`）`timeOffsetSpo2Values` | 每次手動量測 |
| `resp_bpm` | allDayRespiration `timeOffsetEpochToBreaths` | 依 epoch |
| `steps` | epochs：同一 `startTimeInSeconds` 各 `activityType` 的 `steps` 加總 | 15 分鐘 |

`hrv_rmssd_ms` 來自 hrv 的 `hrvValues`（每個偏移一個值，5 分鐘）。其餘的類型（sleeps、bodyComps、userMetrics、healthSnapshot、bloodPressures、skinTemp、nutrition、hydration、breathingVariations，以及 activities、activityDetails、manuallyUpdatedActivities、moveIQActivities）整筆存在 `wearable_summary.record`、不展開成樣本，要看欄位用 JSONB 查詢。這些記錄不一定有 `startTimeInSeconds`，鍵的 `start_time` 與授權比對的時間取自它們有的欄位：

- `activityDetails`：`startTimeInSeconds`、`durationInSeconds` 和 `deviceName` 在記錄的 `summary` 物件裡（Activity API §6.3 的範例回應），頂層只有 `userId`、`summaryId`、`activityId`、`samples` 和 `laps`。沒有 `summary` 物件時照一般記錄讀頂層，因為同一節的欄位表把這些欄位列在頂層。
- `bodyComps`、`bloodPressures`：`measurementTimeInSeconds`，是一個瞬間。
- `breathingVariations`：`readings` 裡最早的開始到最晚的結束。
- `userMetrics`、`nutrition`、`hydration`：只有 `calendarDate`。日期是裝置的當地日期，UTC 偏移（UTC-12 到 UTC+14）收件時未知，所以鍵取該日 UTC 午夜，授權比對則視為這個日期在地球上任何地方可能進行的整段時間（UTC 午夜前 14 小時到次日午夜後 12 小時）；只要與授權期間有重疊就保留，寧可多收也不漏收，同日的記錄整筆保留，與「記錄整筆保留」的限制一致。

`steps` 只加總 duration 等於該 epoch 最大 duration 的各活動記錄。§6.2 規定同一 epoch 各活動的 `activeTimeInSeconds` 加總等於 duration；不相等代表記錄還沒到齊，或多裝置合併後留下了舊的活動類型。這時該 epoch 的 `steps` 標 `quality=invalid`、`error_code=EPOCH_INCOMPLETE`，不進平均與加總。`[INFERENCE]` 文件沒寫同一 epoch 的各活動記錄是否一定在同一次 push 送達；若實測確認是，改以 `(garmin_user_id, start_time)` 整組替換。

### 2.4 更新與重送的判定

重送可能讓較舊的版本晚到：某次 push 回 `503`，下一次的完整版成功，一小時後舊版重送成功。loader 依收件時間處理 S3 物件，但正確性不依賴處理順序。同一個鍵的新記錄與目前採用的記錄比較：

1. 記錄 digest 相同：重複送達，略過。
2. duration 較短：§5.1 寫明更新的 duration 只會相同或更長，所以這是舊版晚到，拒絕並計數。
3. duration 較長：採用。
4. duration 相同、內容不同：可能是 Garmin 的修正（§5.1 的多裝置例子兩筆都是 900 秒），也可能是舊版重送；記錄裡沒有版本或更新時間可以分辨。採用收件時間較晚的一筆，符合 §5.1「最新的優先」；同時寫入 `wearable_conflict` 並告警，複核時用 receiver 回 `503` 時記下的 digest 認出舊版重送。

最新優先的類型：`userMetrics`、`nutrition`、`hydration` 只有日期、`bodyComps`、`bloodPressures` 只有一個瞬間，duration 都是 0，重算或手動更正後以同一個鍵再送，內容不同是正常的更新，不是衝突；`manuallyUpdatedActivities` 是使用者在 Connect 編輯的活動，可能變短；`breathingVariations` 的讀數會被修訂。這幾種和睡眠一樣只比收件時間：較新的採用，較舊的晚到版本拒絕，不寫 `wearable_conflict`、不告警。

睡眠例外：使用者可以手動改睡眠起訖（`validation` 為 `MANUAL` 或 `AUTO_MANUAL`），開始時間可能改變、duration 可能變短（[Health API §6.3](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=16)），所以不套用規則 2。同一 `calendarDate` 有多筆睡眠時以手動版本為準，其餘取收件時間最晚的一筆。實作上，同一個鍵的睡眠記錄只比收件時間（較舊的晚到版本拒絕），睡眠整筆存在 `wearable_summary`、不展開成樣本；一晚多筆的取捨由視圖 `wearable_sleep_effective` 在查詢時決定。

採用一筆記錄時，在同一個交易內更新 `wearable_summary`、刪除該記錄衍生的舊樣本、寫入新樣本；epochs 另重算該 epoch 的 `steps`。只靠 `ON CONFLICT DO UPDATE` 不夠：新版裡消失的 offset（例如多裝置合併後）會留著舊值。

### 2.5 品質標記沿用現有規則

- 壓力值 `-1` 到 `-5` 是狀態碼（`-1` OFF_WRIST、`-2` LARGE_MOTION 等，見 [Health API §6.5](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=23)）。存成 `quality=invalid` 並附 `error_code`，不進平均。
- 心率 map 裡缺的 offset，依 [Health API §6.1](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=9) 的定義是「沒有資料」，原因未知：可能沒戴錶、光學訊號不足，或裝置沒有記錄。不補零，圖上不連線，這與[缺測不能當成零](../shared.md#研究資料與隱私)一致；也不標成沒戴錶。只有同時段的壓力狀態碼是 OFF_WRIST 時，才註明「可能未配戴」，並寫出依據。

### 2.6 另立時間基準

Garmin 給的是裝置量測時間（UTC 秒數），和 UNO 的 `edge_received` 意義不同（[樣本、事件與時間](system-design.md#樣本事件與時間)）。

- `wearable_sample` 的時間基準固定為 `device_measured`，不和環境資料放進同一個時間桶彙總；與環境資料對齊時用 UTC 時間窗。
- `startTimeOffsetInSeconds` 是手錶的顯示時間差，不是時區。以「日」為單位的資料用 `calendarDate`，符合 [Track B 規格](../track-b/spec.md)的在地日界規則。

### 2.7 身分、授權與保存

**授權名冊。** DynamoDB 表 `wearable_link` 每段期間一筆：`(source, source_user_id, participant_id, deployment_id, valid_from, valid_to)`，另記期間結束的原因。起訖的做法比照 [`assignment`](cloud-design.md#3-裝置身分與註冊)：換派是結束舊期間、建立新期間，不改寫舊期間；同一 `source_user_id` 的期間不重疊，由條件寫入保證：每個使用者另有一筆 `guard` 記版本與最後套用的權限變更時間，每次改期間都是一個帶版本條件的交易，輸的一方重讀再判斷（`telehealth_cloud/garmin_registry.py`）。`source` 區分 Health API、Personal API、Labfront 等來源，各來源的 ID 不互相推斷（第 3 節）。同意頁要求輸入研究團隊發給參與者的登錄碼，OAuth callback 據此建立期間；沒有有效登錄碼的授權，立即呼叫 `DELETE /user/registration` 解除。

**歸屬依量測時間。** 一支錶在中午換派時，換派後才同步的 summary 會同時含兩段期間的量測。

- 瞬時樣本（心率、壓力、SpO2）依 `sample_at` 歸到當時有效的期間。
- 有區間的值（epoch 步數、dailies 的步數與 RHR）只有整段 `[startTimeInSeconds, startTimeInSeconds + durationInSeconds)` 落在同一個期間內才歸屬；跨兩段的標為不歸屬，不進任何一方的分析。
- 查詢時才 join `wearable_link`，所以修正期間或退出後不必重寫樣本。

**Garmin 端的權限變更與解除註冊。** 使用者可以在 Garmin Connect 關閉資料分享；此時 token 仍然有效，但不再分享資料（[OAuth2 PKCE §9](https://developerportal.garmin.com/sites/default/files/OAuth2PKCE%202.0.pdf#page=6)）。使用者中斷連結時，Garmin 送解除註冊通知（[§7](https://developerportal.garmin.com/sites/default/files/OAuth2PKCE%202.0.pdf#page=5)）。

- `userPermissionsChange` 缺 `HEALTH_EXPORT`：以 `changeTimeInSeconds` 結束該使用者目前的期間；恢復時建立新期間，但只恢復因關閉分享而結束的期間，解除註冊或退出研究結束的不恢復。通知可能亂序，所以以各自的 `changeTimeInSeconds` 取最後一筆，不晚於已套用者的忽略；名冊沒有的使用者不建立任何項目。
- `deregistrations`：以收件時間結束期間，並刪除 Secrets Manager 裡的 token。
- 通知與資料分開送達，順序不保證，所以 receiver 與 loader 都以量測時間比對期間，不看收件順序。loader 每次執行都重新同步名冊；已在 S3 排隊、量測時間落在期間之外的記錄不入庫。

**研究端退出。** 參與者向研究團隊退出時，結束其期間，並依 [OAuth2 PKCE §6](https://developerportal.garmin.com/sites/default/files/OAuth2PKCE%202.0.pdf#page=5) 呼叫 `DELETE /user/registration`。退出前的資料依同意書處理；同意書未載明時，刪除該參與者的 S3 前綴與 `wearable_*` 列。只關閉 Garmin 分享不等於退出研究，只停止之後的收集。`telehealth-cloud wearable withdraw` 要求明確選 `--delete-data` 或 `--keep-data`，並先撤銷該參與者未用的登錄碼（撤銷後新授權無法開始，撤銷前完成的授權，之後讀名冊時看得到；若先處理期間再撤銷，參與者可在中間用未撤銷的碼再授權）。刪除資料時先在名冊把該使用者標為 purged（之後 receiver 與 loader 不再接受、載入他的任何記錄，包括量測時間落在已結束期間內的晚到資料，否則刪掉的資料會被補回來），等 receiver 的快取過期與進行中的請求結束（120 秒：快取最長 90 秒，加 Lambda 逾時 25 秒；`auth_cache_ttl_s` 因此不得超過 90）再刪 S3 前綴與資料庫列；S3 回報有物件刪不掉就整個指令失敗，可以重跑。同一個 Garmin 帳號若也有別的參與者的期間，只結束並解除註冊這位參與者自己的開放期間，資料不動，列在輸出中由人決定。解除註冊與退出是終局：之後的「分享已開啟」通知不會恢復期間，只有新的登錄碼授權會。

**保存期限。** [共同規格](../shared.md#研究資料與隱私)沒有訂保存期限，穿戴資料依下列期限；授權文件另有規定時從其規定。

- `raw/garmin/` 的物件以 S3 生命週期規則在寫入 30 天後刪除，涵蓋 Garmin 7 天的重送期與 loader 重跑。
- 真實參與者的 `wearable_*` 列與原始物件，在期末報告繳交（12/30）後 30 天內刪除。
- 未授權的記錄不寫 S3（2.2），沒有需要清理的原始物件。

**其他。**

- Garmin 的 `userId` 是不透明的 ID，不存姓名或 email。
- OAuth2 PKCE 的 token 放在 Secrets Manager；refresh token 三個月到期，要在期限前換新（[OAuth2 PKCE §3](https://developerportal.garmin.com/sites/default/files/OAuth2PKCE%202.0.pdf#page=4)）。
- S3 加密並阻擋公開存取。
- 記錄整筆保留：量測區間與期間重疊的記錄，連同期間之外的偏移量（例如授權前同一天的心率），原樣存在 S3 與 `wearable_summary.record`。分析只讀 `wearable_sample_attributed` 與 `wearable_sleep_effective`，不直接讀基底表；要讓期間之外的內容不留下，只有 `withdraw --delete-data`。
- Garmin 自己的 `DELETE /user/registration` 也會產生解除註冊通知，通知不帶時間。callback 因為缺權限或登錄碼被用掉而解除註冊後，若參與者在通知送達前就重新授權成功（receiver 當時回 `503` 才會拖到），新的期間會被這則舊通知結束。窗口很窄；receiver 回 `503` 有警報，期間被結束後要重新授權。
- 公開入口沒有依來源網段擋掉的方法：HTTP API 沒有 resource policy，也不能掛 WAF，網段與路徑 token 的檢查在函式裡，所以有人持續灌 push 路由會用掉它的限流額度，Garmin 的 push 因此得到 `429` 並依每小時重送。要改善得換成 REST API 或在前面放 CloudFront 加 WAF，這一版不做。
- 公開展示只用合成情境或匿名摘要，不提交可回推身分的原始資料。

### 2.8 費用

一個人每天只有幾十次 push，API Gateway、Lambda、S3 與 DynamoDB（隨用隨付）合計估計每月不到 US$1；Secrets Manager 每個 token 每月約 US$0.40，隨參與者人數增加（依用量與牌價估算，沒有實際試算）。loader 用 EventBridge Scheduler 在既有的 ECS cluster 起一次性任務，沒有常駐費用。

## 3. 其他資料來源：B、C 是備案

**只實作 A。** B、C 的調查與實測留在這裡當備案，不實作，也不排進時程。共用寫入層仍照多來源設計（`source` 欄位、各來源各自的 decoder），之後要啟用備案時不必改 schema。啟用的時機：

- **B**：A 的 push 一直收不到資料，或展示前來不及累積資料，需要用自己的帳號補單一帳號展示。
- **C**：需要只有 Labfront Companion 才有的 BBI 或高頻資料。

各來源的格式與身分都不同，不能把 `raw/<source>/` 當成唯一的介面、讓同一支 loader 照單全收。每個來源各有 decoder 與 ID 對應；共用的只有寫入層：`wearable_*` schema、2.4 的替換交易與 2.7 的歸屬規則。

| 來源 | 取得方式與格式 | 身分 | 用途與限制 |
|---|---|---|---|
| **A. Health API push（參與者）** | 第 2 節；Health API JSON | Garmin `userId`，經授權名冊對應 | 審核時間未知，沒有歷史資料。 |
| **B. [Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)（單一帳號）** | EventBridge 排程或手動依日期查詢；Garmin Connect 服務的 JSON，欄位與 Health API 不同 | 只有產生 API key 的帳號本人 | Garmin 寫明只供個人讀取自己的資料，不用來服務多位使用者，所以不能收參與者資料。key 可設 30 天到一年到期，access token 效期 24 小時。[官方 client](https://github.com/garmin/connect-personal-api-python) 的 wrapper 只是 Swagger 的子集，以下依 Swagger（2026-12-12 讀取，共 28 個 GET endpoint）核對。日內序列：心率（`dailyHeartRate`，`heartRateValues` 為時間戳加 bpm，單日查詢）、SpO2（`spO2SingleValues`）、Body Battery（`bodyBatteryValuesArray`，區間最多 31 天）、睡眠 HRV（`hrvReadings`）。只有每日彙總：壓力（平均、最大值、各等級占比，最多 28 天）、呼吸（平均、最大、最小、最新值）、步數（`totalSteps`，最多 28 天）。Swagger 沒有呼吸 endpoint，也沒有壓力與步數的日內序列，所以 2.3 的 `stress_level`、`resp_bpm` 與 15 分鐘 `steps` 在 B 只能存成每日值。取樣間隔與可回溯範圍 Swagger 沒寫，實測結果見表後。 |
| **C. Labfront 手動匯出 ZIP** | 手動匯出；每個 participant 一個資料夾，CSV 前段有 metadata，依 `Header Length` 解析（[Track B 規格](../track-b/spec.md#資料目錄與串接限制)） | Labfront 的 participant ID；與 Garmin `userId` 的對應要另經授權建立，不從資料夾名稱推斷 | 只有 Companion 才有的 BBI 與高頻資料；不是自動化。 |

**B 的實測（2026-12-12，用自己的 key 與 Vivosmart 5，只讀不寫）：**

- 取得 token 成功，效期 24 小時；scope 為 `PERSONAL_API_WELLNESS_READ` 等唯讀範圍。
- 心率每 2 分鐘一筆（201 筆中 198 個間隔是 120 秒），與 A 的 15 秒不同。沒有資料的時段是 `null` 或整段缺列（兩次 32 分鐘缺口），不是 0，缺測規則比照 2.5。
- Body Battery 預設只回每段的最高與最低，`chunks=480` 才得到 3 分鐘序列，且每個時間戳有最高、最低兩列，要依時間戳去重；`chunks=1000` 沒有更多資料。
- 區間上限與 Swagger 一致：steps、stress 28 天可、29 天回 `400`；body battery 31 天可、32 天回 `400`。
- 偶發 `500`：三個回 `500` 的請求（12-10 的 SpO2 與 HRV、12-09 的睡眠）各重試三次都成功，所以 B 的查詢必須重試，不能把 `500` 當成沒有資料。
- 資料在手機同步後才出現：最後一筆比查詢時間晚 3 至 5 分鐘，相隔 2.5 分鐘再查仍是同一筆。
- 這個帳號只有 2026-12-11 起的資料（365 天的 `dailysummaries` 只回 2 筆），所以可回溯範圍與舊資料的保留期限沒有測到。
- SpO2、睡眠、HRV 目前沒有資料，間隔未驗證。SpO2 因耗電不開，不列入驗證。依[手冊](https://www8.garmin.com/manuals/webhelp/GUID-8674F17E-62B2-48DE-927A-251611664658/EN-US/GUID-2D260316-233D-4164-B937-13C7FFEC178F.html)，Vivosmart 5 沒有全天 SpO2，只有手動量測與睡眠期間（最多 4 小時）；睡眠 SpO2 要在錶上開 Pulse Ox > During Sleep，並把這支錶設為 Garmin Connect 帳號的偏好活動追蹤器。

非官方的 [`garminconnect`](https://github.com/cyberjunky/python-garminconnect) 輪詢不再列為選項：B 涵蓋同樣的單一帳號需求，又沒有違反使用條款、冒用 App client ID、MFA 與 `garth` 停止維護的風險。

就算之後啟用備案，B 或 C 匯入成功也只證明共用寫入層可用。A 的 receiver、授權過濾、Health API JSON 解析與 2.4 的規則，要用真實授權帳號的 push 驗證，可以先用自己的 Garmin 帳號授權。

## 4. 範圍與時程

| 風險 | 說明 |
|---|---|
| 超出本期規格 | 已解決：穿戴資料已納入 12/16 鎖定的實作標的，[Track A 規格](spec.md#驗收與限制)已加上對應的驗收項目。 |
| 鎖定期限 | 實作標的 12/16 12:00 鎖定，M2 是 12/15 晚上（[里程碑](roadmap.md#里程碑)）。要列入交付，就要在 12/16 中午前寫進題目，而且不能佔用 M2 的時間。 |
| 審核時間未知 | Starter Access 要有公開網站與隱私權政策頁，Garmin 沒有寫審核要多久；新網域另有 24 至 48 小時的安全審查。 |
| 沒有歷史資料 | A 只收得到完成 OAuth 授權之後同步的資料，回補歷史要 Enterprise 等級。展示要用的資料，只能從授權後開始累積；真的來不及時才啟用備案 B（依日期查詢，不受此限，但自己的帳號只有 2026-12-11 起的資料）。 |
| 授權不等於開始收資料 | 參與者授權時 receiver 必須已上線並登記 endpoint；否則只能靠 Garmin 重送，最多 7 天，退避間隔還會拉長恢復時間（[Health API §3](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf#page=5)）。加上新網域的安全審查，要在 12/17 授權、展示時有一週資料，receiver 最晚 12/15 上線，且不能佔用 M2 的時間。receiver 堆疊（API Gateway、Lambda、S3、DynamoDB）與 C5 分開部署，不等 [C5 的 12/20 至 12/22](roadmap.md#雲端交付與-pi-端平行)；loader 可以等 C5，或先對本機 compose 執行，S3 保留 30 天，晚入庫不會掉資料。 |
| receiver 來不及上線 | 在 endpoint 設定工具開 On Hold：通知排隊保留 7 天後丟棄，關閉後依序送出（同上 §3）。前提是該 summary 類型已啟用並登記網址。12/17 開始排隊，就要在 12/23 前接上 receiver。 |
| 展示沒有外網 | [Roadmap](roadmap.md#雲端交付與-pi-端平行)寫明展示不依賴現場外網，A 需要網路，所以展示時用預錄影片或事先入庫的資料。 |
| 新增元件 | 已實作，receiver 堆疊與 C5 的 loader 排程已部署（2026-12-12，雪梨）。同一個 API Gateway 上的同意頁與 callback（`/garmin/connect`、`/garmin/callback`）、push receiver（`/garmin/push/{token}`）、授權名冊與 OAuth（Lambda，打包 `telehealth_cloud/garmin_*.py`），loader、解碼、替換交易與 migration `005`（`wearable_*.py`），操作指令 `telehealth-cloud wearable`。receiver 堆疊在 `deploy/garmin`；loader 的排程任務在 C5 的 `deploy/aws/wearable.tf`（設 `garmin` 變數才建立），因為它要 C5 的叢集、映像與資料庫。 |

## 5. 下一步與驗證紀錄

1. 要收他人的資料：先通過倫理審查，取得研究授權與同意書（含退出時的資料處理）；手機加配 Garmin Connect。目前只有兩位組員以自己的帳號授權，沒有招募參與者。
2. 部署到新環境時，先部署 receiver 堆疊、填入 secrets 並登記 endpoint（[`deploy/garmin`](../../track-a/cloud/deploy/garmin/README.md)），再請參與者授權。receiver、loader 與遙測庫都在雪梨；[隱私權政策](privacy-policy.md)寫「資料在澳洲（雪梨）處理與保存」，部署前確認公開的政策頁是這個版本。
3. 對真實 Garmin 的驗證。2026-12-12 已確認：token 請求用表單參數的 client ID 與 secret 可行；push 的網址保留路徑 token，Garmin 的來源通過網段檢查（授權後約 5 秒收到 `userPermissionsChange`）。第一次授權時 Garmin 回 `403`，同一個帳號重試後成功。Garmin 文件把 403 定義為「User Access Token 未知」，`[INFERENCE]` 是剛發出的 token 在 Wellness API 還查不到，所以 callback 對 `user/id` 與 `user/permissions` 遇到 403 最多重試三次（等 1、2、4 秒）；授權碼交換不重試，因為授權碼只能用一次。日誌現在會記下失敗的呼叫。資料 push：receiver 寫入 S3 成功，四個物件用 loader 的 `window` 與 `decode` 解碼無誤（dailies 3,398 個樣本，stressDetails 614 個，其中 58 個是 Garmin 的狀態碼而不是壓力值）；dailies 是從當天午夜到同步時的整天記錄，所以含授權之前的偏移量（2.7 的「整筆保留」）。入庫：先在本機 compose 對真實 push 跑 loader（4 個物件、4,017 個樣本，重跑與 `--reload` 不產生重複列或衝突），並用暫時改名冊的方式驗證視圖歸屬：期間起點是 `>=`、終點不含，跨出期間的整天區間值不歸屬、換派時不重複計入；再在雪梨的 C5 上手動跑 `wearable load`，8 個物件全部入庫，沒有未授權、拒收或讀不了的物件。每小時的 `load` 排程已自動執行：08:52、09:52、10:52（UTC）三次分別載入前一小時新進的物件（4、0、4 個），同樣沒有未授權、拒收或讀不了的物件；每日的 `refresh-tokens` 排程還沒在排程觸發下跑成功，12/13 約 07:52 UTC 首次觸發（[`deploy/aws`](../../track-a/cloud/deploy/aws/README.md#已在-aws-上驗證)）。尚未驗證：拒絕授權時導回的參數、同一 epoch 的各活動記錄是否在同一次 push 送達（2.3，目前只收到一筆 240 秒的 epoch）。睡眠資料之後也已入庫，經 `wearable_sleep_effective` 顯示在 Grafana。SpO2 因耗電不開（[第 3 節](#3-其他資料來源bc-是備案)的 B 實測記錄），不列入驗證。
4. 穿戴資料已納入 12/16 鎖定的實作標的，兩位組員 2026-12-12 至 12-24 的資料已入庫。

## 參考

- Labfront：[Developer Access](https://help.labfront.com/developer-access)、[Garmin 與 Labfront 雙 App 設定](https://help.labfront.com/participant-onboarding-garmin-and-labfront)
- Garmin：[Developer Program Start Guide 2.0](https://developerportal.garmin.com/sites/default/files/Garmin%20Developer%20Program_Start_Guide_2.0_0.pdf)、[Health API 2.1](https://developerportal.garmin.com/sites/default/files/Health_API_2.1.pdf)、[OAuth2 PKCE 規格](https://developerportal.garmin.com/sites/default/files/OAuth2PKCE%202.0.pdf)
- Garmin Personal API：[FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)、[官方 Python client](https://github.com/garmin/connect-personal-api-python)
- 非官方客戶端（不採用）：[python-garminconnect](https://github.com/cyberjunky/python-garminconnect)
