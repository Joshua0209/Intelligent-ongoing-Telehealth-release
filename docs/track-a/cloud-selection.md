# Track A 雲端供應商選擇與 Kubernetes 路徑

[系統設計總覽](system-design.md) · [雲端設計](cloud-design.md) · [Track A 規格](spec.md)

## 決策與範圍

- **雲端供應商：目前決定使用 AWS。** 這是本專題的實作方向，不是 AWS 在所有條件下都優於 Google Cloud 或 Azure 的結論。
- **部署順序：先完成可運作的服務，再視進度及剩餘時間遷至 Kubernetes。** 初期以 ECS on Fargate 執行，不需自行管理 Kubernetes；若最後有時間，以 Amazon EKS 作為 Kubernetes 候選。每個元件的開源備案列在[雲端設計的元件對照](cloud-design.md#2-元件對照)。ECS on Fargate 已於 2026-12-12 部署，EKS 與遷移沒有做。
- **雲端納入期末交付，Kubernetes 不納入。** 本機 PoC（M2）仍須先完成並獨立驗收；雲端依 [Roadmap](roadmap.md#雲端交付與-pi-端平行) 以 ECS on Fargate 簡易部署，C6 的規模壓測與 Kubernetes 留在期末後。下文不代表 10,000 台規模或任何可用性目標已獲驗證。
- **實際採用。** 雪梨區域的 ECS on Fargate、單可用區的 RDS 控制庫、EC2 上自管的 TimescaleDB、自架的 step-ca、CloudWatch 與自建映像的 Grafana，見 [AWS 部署](../../track-a/cloud/deploy/aws/README.md)。Tiger Cloud、AWS Private CA、RDS Proxy、Managed Prometheus 與 Managed Grafana 沒有採用。以下保留選擇時的比較。

比較基準是雲端設計的本期架構：mTLS 裝置入口與專案 CA、PostgreSQL＋TimescaleDB 遙測庫、獨立的 PostgreSQL 控制庫、物件儲存，以及升級路徑上有保留期的 log。紀錄、事件、去重與收據必須在同一個 PostgreSQL 交易提交；改變這項約束不是單純更換託管產品。

## 三大雲比較

各欄是可評估的產品，不表示所選區域、帳號、版本、價格及高可用設定均已確認。

| 項目 | AWS | Google Cloud | Azure |
|---|---|---|---|
| 容器服務 | ECS on Fargate | Cloud Run service；持續執行的背景程序用 worker pool | Azure Container Apps |
| Kubernetes | Amazon EKS | Google Kubernetes Engine（GKE） | Azure Kubernetes Service（AKS） |
| 裝置 mTLS 入口 | Application Load Balancer mTLS（trust store、CRL） | Application Load Balancer 搭配 Certificate Manager trust config | Application Gateway 的 mutual authentication |
| 託管私有 CA | AWS Private CA | Certificate Authority Service | 未列入本次比較，需另評估自管或第三方 CA |
| 控制庫 | RDS for PostgreSQL | Cloud SQL for PostgreSQL | Azure Database for PostgreSQL |
| TimescaleDB | Tiger Cloud 的 AWS 區域或 EC2 自管；RDS PostgreSQL 不應視為已支援所需 TimescaleDB 功能 | Cloud SQL 的擴充清單未列 TimescaleDB；需另評估託管或自管 | Tiger Cloud 的 Azure 區域或自管；Azure PostgreSQL 的擴充與版本須另行確認 |
| 有保留期的 log（升級路徑） | Kinesis Data Streams、Amazon MSK | Pub/Sub、Managed Service for Apache Kafka | Event Hubs（相容 Kafka 協定） |
| IoT 平台 | AWS IoT Core | Cloud IoT Core 已於 2023 年 8 月退役 | Azure IoT Hub |

參考：[AWS 容器選項](https://docs.aws.amazon.com/decision-guides/latest/decision-guides/choosing-aws-container-service.html)、[Cloud Run service 與 worker pool](https://docs.cloud.google.com/run/docs/overview/what-is-cloud-run)、[GKE](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/kubernetes-engine-overview)、[Azure 容器選項與 AKS](https://learn.microsoft.com/en-us/azure/container-apps/compare-options)、[ALB mutual TLS](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html)、[Cloud SQL 擴充](https://docs.cloud.google.com/sql/docs/postgres/extensions)、[Azure PostgreSQL 擴充](https://learn.microsoft.com/en-us/azure/postgresql/extensions/concepts-extensions-versions)。

### 選擇 AWS 的理由

沒有單一壓倒性的理由，是以下條件合起來讓 AWS 成為阻力最小的起點：

1. **TimescaleDB 有託管選項。** Tiger Cloud 在 AWS 有區域，可與應用同區部署；Google Cloud 上需自管。
2. **裝置身分全用託管元件。** ALB mTLS 加 AWS Private CA，不必自己架 CA 或 TLS 終端。
3. **升級路徑有託管 log。** Kinesis Data Streams 搭配 Amazon Data Firehose 可直接寫 S3 歸檔。
4. **保留 IoT 平台選項。** AWS IoT Core 雖不在本期資料路徑，日後需要時可註冊同一個專案 CA，沿用裝置憑證。
5. **有台北區域。** 但 Tiger Cloud 未列台灣區域，見[區域與資料位置](#區域與資料位置)。

若未來必須留在台灣、已有其他雲的環境與合約，或同規格報價與實測結果不同，應重新比較。

## IoT 平台評估

AWS IoT Core 提供裝置註冊、X.509 身分、MQTT／HTTPS 收件、規則引擎轉送（S3、Kinesis、SQS 等）、Device Shadow 與 Jobs；Device Shadow 與 Jobs 也有裝置端 HTTPS API。以 IoT 專題而言它是自然的候選，本期仍不放在資料路徑上：

| 需求 | 自建同步收件 | 經 AWS IoT Core 收件 |
|---|---|---|
| `accepted` 代表持久接收 | 資料庫提交後才回應。 | HTTPS publish 成功只代表 broker 收到；規則的 action 非同步執行，失敗時才觸發 error action。需另建可查的收據。 |
| 同鍵不同內容當場回 `409` | 在收件交易內判斷。 | 只有規則下游能判斷，Pi 無法同步得知。 |
| 在線語意（子裝置觀測時間、`STALE`、`UNKNOWN`） | 依共同契約實作。 | 連線生命週期事件只涵蓋 MQTT 連線；子裝置觀測仍要自建。 |
| 裝置管理（註冊、配置、OTA） | 控制庫加 heartbeat 回應的期望配置。 | 內建 registry、Shadow 與 Jobs。 |

**結論：本期自建資料面與控制面**（見[雲端設計](cloud-design.md#8-heartbeat期望配置與回補)）。若日後需要秒級下行指令、大量 OTA 或改用 MQTT，把專案 CA 註冊到 IoT Core（另做裝置憑證註冊或 just-in-time provisioning），先導入 Jobs 或 Shadow，資料面維持不變。IoT Core 按訊息、連線時間與 Shadow 操作計費，導入前以實際頻率估算。Azure IoT Hub 的取捨類似；Google Cloud 已無對應的託管服務。

**開源備案：** MQTT broker 可評估 EMQX 或 Eclipse Mosquitto；需要完整 IoT 平台（裝置管理、規則、儀表板）時可評估 ThingsBoard。換平台同樣不能省略上表對確認語意的要求。

參考：[Device Shadow REST API](https://docs.aws.amazon.com/iot/latest/developerguide/device-shadow-rest-api.html)、[Jobs 裝置端 HTTP API](https://docs.aws.amazon.com/iot/latest/developerguide/jobs-http-device-api.html)、[註冊自有 CA](https://docs.aws.amazon.com/iot/latest/developerguide/manage-your-CA-certs.html)、[規則 error action](https://docs.aws.amazon.com/iot/latest/developerguide/rule-error-handling.html)。

## AWS 上仍須決定的服務

這是部署前的比較，結果見[決策與範圍](#決策與範圍)。

| 項目 | 初步方向與待確認事項 |
|---|---|
| 遙測庫 | 維持 PostgreSQL＋TimescaleDB，比較 Tiger Cloud 與 EC2 自管。Tiger Cloud 的 HA replica 預設非同步，主庫失效時已接收的資料有遺失窗口；要讓單一可用區失效不遺失 `accepted` 資料，須選一個同步加一個非同步 replica 的配置，代價是寫入延遲與費用。另確認 hypertable、連續彙總、columnstore、備份與 PITR、資料位置及網路。自管還須負責升級、安全修補、備份和故障演練。 |
| 控制庫 | RDS for PostgreSQL Multi-AZ，前面加 RDS Proxy；與遙測庫分開配置故障切換、連線及容量，不得因遙測負載搶走 heartbeat 資源。 |
| 裝置入口 | ALB mTLS verify 模式，trust store 放專案 CA 憑證鏈，CA 支援時附 CRL。配對入口另開不要求用戶端憑證的負載平衡器或連接埠。 |
| 裝置 CA | AWS Private CA；模式依規模選，見下表。 |
| 日誌與監控 | CloudWatch Logs、Amazon Managed Service for Prometheus、Amazon Managed Grafana；確認日誌寫入與查詢費用、保留期與儲存位置。 |

AWS Private CA 的費用由每個 CA 的月費加簽發張數組成。短效模式的憑證效期最長 7 日，以剩一半效期時更新計算，每台每月約 8.6 張。以下依 2026 年 12 月的[官方價目](https://aws.amazon.com/private-ca/pricing/)估算，未含稅：

| 規模與憑證策略 | 月費估算 |
|---|---|
| 10 台，短效模式 | US$50＋約 86 張 × US$0.058 ≈ US$55 |
| 10,000 台，短效模式 | US$50＋約 85,700 張 × US$0.058 ≈ US$5,020 |
| 10,000 台，通用模式，1 年效期（每月約 833 張） | US$400＋833 張 × US$0.75 ≈ US$1,025 |
| 自管 CA（step-ca 等） | 只有運算與金鑰保護成本，但 CA 金鑰安全、可用性與稽核都要自行負責。 |

PoC 與小規模用短效模式；每個區域第一個 CA 有 30 日免 CA 月費的試用。擴大到千台以上前，比較通用模式長效期憑證加 CRL，以及自管 CA。CA 模式在建立時決定，換 CA 時 trust store 同時信任新舊 CA，裝置在下次更新時改拿新 CA 的憑證；裝置端流程不變。

### 可以改用 AWS 時間序列服務嗎？

[Amazon Timestream for InfluxDB](https://aws.amazon.com/timestream/) 是可評估的 AWS 託管時間序列服務，但不是 TimescaleDB，也不能直接沿用本案的 PostgreSQL 交易與查詢。若把紀錄放在 Timestream、收據放在 PostgreSQL，兩者無法在同一個交易提交；必須重新設計故障恢復、去重、收據及查詢，並重新驗證。AWS 已於 2025 年 6 月 20 日[關閉 Timestream for LiveAnalytics 的新客戶存取](https://docs.aws.amazon.com/timestream/latest/developerguide/AmazonTimestreamForLiveAnalytics-availability-change.html)；它與 Timestream for InfluxDB 是不同選項，新專案不能直接採用。

另一個候選是 RDS PostgreSQL 原生分區加自行維護的彙總。它能讓紀錄、去重與收據留在同一個 PostgreSQL 交易，但要自己做 chunk 管理、彙總、invalidation 與保留策略，並用相同負載測試。**不因選 AWS 就更換 TimescaleDB；最後採用 EC2 上自管的 TimescaleDB。**

## 區域與資料位置

**決定（2026-12-12）：部署在雪梨 `ap-southeast-2`。** 帳號所屬平台把 project 綁在雪梨，無法啟用台北；Garmin receiver 已在雪梨，C5 與它放同一區域，避免跨區域流量費用。線上系統只有兩位組員本人的手錶資料，兩人都已授權，沒有招募參與者，所以資料存放在澳洲而非台灣是接受的；之後若要招募參與者或需要資料留在台灣，須重新選區域，並同步修改[隱私權政策](privacy-policy.md)。下表是選區域時的比較，供重新評估時使用。

資料是否必須留在台灣尚未確認。選區域前須先盤點樣本、裝置識別、收據、歸檔、日誌、備份與第三方服務的儲存和處理位置，並依[共同規格](../shared.md#研究資料與隱私)處理授權與公開展示資料。

| 候選條件 | 目前可確認的資訊 | 尚須確認 |
|---|---|---|
| AWS 台北 `ap-east-2` | AWS 有台北區域。 | ECS、ALB mTLS、Private CA、RDS、Kinesis 等所需服務與配額是否都在該區可用；Tiger Cloud 公布的支援區域未列台灣，若資料不得離境，須自管 TimescaleDB 或另找符合要求的託管方案。 |
| 資料可放海外 | Tiger Cloud 的 AWS 清單列有東京 `ap-northeast-1`，可作同區評估候選。 | 資料跨境是否獲授權、帳號與服務配置是否可用、網路延遲、費用、備份位置及維運責任。這不是已選定的部署區域。 |
| 重新比較其他台灣區域 | Google Cloud 有台灣 `asia-east1`；Azure 區域清單將 Taiwan North 標示為預覽。 | 逐項確認訂閱資格、服務與跨可用區配置，以及 TimescaleDB 的實際位置與供應方式；不要只看雲端品牌是否有台灣區域。 |

依據：[AWS 台北區域](https://aws.amazon.com/tw/blogs/aws/now-open-aws-asia-pacific-taipei-region/)、[Tiger Cloud 支援區域](https://www.tigerdata.com/docs/get-started/supported-regions)、[Google Cloud 區域](https://docs.cloud.google.com/compute/docs/regions-zones)、[Azure 區域](https://learn.microsoft.com/en-us/azure/reliability/regions-list)。供應商清單會變動，採購前重新確認。

## 從 AWS 初版到 Kubernetes

ECS 是容器編排服務，Fargate 是執行容器的運算方式；EKS 是 AWS 託管的 Kubernetes 服務。相同容器映像可重用，但 ECS 的服務設定不能直接當成 Kubernetes 設定。EKS 仍有節點或運算資源、網路、存取權限、部署、升級及監控責任，也有[叢集與運算費用](https://aws.amazon.com/eks/pricing/)。使用 Kubernetes 不會自動消除 AWS 綁定或滿足高可用目標。

1. **先完成初版。** 以 ECS on Fargate 分開執行 Web、Query、Ingest、Device、Provisioning，以及歸檔、規則評估與回補比對等背景工作，各自保留入口、資源及連線預算。先確認所選區域和方案可用，完成端到端功能及故障測試。
2. **為遷移準備。** 使用可重現的容器映像；設定、憑證及連線資訊由部署環境提供，不依賴本機磁碟或 sticky session。裝置只認固定網域，裝置憑證由專案 CA 簽發、不綁定 ALB；服務解析用戶端憑證標頭的程式要能切換來源格式。明確設定健康檢查、資源限制、日誌、終止處理與獨立的 heartbeat 容量。這些也是初版的需求，不為了遷移而先引入 Kubernetes。
3. **有時間才建立 EKS 測試環境。** 以 Gateway API（例如 Envoy Gateway）終止 mTLS 並轉送憑證資訊，驗證 Deployment、Service、health probes、資源限制、權限及網路，讓應用安全連到既有資料庫、CA、物件儲存和監控。以測試資料與測試憑證先驗證，不直接切換真實裝置。
4. **逐步切換並保留回退。** Ingest 與 Device 是同步、無狀態的服務；切換時把固定網域的流量按權重移到新入口（DNS 權重或前置負載平衡器）。新入口必須信任同一個專案 CA，裝置不必換憑證。背景工作以 `SKIP LOCKED` 取工作時可新舊並行，否則先停舊的再啟新的。新舊版本和資料庫 schema 必須在切換與回退期間相容。
5. **驗收後才退役初版。** 比較切換前後的錯誤率、`accepted` 延遲、heartbeat 延遲與查詢延遲；在提交前及提交後、回應前中止 Ingest，確認不誤回 `accepted`、重送取得同一張收據且無重複紀錄。未達目標時回切 ECS，不以已建立 EKS 叢集視為遷移成功。

初次 Kubernetes 遷移只處理應用執行環境，預設保留既有的遙測庫、RDS、S3 與 CA，不同時搬移持久資料。若之後要改用 CloudNativePG、自管 CA 或 S3 相容儲存，須另訂備份、還原、切換、回退及資料一致性方案。

## 基礎設施與部署管理：Terraform 和 Helm

Terraform 與 Helm 管理的層次不同，不必二選一。**開始部署 AWS 時建議使用 Terraform；確定要遷移 Kubernetes 後，再視部署複雜度決定是否使用 Helm。** 兩者均不是本期 UNO＋Pi 本機 PoC 的前提。

| 工具 | 用途 | 本案建議的責任 |
|---|---|---|
| Terraform | 以可版本控制的設定描述和管理雲端等基礎設施，套用前可用 `plan` 檢查變更。 | 初版可管理 VPC、subnet、security group、IAM、ALB 與 trust store、ECS 服務、Private CA、RDS、S3，以及採用時的 Kinesis。若採 EKS，也可管理叢集及所需 AWS 網路與權限。 |
| Helm | 用 chart 打包相關的 Kubernetes 資源及其設定，以便部署和更新。 | 若採 EKS，可管理 API、背景工作等應用的 Kubernetes 部署，或使用合適的監控套件 chart；部署需要 Kubernetes。 |

Terraform 也可透過 provider 管理 Kubernetes 資源，Helm chart 也能部署資料庫；上表是建議的責任分界，不是工具能力的限制。Terraform 不會把 ECS 服務設定自動轉成 Kubernetes 設定。

- **AWS 初版：** 先用簡單的 Terraform 設定管理實際採用的資源，不必預先拆成大量 modules。TimescaleDB 的託管或自管方案須另行選定，不能假設建立 RDS 就有 TimescaleDB。
- **Kubernetes 階段：** 若只有一套環境且設定簡單，可先用一般 YAML 或 [Kustomize](https://kubernetes.io/docs/tasks/manage-kubernetes-objects/kustomization/)。需要多環境重複部署、較多參數或合適的現成套件時，再使用 Helm；不必為遷移而先建立 chart。資料服務及切換順序仍依上一節辦理。

使用 Terraform 和 Helm 時須保留以下維運責任：

1. **保護 state 與憑證。** Terraform state 和 plan 可能含敏感值，標記 `sensitive` 只會隱藏顯示，不保證不寫入 state；不得將 state、plan、密碼或 CA 私鑰提交 Git。共用 AWS 環境可使用 S3 遠端 backend，先建立並保護存放位置，啟用加密、權限控管、版本保留與 state locking。憑證由受權限控管的服務提供，避免把密碼直接寫入 Terraform 設定或 Helm values。
2. **每個資源只有一個管理者。** 先界定 Terraform、應用部署流程及 Kubernetes controller 的責任，避免同時修改同一資源。例如由 Kubernetes controller 建立的負載平衡器，不再由 Terraform 作為同一個資源獨立管理。
3. **變更前看計畫，資料另做備份。** 檢查 `plan` 是否會替換或刪除資料庫、CA 等持久資源，再決定是否套用。Terraform state 和 Helm release 不是資料庫備份，仍須依雲端設計演練備份與還原。
4. **持續檢查費用。** 基礎設施寫成程式不會停止計費；即使應用閒置，叢集、CA、資料庫、負載平衡器及儲存等資源仍可能產生費用。

參考：[Terraform 簡介](https://developer.hashicorp.com/terraform/intro)、[Terraform S3 backend](https://developer.hashicorp.com/terraform/language/backend/s3)、[Terraform 敏感資料](https://developer.hashicorp.com/terraform/language/manage-sensitive-data)、[Helm charts](https://helm.sh/docs/topics/charts/)。

## 部署前比較與驗證

- **成本：** 以相同區域及規模估算應用運算、Kubernetes 叢集、兩個資料庫、跨可用區備援、CA、物件儲存、磁碟、備份、負載平衡器、網路、日誌、監控及維運工時；採用升級路徑時另加 log 服務。區分小型展示與正式跨可用區方案；目前沒有同規格報價，不能宣稱哪家較便宜。
- **負載：** 以[雲端驗收情境](cloud-design.md#12-驗收情境)比較 10,000 台穩態及齊發、混合讀寫、查詢 P95、`accepted` 延遲和 heartbeat 延遲。這些是待測目標，不是供應商保證。
- **故障：** 演練遙測庫暫停、Ingest 在提交前後中止、憑證撤銷與到期、單一可用區失效、PITR 後的回補；分別量測資料遺失窗口與恢復時間。
- **決策時點：** 先確認資料位置、預算與可用服務，再選實際區域及資料庫配置；只有初版功能穩定且有足夠時間、預算與回退能力時，才進行 Kubernetes 遷移。
