# Track A 雲端：AWS 簡易部署（C5 的 Terraform）

[Roadmap](../../../../docs/track-a/roadmap.md#雲端交付與-pi-端平行) 的 C5。把 [`compose.yaml`](../../compose.yaml) 的同一組服務放到 AWS 單一區域：ECS on Fargate 跑服務、RDS 當控制庫、EC2 上的 TimescaleDB 當遙測庫、ALB 終止 mTLS。瀏覽器前端是 Grafana（也在 Fargate），經 CloudFront 與內部 ALB 提供，不經裝置的 ALB；另有 JSON Query API，與裝置共用裝置 ALB（8445 埠）。範圍依[供應商選擇](../../../../docs/track-a/cloud-selection.md)：不做多可用區、可觀測性套件與 Kubernetes。

**狀態：2026-12-14 已把合併後的設計 `apply` 到雪梨，從 origin/main 的版本原地升級。** `terraform fmt`、`validate` 與離線測試（mock provider，23 項）通過；升級後 `terraform plan` 回報沒有差異。環境先前在 2026-12-12 至 12-13 已部署過 origin/main 的版本（Garmin loader 的排程與 Grafana），那次的實測結果在「[已在 AWS 上驗證](#已在-aws-上驗證)」；這次升級（Query API、內部 ALB 後的 Grafana 換成自建映像與唯讀角色、發出的 token 進 Secrets Manager、行鎖）的實測在該節最後一個小節。「驗收」中的「實機 Pi 上報到 AWS 並查得 P3 紀錄」：升級後 UNO `uno-01` 持續入庫（見該小節），但沒有逐項對照 P3 的驗收條件，仍不算達成；ALB 對重複的憑證標頭的行為也沒驗證。兩台實機 Pi 上報到 2026-12-24，隔天 RHR 的預測於 2026-12-23 上線，運作統計見[期末報告](../../../../docs/report/report.pdf)第 7 節。

```mermaid
flowchart LR
  Pi -->|"8444 TLS：配對"| ALB
  Pi -->|"8443 mTLS verify"| ALB
  ALB -->|"/v1/telemetry/batches"| ingest
  ALB -->|"/v1/heartbeat"| device
  ALB -->|"/v1/certificates/renew、/v1/provision"| provisioning
  provisioning -->|"簽發"| ca["ca (step-ca)"]
  ingest --> T[("EC2：TimescaleDB")]
  ingest --> C[("RDS：控制庫")]
  device --> C
  provisioning --> C
  reconciler --> T
  reconciler --> C
  Client["Query API 用戶端"] -->|"8445 TLS＋bearer token（/api/*）"| ALB
  ALB --> query
  Browser["瀏覽器"] -->|"HTTPS"| CF["CloudFront 預設網址"]
  CF -->|"VPC origin"| GALB["內部 ALB（私有子網路）"]
  GALB --> grafana
  grafana -->|"telehealth_reader"| T
  grafana -->|"telehealth_reader"| C
  grafana -.->|"唯讀 task role"| CW[("CloudWatch")]
  query --> T
  query --> C
```

## 與本機 compose 的對應

| compose | AWS | 差異 |
|---|---|---|
| `gateway`（nginx） | ALB：`8443` mTLS verify、`8444` 只要 TLS、`8445` 只要 TLS（Query API，`/api/*`） | 路徑與上游連接埠由離線測試對照 `deploy/gateway.conf`（Grafana 除外：本機直接公開在 loopback 3000，不經 gateway；AWS 上它在另一個入口，見下表）。ALB 在握手階段拒絕沒有憑證、未知 CA、過期的用戶端，Pi 看到連線被關閉，與本機相同。`8445` 不要求用戶端憑證，也不轉送 `X-Amzn-Mtls-*` 標頭：Query API 自己驗 bearer token。 |
| `db`（TimescaleDB） | EC2 `t4g.small`＋獨立 EBS（加密、每日快照） | RDS 沒有 TimescaleDB 擴充，所以自管。主機只開 5432 給 ECS 的 security group，沒有 SSH，要進去用 Session Manager。 |
| `control-db`（PostgreSQL） | RDS PostgreSQL 16，`db.t4g.micro`，單可用區、私有、加密、強制 TLS | `migrate` 需要 `btree_gist`，主帳號可建立。 |
| `ca-init`、`ca` | `bootstrap-pki.sh` 在你的電腦上跑同一份 `ca-init.sh`；step-ca 跑在 Fargate | 設計文件寫的是 AWS Private CA。改用 step-ca 是因為服務已整合它的 JWK provisioner，換 Private CA 要改簽發程式；同時避開 Private CA 的月費（[供應商選擇](../../../../docs/track-a/cloud-selection.md#aws-上仍須決定的服務)）。 |
| `migrate`、`admin` | `run-task.sh`：以專屬的 `admin` task definition 起一次性任務（ingest 的映像與兩個資料庫連線，另帶唯讀角色的密碼） | 資料庫沒有公開位址。輸出寫到另一個日誌群組 `/<name>-admin`，Grafana 的角色讀不到（離線測試檢查）。`admin claim` 與 `admin issue-query-token` 不印 token：任務把它寫進 Secrets Manager 的新 secret（`<name>/issued/` 開頭），日誌只有 secret 的名稱；見下方「發出的 token」。 |
| `telehealth-cloud wearable predict`（本機手動跑） | 設了 `risk_forecast` 變數才有（`risk.tf`）：每天早上 7 點（台北）起一次性 Fargate 任務；`run-task.sh risk` 立刻跑一次同樣的指令 | 隔天 RHR 的預測（[營運說明](../../../../docs/track-a/risk-forecast.md)）；模型檔必須是 `risk-model.v2`（[格式](../../../../docs/track-a/risk-distribution.md)）。`apply` 把模型檔上傳到自己的私有 bucket（只接受 TLS）；任務角色只能讀那一個物件，不放寬 loader 的角色。共用叢集，但不併進 loader 的排程，自己一個 task definition：權限跟著 task definition 走（[理由](../../../../docs/track-a/risk-forecast.md#為什麼不併進-loader-的排程)）。 |
| （本機沒有對應）`wearable load`、`wearable refresh-tokens` | 設了 `garmin` 變數才有（`wearable.tf`）：EventBridge Scheduler 每小時、每天在這個叢集起一次性 Fargate 任務；`run-task.sh wearable ...` 以同一個 task definition 跑 `withdraw` 等指令 | 把 [`deploy/garmin`](../garmin/README.md) 的 S3 原始物件入遙測庫。receiver 堆疊與這個堆疊在同一個區域（`garmin.region` 與 `region` 不同時 `terraform plan` 拒絕），任務經公開端點連到 S3、DynamoDB、Secrets Manager，沒有跨區域流量。任務角色只能讀寫 Garmin 堆疊的資源，其他服務仍沒有任務角色。 |
| `ingest`、`device`、`provisioning`、`query`、`reconciler` | 各一個 Fargate 服務（ARM64、0.25 vCPU、512 MB） | `device` 與 `provisioning` 只拿控制庫的連線字串，不碰遙測庫，由離線測試檢查。`query` 兩個庫都讀。 |
| （本機沒有對應）Grafana | `grafana.tf`：CloudFront 預設網址 → VPC origin → 內部 ALB（私有子網路，沒有公開位址）→ 一個 Fargate 任務（ARM64、0.5 vCPU、1 GB；`service_desired_count` 再大也只跑 1 份）→ 兩個庫 | 使用者前端，與裝置入口分開，裝置的 ALB 上沒有它的 listener。沒有網域也有 HTTPS（CloudFront 的憑證）；登入用 Grafana 內建帳密（Secrets Manager）。映像是我們自己的（`grafana/Dockerfile`，儀表板與資料來源內建），以唯讀角色 `telehealth_reader` 連兩個庫，另有只讀 CloudWatch 的 task role。狀態是工作磁碟上的 SQLite：UI 裡建的使用者與設定在重啟後消失。只有 Grafana、Garmin loader 與一次性的 `admin` 任務有 task role（離線測試檢查）。設定與限制見 [`grafana`](../../grafana/README.md)。 |

## 為什麼不和設計完全一樣

- **step-ca 的狀態只在容器內。** 憑證有效與否以註冊庫為準（Ingest 查序號），CA 自己的資料庫遺失不影響已簽發的憑證。CA 金鑰在啟動時從 Secrets Manager 寫入容器。**根 CA 的私鑰不上雲**：`bootstrap-pki.sh` 只帶出中繼憑證與金鑰，根金鑰隨容器丟棄，因此日後不能換中繼 CA，要換就整套重建並讓 Pi 重新配對。
- **ALB 的憑證標頭。** AWS 文件沒有說 ALB 會移除或覆寫用戶端自己送的 `X-Amzn-Mtls-Clientcert-*`（[mutual-authentication](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html)）。本機 nginx 會覆寫；服務收到兩個同名標頭時回 `401 client_certificate_invalid`，不依標頭順序選值（`tests/test_identity.py`）。對外開放前，仍需在真實 ALB 驗證同名標頭不會取代已驗證的身分。
- **服務在公開子網路、用公網位址。** 不建 NAT gateway（每月約 US$35），Fargate 工作與遙測主機靠公網位址連 ECR、Secrets Manager 與 Docker Hub。它們的 security group 不接受來自網際網路的連線，只有 ALB 與同一組工作可以連。Grafana 的內部 ALB 例外地放在兩個沒有往外路由的私有子網路，只有 CloudFront 的 VPC origin 進得去。
- **ACM 憑證由專案 CA 簽發，且分成兩張。** Pi 只信專案根 CA，所以 ALB 不需要公開憑證。兩張憑證出自同一個中繼 CA，Pi 的信任不變：`aws_acm_certificate.devices`（`.pki/server.*`）給 `8443`、`8444`，`aws_acm_certificate.app`（`.pki/app-server.*`）只給 Query API 的 `8445`（Grafana 的 HTTPS 憑證是 CloudFront 的公開憑證，與這兩張無關）。分開是為了讓 Query API 的名稱可以更換，而不動到已配對的 Pi 連的那張，也不動裝置 listener 的 trust store（`client-ca.pem`）。沒有網域時，兩張都涵蓋 `*.<region>.elb.amazonaws.com`，連 ALB 的 DNS 名稱；有網域與 Route 53 區域時（`domain`、`route53_zone_id`）用 `device.<domain>`、`provision.<domain>`、`app.<domain>`，網域要與 `bootstrap-pki.sh --domain` 相同。已部署的環境要加名稱或換憑證，用 [`renew-server-cert.sh`](#升級已部署的環境更換伺服器憑證)，不要重跑 `bootstrap-pki.sh`。

## 部署步驟

前置：AWS 帳號與認證（`aws sts get-caller-identity` 可用；本機先 `export AWS_PROFILE=telehealth`）、Docker（含 buildx）、Terraform 1.11 以上、`jq`。

### 準備 Terraform state

state 含密碼與 ACM 的私鑰（見[已知限制](#已知限制)），所以 `versions.tf` 設定成放在 S3，加密並以 `use_lockfile` 鎖定。bucket 由你先建一次，和 [`deploy/garmin`](../garmin/README.md) 共用，不屬於這兩個模組，`terraform destroy` 不會刪它。下面依序是：建 bucket、封鎖公開存取、保留舊版本（state 寫壞或誤刪時拿得回來）、加密、拒絕非 TLS 的請求。

```bash
export AWS_REGION=ap-southeast-2                 # 用模組的 region；後面沒帶 --region 的 aws 指令也靠它
STATE_BUCKET=telehealth-tfstate-example          # 換成你的名稱；S3 的 bucket 名稱全球唯一

aws s3api create-bucket --bucket "$STATE_BUCKET" \
  --create-bucket-configuration "LocationConstraint=$AWS_REGION"    # 在 us-east-1 不加這個選項
aws s3api put-public-access-block --bucket "$STATE_BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-versioning --bucket "$STATE_BUCKET" --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$STATE_BUCKET" --server-side-encryption-configuration \
  '{"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}'
aws s3api put-bucket-policy --bucket "$STATE_BUCKET" --policy "$(jq -n --arg arn "arn:aws:s3:::$STATE_BUCKET" '{
  Version: "2012-10-17",
  Statement: [{
    Sid: "TlsOnly", Effect: "Deny", Principal: "*", Action: "s3:*",
    Resource: [$arn, "\($arn)/*"],
    Condition: {Bool: {"aws:SecureTransport": "false"}}
  }]
}')"
```

`versions.tf` 不寫 bucket 的名稱與區域，由 `terraform init` 的 `-backend-config` 給（下面的步驟 2）。Terraform 把它們記在 `.terraform/`，之後的 `plan`、`apply`、`output` 不必再帶；換一台電腦或刪了 `.terraform/` 就再 `init` 一次。

**想把 state 留在本機**（例如一個人短期試用）就不建 bucket，改在模組目錄（`track-a/cloud/deploy/aws`）放一個 `backend_override.tf`。Terraform 會用它的 backend 取代 `versions.tf` 的，步驟 2 的 `terraform init` 也就不帶參數：

```hcl
terraform {
  backend "local" {}
}
```

state 會是模組目錄裡的 `terraform.tfstate`，沒有加密也沒有舊版本。它已被 `.gitignore` 排除，`backend_override.tf` 沒有，不要提交。之後要改放 S3：刪掉這個檔案，在步驟 2 的 `terraform init` 加 `-migrate-state`。

### 建立環境

```bash
cd track-a/cloud/deploy/aws

# 1. 建專案 CA（名稱與區域要與 terraform 變數一致）。輸出在 .pki/，已被 .gitignore 排除。
#    有網域時加 --domain example.org。結尾會順便簽出 app-server.*（只有 Query API 的 8445 用）並跑一次預檢。
./bootstrap-pki.sh --name telehealth --region ap-southeast-2

# 2. 先建 ECR，推映像，再建其餘（ECS 服務要映像已存在）
terraform init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION"
terraform apply -target=aws_ecr_repository.cloud -target=aws_ecr_repository.grafana -var image_tag=bootstrap
./push-image.sh                                  # 兩個映像用同一個標籤；印出標籤
terraform apply -var image_tag=<上一步印出的標籤>

# 3. 建 schema 與登記（與 compose 的 README 同一組 admin 指令）
./run-task.sh migrate
./register-pi.sh                                 # 租戶 t1、部署 install-042、UNO uno-001、Pi rp-001；一次任務跑完
#   換 id：--tenant、--deployment、--device、--reporter。claim token 過期或要重新配對：
#   ./register-pi.sh --claim-only --reporter rp-001
#   不用腳本時逐條：./run-task.sh admin add-tenant t1 --name Demo、add-deployment、add-device、add-reporter、assign、claim
#   （`./run-task.sh --sh '<script>'` 在同一個任務內跑多條指令）
#   register-pi.sh 的 claim 走 --deliver-to-secret：token 寫進一個新的 secret，腳本用你的認證讀出、刪掉 secret，印一次（見下方「發出的 token」）。

# 4. Pi：配對與上報。register-pi.sh 結尾印出 enroll 指令與 /etc/telehealth-edge.env 要填的四個變數
#   （TELEHEALTH_DEVICE_ID、TELEHEALTH_DEPLOYMENT_ID、TELEHEALTH_CLOUD_URL、TELEHEALTH_IDENTITY_DIR），
#   網址即 terraform output device_url 與 provision_url；專案根 CA 是 .pki/root_ca.crt，複製到 Pi。
#   一步到位：track-a/edge/deploy/push-to-pi.sh 把程式與根 CA 複製到 Pi，配對並裝好開機自動啟動的
#   systemd 服務（用法見 track-a/edge 的 README〈部署到 Pi〉）；claim token 在 Pi 上的提示輸入。
```

Pi 一接上就走這條路徑：`telehealth-uplink` 以 mTLS 連 `device_url`（`:8443`，ALB 驗證憑證後把序號與 subject 轉給 `ingest`），`ingest` 寫入 EC2 上的 TimescaleDB（`telemetry_point`、`device_event`、`batch_receipt`）；`telehealth-heartbeat` 走同一個入口到 `device` 服務。Pi 有資料後，用 `./run-task.sh admin status` 看最後一次 heartbeat；要查入庫，用 Session Manager 進遙測主機（`terraform output telemetry_instance_id`），執行 `sudo docker exec telemetry-db psql -U telehealth -c 'SELECT device_id, count(*), max(timeline_at) FROM telemetry_point GROUP BY 1'`。2026-12-13 起兩台實機 Pi 走這條路徑上報，見「[實機 Pi 在 AWS 上運作](#實機-pi-在-aws-上運作2026-12-20-查詢)」。

Garmin loader：把 `deploy/garmin` 的 `terraform output -json loader` 寫成 `garmin = {...}` 的 tfvars 檔，部署時加 `-var-file`。不要命名為 `terraform.tfvars`：離線測試會自動載入它，「沒設 `garmin` 就沒有 loader」的測試會失敗。帳號在免費方案時還要設 `control_db_backup_days = 1`（RDS 只允許 1 天，2026-12-12 第一次 `apply` 因此被拒，調整後續跑）。

隔天 RHR 的預測：在同一個 tfvars 檔加 `risk_forecast = { model_file = "<模型檔的絕對路徑>" }`（用 28 天窗口的模型、資料又不足時才加 `min_history_days = 3`；換成[短窗口模型](../../../../docs/track-a/risk-forecast.md#換成短窗口模型)就**不要**設，它本來就只要 5 天），先用新映像 `apply` 並跑過 `./run-task.sh migrate`（建 `risk_distribution` 表，migration `017`），之後 `./run-task.sh risk` 跑第一次，不必等排程。模型檔必須是 `risk-model.v2`，由研究資料衍生，是受限輸出；團隊在 2026-12-17 同意為研究與 demo 把它放進這個 bucket，這個服務不用於實際照護。`min_history_days` 是概念驗證用的放寬（資料不足 20 天時），不設就照研究的規則，正式使用不要設；細節與換模型版本的步驟見[設計](../../../../docs/track-a/risk-forecast.md#aws-上每天跑)。

第一次 `terraform apply -target` 之後 Terraform 會提示目標套用不完整，屬預期。`run-task.sh` 把任務的輸出寫進日誌群組 `/<name>-admin`，保留 `log_retention_days` 天；這個輸出沒有任何 token（見下節）。

## 升級已部署的環境：從 origin/main 的版本換成目前的設計

適用於：環境用 origin/main 的版本部署過（CloudFront 後的 Grafana 以手工建立的 `grafana_ro` 連遙測庫、Garmin loader，可能已有 Pi 在上報；2026-12-12 至 12-13 的雪梨環境就是）。**從來沒部署過的環境不受影響**，照上面的步驟即可。

目前的設計把收件的批次冪等鎖（`pg_advisory_xact_lock`）與對帳的輪流鎖（`pg_try_advisory_xact_lock`）改成資料表的行鎖（`batch_lock`、`coordination_lock`），原因見[根 README](../../README.md#瀏覽器前端與-query-api)；同時 ECS 換版時先起新任務再停舊任務（`deployment_maximum_percent = 200`）。新舊兩種鎖互不相見，所以換版期間新舊 ingest 會同時收件：同一個批次以不同的 `batch_created_at` 重送時，兩邊都查不到收據、都提交，`batch_receipt` 的唯一索引（含 `batch_created_at`）擋不住，同一批次被記兩次；兩個 reconciler 也會同時比對。為避免混用，一次性地先清空再換版：

```bash
cd track-a/cloud/deploy/aws
export AWS_PROFILE=telehealth
./push-image.sh                                  # 映像標籤不可覆寫，要用新標籤；兩個 ECR 儲存庫都推；印出標籤

# 1. 套用新標籤並把服務數降到 0：舊任務在這一步被停掉，admin 任務定義也換成新映像
terraform apply -var-file=local.tfvars -var image_tag=<新標籤> -var service_desired_count=0
aws ecs describe-services --cluster "$(terraform output -json run_task | jq -r .cluster)" \
  --services telehealth-ingest telehealth-device telehealth-provisioning telehealth-reconciler telehealth-grafana \
  --query 'services[].[serviceName,runningCount]' --output text    # 全部要是 0（CA 固定 1 個，不受影響）

# 2. 沒有任何舊任務在跑了，再遷移
./run-task.sh migrate

# 3. 還原服務數（不帶 -var service_desired_count；tfvars 裡有設就用它）
terraform apply -var-file=local.tfvars -var image_tag=<新標籤>
```

第一次 `apply` 也會換掉 Grafana 的 task definition（新映像、新的環境變數與密碼來源），並刪除 secret `grafana-db-password`（由 `reader-password` 取代）。`migrate` 在第 2 步套用遙測庫的 `006_reader_role.sql`、`007_batch_lock.sql`、`008_retire_grafana_ro.sql`、`009_wearable_views_security_barrier.sql` 與控制庫的 `005_query_access.sql`、`006_coordination_lock.sql`：建立唯讀角色 `telehealth_reader`（兩個庫，密碼取自 `TELEHEALTH_READER_PASSWORD`）、兩張鎖表、`query_token`，並刪除舊版手工建立的 `grafana_ro` 與它的權限（008）、把兩個歸屬視圖改成 security barrier，讀者自己的 WHERE 條件不會先在被視圖濾掉的列上執行（009）；在 superuser 能做的庫上撤銷唯讀角色的 advisory lock 函式（RDS 控制庫只會警告，見[已知限制](#已知限制)）。舊環境沒有 Query API，所以沒有既有的 Query API token。`migrate` 對已遷移過的庫是空操作，失敗後可以直接重跑；它的 DDL 最多等鎖 10 秒，有長交易擋著時失敗，等交易結束再跑。Garmin 的每小時 `wearable load` 排程在這段期間照常觸發（`service_desired_count` 不管它），它只碰 `wearable_*` 表，與遷移不衝突，但整點前後的鎖等待可能讓 `migrate` 失敗一次，重跑即可。

第 1 步到第 3 步之間 ingest 與 device 沒有服務（ALB 回 `503`），Pi 會緩衝並重送，不會丟資料；Grafana 與 Query API 同樣停機。2026-12-14 依這個路徑升級過一次，結果見[合併後在 AWS 上驗證](#合併後在-aws-上驗證2026-12-14)。

## 發出的 token

`admin claim` 與 `admin issue-query-token` 在 AWS 不把 token 印到標準輸出，因為任務的輸出就是 CloudWatch 日誌。`run-task.sh` 替這兩個指令產生一個沒用過的名稱 `<name>/issued/<指令>-<時間>-<亂數>`，以 `--deliver-to-secret` 傳給任務；任務用 AWS SDK（映像內的 `boto3`）把 token 寫進這個新的 secret，輸出只有非機密的事實（reporter 或 token_id、secret 名稱、期限）。腳本最後印出讀取與刪除的指令，它自己從沒拿到 token：

```bash
./run-task.sh admin claim rp-001
#   reporter_id: rp-001
#   claim_token: in the SecretString of secret telehealth/issued/claim-20261210T031500Z-1f2e3d4c5b6a; read it, then delete the secret
aws secretsmanager get-secret-value --secret-id telehealth/issued/claim-... --query SecretString --output text
aws secretsmanager delete-secret --secret-id telehealth/issued/claim-... --force-delete-without-recovery
```

- **Secrets Manager 在你刪除之前一直存著明文 token。** 讀完就刪，token 可以隨時重發：用 `--force-delete-without-recovery` 立刻刪掉；不加的話預設有 30 天復原期，這段時間 token 仍在 Secrets Manager 裡（最短可設 `--recovery-window-in-days 7`）。沒刪的 secret 會一直留著：`terraform destroy` 不會處理它們，因為它們不由 Terraform 管，所以 token 也不在 state 裡。
- **任務只能建立，不能讀。** `admin` 任務有自己的 task role，只能對 `<name>/issued/*` 執行 `secretsmanager:CreateSecret`：不能讀、覆寫或刪除任何 secret，所以被入侵的任務也拿不回之前發出的 token，已存在的名稱會被拒絕而不是被覆蓋。執行角色（拉映像與注入 secret）維持原樣，也讀不到這些 secret。讀取與刪除用操作者自己的 AWS 認證。
- **先寫 secret，再登記雜湊，資料庫交易不跨 AWS 呼叫。** 任務先產生 token 並寫進 secret，之後才在一個很短的交易裡重新檢查 reporter（存在、未停用）並寫入雜湊，所以緩慢或重試的 Secrets Manager 呼叫不會讓 `disable-reporter` 等鎖；事故時停用 reporter 不受影響。寫入 secret 失敗時資料庫沒有任何東西。登記失敗（例如這段時間 reporter 被停用）時，secret 裡留著一個不在資料庫的 token，沒有任何請求能用它：錯誤訊息會印出 secret 名稱，請刪掉它（`admin` 角色不能刪除，任務無法自己清理）。打錯 reporter 或租戶，會在建立 secret 之前就被拒絕。
- **`run-task.sh` 對直接給的指令自動加 `--deliver-to-secret`；`--sh '<script>'` 裡的指令要自己帶。** 腳本在同一個任務內跑多條指令，`run-task.sh` 不改寫它。`register-pi.sh` 就是這樣做：它在 `<name>/issued/` 底下組一個 secret 名稱，任務把 claim token 寫進去，腳本用操作者的認證讀出、刪掉 secret，再把 token 與 enroll 指令印一次。
- **`TELEHEALTH_TOKENS_TO_SECRET_ONLY` 是防止透過 `run-task.sh` 出錯的護欄，不是安全邊界。** `admin` 任務帶 `TELEHEALTH_TOKENS_TO_SECRET_ONLY=1`：沒帶 `--deliver-to-secret` 的 `claim` 與 `issue-query-token` 在發 token 之前就失敗。但 ECS 的 `run-task` 允許以 `overrides` 覆寫環境變數與指令，能呼叫 `ecs:RunTask` 的人可以清掉這個變數，讓 token 印進日誌。要讓它成為邊界，用 IAM 限制誰能對 admin task definition 呼叫 `ecs:RunTask`（`Resource` 限定那個 task definition 的 ARN，並限制 `iam:PassRole` 只能傳給 `<name>-admin` 與執行角色）：只有被授權操作者能起這個任務；他們本來就能用這個任務動資料庫，所以這是同一個信任範圍。這個模組不建立操作者的 IAM 原則。
- **claim 24 小時內有效且只能用一次；Query API token 會過期**：`--ttl-days`（預設 90，上限 365）。`list-query-tokens` 看 id、租戶、標籤、到期與狀態，`revoke-query-token <id>` 撤銷；`revoke-claims <reporter_id>` 作廢該 reporter 尚未使用的 claim。

撤銷、配置與 `status` 的操作與本機相同，都經 `run-task.sh admin ...`。撤銷在授權快取期限（預設 60 秒）內生效。

`terraform destroy` 會刪除遙測資料與控制庫（預設留一份最終快照；`skip_final_snapshot=true` 不留）。**先匯出要保留的紀錄。**

## 瀏覽器與 Query API

```bash
terraform output grafana_url                     # Grafana（CloudFront 預設網址），帳號 admin
terraform output query_url                       # Query API
aws secretsmanager get-secret-value --secret-id "$(terraform output -raw grafana_admin_password_secret)" --query SecretString --output text
./run-task.sh admin issue-query-token t1 --label demo    # 90 天後過期；token 在 secret 裡（見下節），可加 --ttl-days 30
```

`migrate` 會依 `TELEHEALTH_READER_PASSWORD`（`admin` task definition 帶著 secret `<name>/reader-password`）在兩個資料庫上替唯讀角色 `telehealth_reader` 開登入，沒有另外的建角色步驟；沒跑過 `migrate`，Grafana 連不上資料庫。Grafana 的網址是 CloudFront 的公開憑證，瀏覽器不必信任專案 CA。Query API 的憑證是專案 CA 簽的：用戶端要信任 `.pki/root_ca.crt`，不要用 `curl -k` 略過驗證：略過驗證等於放棄這個憑證要保證的事。沒有 Route 53 區域時 `query_url` 是 ALB 的 DNS 名稱；有區域時是 `app.<domain>`。環境在 Query API 加入之前就建好的，憑證裡沒有 `app.<domain>`，照[升級步驟](#升級已部署的環境更換伺服器憑證)補上。

**Grafana 是跨租戶的營運主控台，登入是它唯一的門。** 它只有一個組織，登入的人看得到所有租戶的所有部署；Query API 的 token 才依租戶限定。它不在裝置的 ALB 上：瀏覽器經 CloudFront 到內部 ALB，後者在沒有往外路由的私有子網路，所以沒有 IP 白名單可設。要限制誰能到登入頁，在 CloudFront 前加 WAF，或改用 Cognito／OIDC（都沒做）。

**`allowed_query_cidrs` 只限制 Query API 的 `8445`。** 預設 `0.0.0.0/0`，與裝置的 listener 一樣開放，因為每個請求都要 bearer token，而 token 限定一個租戶、會過期、可撤銷。知道用戶端網段後縮小（`terraform.tfvars`，範例見 `terraform.tfvars.example`）：

```hcl
allowed_query_cidrs = ["203.0.113.0/24"]   # Query API 用戶端的出口位址
```

改完 `terraform apply` 只會更動 ALB 的 security group 規則。

**AWS 儀表板怎麼挑出這個部署的 ALB。** 儀表板檔案是靜態的，不知道 Terraform 建出來的 ALB 識別碼（`app/<name>-devices/<雜湊>`，即 ALB ARN 的最後一段），所以「AWS 服務與日誌」有一個下拉選單 `ALB`：它用 CloudWatch 資料來源的 `dimension_values` 查詢，從 `AWS/ApplicationELB` 的 `ConsumedLCUs`（ALB 建好就會回報，不必有流量）列出 `LoadBalancer` 值，再以 `-devices` 結尾的名稱過濾（`alb.tf` 的 ALB 名稱是 `<name>-devices`）。同一帳號與區域只有這個部署的話，選單只會有一項；有多個部署時自己選。

**選單是空的或沒有你要的那一項**（新建的 ALB，指標最多晚幾分鐘才出現）：選單允許直接輸入值，把 ARN 後綴貼進 `ALB` 欄位即可，不經過過濾。後綴用下面的指令取得（要先設好 `AWS_REGION`）：

```bash
terraform output -raw alb_arn_suffix
```

`Terraform name` 文字框要與變數 `name` 一致，ECS 叢集、RDS 與日誌群組的查詢用它。

ALB 的 CloudWatch 指標只存在於特定的維度組合，所以每個查詢都用 `matchExact` 並只給該指標支援的維度：每個 API 的線用 `LoadBalancer` 加 `TargetGroup`（`TargetGroup` 用萬用字元，一個 target group 一條線），「全部（ALB）」那條與 ALB 層的錯誤只用 `LoadBalancer`。這樣不會把 `LoadBalancer` 單獨的總數與各 target group 的線重複相加，也不會查到不存在的組合而回空。遙測主機與 EBS 的面板仍用 `InstanceId`、`VolumeId` 萬用字元，列出的是這個帳號與區域內所有 EC2 與磁碟（唯讀的 task role 沒有 `ec2:Describe*`，無法依標籤縮小）。ALB 選單與各面板的查詢已在 2026-12-14 以真實帳號確認。

## 升級已部署的環境：更換伺服器憑證

適用於：環境建在 Query API 之前（例如 origin/main 的版本）（ALB 的憑證沒有 `app.<domain>`）、沒有網域而憑證只涵蓋 `*.<region>.elb.amazonaws.com`、或憑證將在一年期滿前更換。**網域與區域維持不變**：`--domain`、`--region` 照模組現有的 `domain`、`region` 給。要改主機名稱或搬區域，見下一節。

**不要重跑 `bootstrap-pki.sh`。** 它發現 `.pki/ca.json` 就拒絕執行；刪掉 `.pki/` 再跑會建出新的根 CA，每一台已配對的 Pi 都得重新配對。`renew-server-cert.sh` 用 `.pki/` 裡既有的中繼 CA 簽新憑證：根憑證、中繼憑證與金鑰、`client-ca.pem`（裝置 listener 的 trust store 來源）以唯讀掛載進簽發用的容器，一個位元組都不會動，Pi 的信任因此不變。

| `--role` | 檔案 | listener | 何時用 |
|---|---|---|---|
| `app`（預設） | `app-server.crt`、`app-server-chain.crt`、`app-server.key` | `8445`（Query API） | 補上或更換 `app.<domain>`，或一年期滿前更換 |
| `device` | `server.crt`、`server-chain.crt`、`server.key` | `8443`（mTLS）、`8444`（配對） | 一年期滿前更換 |

`--role app` 只影響 Query API，不影響 Grafana（它用 CloudFront 的憑證）。它完全不寫 `server.*`，所以 `aws_acm_certificate.devices` 與裝置 listener 不會出現在 `terraform plan` 裡。這是採用兩張 ACM 憑證而不是一張的理由：單一憑證時，任何名稱的更動都會經過同一個 ACM 資源，裝置入口也被牽連（匯入憑證的更新語意見 [ACM 的重新匯入說明](https://docs.aws.amazon.com/acm/latest/userguide/import-reimport.html)）。

```bash
cd track-a/cloud/deploy/aws

# 1. 備份整個 .pki/ 到「這個 Git 工作目錄之外」。.pki/ 含中繼 CA 的金鑰、它的密碼與 provisioner 金鑰；
#    放在工作目錄裡（例如 .pki.bak-*）有被 `git add -A` 提交的風險。
(umask 077; cp -a .pki "$HOME/telehealth-pki-backup-$(date -u +%Y%m%dT%H%M%SZ)")

# 2. 簽發。--region 與 --domain 用模組現有的 region 與 domain（沒有網域就省略 --domain）；--san 可重複，加其他名稱。
./renew-server-cert.sh --role app --region ap-southeast-2 --domain example.org

# 3. 預檢（apply 之前一定要跑；步驟 2 簽發後已對新檔案自動跑過一次）。
./renew-server-cert.sh --check --region ap-southeast-2 --domain example.org

# 4. 看計畫。
terraform plan
```

步驟 2 在換掉 `.pki/` 的任何檔案之前，先對暫存目錄裡的新憑證跑預檢，不過關就整個丟棄。過關後，舊檔先放進 `.pki/backup/<role>-<UTC 時間>-<行程編號>/`（目錄 `0700`，每次執行各一個），再依鏈、憑證、金鑰的順序逐檔以 rename 換上（權限 `0600`）；換到一半失敗，就從這份備份把前一代檔案放回去（第一次簽發沒有前一代，則刪掉已放入的檔案），並印出訊息。`.pki/backup/` 在 `.pki/` 之下，不進 Git；但它仍含金鑰，與 `.pki/` 一樣留在受控的磁碟。預檢（`check-server-cert.sh`，只用 openssl）逐項檢查，失敗時印出哪一項、為什麼，並以非零狀態結束：

- 憑證的 SAN 含每個預期的名稱：有 `--domain` 時是 `device.<domain>`、`provision.<domain>`、`app.<domain>`（依角色），一律還要有 `*.<region>.elb.amazonaws.com` 與每個 `--san`。
- 憑證與鏈上每一張都沒過期，且至少還有 `--min-days`（預設 30）天。
- 私鑰與憑證的公鑰相符。
- 憑證能以 TLS 伺服器用途對 `.pki/root_ca.crt` 驗過。
- 鏈檔的順序是 ACM 要求的：每一張都是前一張的簽發者（SAN 以外看主體名稱與 key identifier），最後一張是根，沒有多餘或順序顛倒的憑證。
- 鏈的最後一張就是 `root_ca.crt`，而且這張根與簽發它的中繼都在 `client-ca.pem` 裡：裝置 listener 的 trust store 用的就是這個檔，Pi 釘住的也是這張根，所以 Pi 的信任不變。

`--check` 不加 `--role` 時兩張憑證都查。只更換了 `app` 時，`device` 那張要用它簽發時的名稱檢查，所以 `--domain` 與 `--region` 必須是兩張憑證共同的現有值；兩者不一致時改用 `--check --role app`。

`terraform plan` 預期（只更換 `app` 時）：第一次是新建 `aws_acm_certificate.app`，並把 `aws_lb_listener.query` 的 `certificate_arn` 指過去；之後再換只有 `aws_acm_certificate.app` 本身更新。`aws_acm_certificate.devices`、`aws_lb_listener.device`、`aws_lb_listener.provision`、`aws_lb_trust_store.devices`、`aws_s3_object.trust_bundle` 出現在計畫裡就停下來，檢查 `.pki/` 是不是被換過。確認後：

```bash
terraform apply
```

**套用後逐個 listener 驗證憑證，不要用 `curl -k` 或任何略過驗證的做法。** 下面的 `probe` 做三件事：用 `-verify_return_error` 與 `-verify_hostname` 驗證鏈與名稱（OpenSSL 1.1 以上；macOS 內建的 LibreSSL 沒有 `-verify_hostname`，改用 Homebrew 的 openssl）、保留 `s_client` 的結束狀態（輸出先存檔，不經管線），並把伺服器實際送出的憑證指紋與 `.pki` 裡預期的那張比對，所以不會把舊憑證誤判為成功。每個 listener 用它實際使用的名稱（沒有網域時都是 `terraform output` 裡 ALB 的 DNS 名稱）：

```bash
probe() {  # probe <host> <port> <預期的憑證檔>
  local out served expected
  out="$(mktemp)"
  if ! openssl s_client -connect "$1:$2" -servername "$1" -verify_hostname "$1" \
      -verify_return_error -CAfile .pki/root_ca.crt </dev/null >"$out" 2>&1 || ! grep -q 'Verification: OK' "$out"; then
    cat "$out"; rm -f "$out"; echo "FAIL $1:$2 沒有完成可驗證的握手"; return 1
  fi
  served="$(openssl x509 -noout -fingerprint -sha256 -in "$out")"
  expected="$(openssl x509 -noout -fingerprint -sha256 -in "$3")"
  rm -f "$out"
  if [ "$served" = "$expected" ]; then echo "OK   $1:$2 $expected"; else echo "FAIL $1:$2 送出 $served，預期 $expected"; return 1; fi
}
probe provision.example.org 8444 .pki/server.crt
probe app.example.org 8445 .pki/app-server.crt
```

兩行都要印 `OK`（`app` 那行驗 Query API）。`8443` 要求用戶端憑證，`probe` 不帶憑證所以完不成握手，不能用來驗它：完整的 mTLS 檢查要用已配對 Pi 的用戶端身分（`-cert`、`-key`，其餘同 `probe`，預期 `.pki/server.crt`）；沒有這個身分時，只能確認「沒有用戶端憑證的連線被拒絕」（`openssl s_client -connect device.example.org:8443 -servername device.example.org </dev/null` 握手失敗或連線被關閉），那只證明 mTLS 仍在，不證明伺服器憑證正確，所以裝置 listener 的憑證以下面的 Pi 檢查為準。已配對的 Pi **不必重新配對**：在已登記的 Pi 上不要跑 `enroll`，直接跑 `telehealth-edge uplink --cloud-url <device_url>` 與 `heartbeat`，應照常上報，並在 `status` 或 Grafana 看到新的紀錄。Pi 在用戶端憑證過了半衰期（7 日憑證約 3.5 日）後，由 `uplink` 自動走 `8443` 的 `/v1/certificates/renew`；沒有手動觸發的指令，所以升級後隔一個半衰期，確認該 Pi 的 `identity.pem` 換成新的、仍在上報，才算把更新路徑也驗過。

**回復：** 用步驟 1 的備份（或 `.pki/backup/<role>-<時間>-<行程編號>/` 裡的檔案）蓋回 `.pki/` 的對應檔案，再 `terraform apply`。不用動 CA 與 Pi。第一次補 `app` 憑證時 `.pki/` 原本沒有 `app-server.*`，沒有東西可蓋回：改以現有名稱重簽（`renew-server-cert.sh --role app` 帶原本的 `--domain` 與 `--region`）。替換時 `aws_acm_certificate` 的 `create_before_destroy` 讓 listener 先指到新憑證才刪舊的 [INFERENCE]。

**沒有驗證的部分**（沒有 AWS 帳號）：以上 `plan` 的預期、ACM 匯入新憑證與 listener 換憑證的實際行為、各 listener 的 `probe` 結果，都是依 Terraform 設定與 ACM 文件的推論 [INFERENCE]；`probe` 只對本機的 `openssl s_server` 試過。離線測試只覆蓋憑證的簽發、預檢與換檔失敗時的復原，以及哪個 listener 用哪張憑證（見下節）。

## 改主機名稱或搬區域

這不是只換憑證：`domain` 是兩種入口共用的變數，改它會同時改 `device.<domain>`、`provision.<domain>` 與 `app.<domain>` 的 Route 53 記錄（`alb.tf`），裝置要連的網址跟著變；`region` 改了，provider 就指向另一個區域，Terraform 會在那裡建一整套新資源（VPC、ALB、資料庫），不是原地更新憑證。所以先決定是不是要這麼做，再做：

1. 備份 `.pki/`（同上，放在工作目錄之外）。
2. 以**新的** `--domain`、`--region` 兩張都重簽：`./renew-server-cert.sh --role app ...` 與 `./renew-server-cert.sh --role device ...`，再 `./renew-server-cert.sh --check --domain <新> --region <新>` 兩張一起查。
3. 改模組的 `domain`、`region` 後 `terraform plan`：這次裝置 listener 的憑證與 DNS 記錄都會變，是預期的。
4. 套用後用上面的 `probe` 驗每個 listener（`device` 與 `provision` 預期 `.pki/server.crt`，`app` 預期 `.pki/app-server.crt`）。
5. **Pi：** Pi 只釘根 CA，CA 沒換，所以不必重新配對，已簽發的用戶端憑證與 `reporter_id` 照用。要改的是它們連的網址：`uplink`、`heartbeat` 的 `--cloud-url`（或 `TELEHEALTH_CLOUD_URL`）改成新的 `device_url`；之後才配對的 Pi 用新的 `provision_url`。`apply` 一改完記錄，還指著舊名稱的 Pi 就連不上，直到它的網址改好；那段時間只是照一般斷線重試。所以先通知、備妥各 Pi 的新網址，再 `apply`。
6. 搬區域是整個部署的搬遷：新區域的資料庫是空的，已登記的 reporter、租戶與歷史紀錄不會跟過去，要自行匯出匯入；那是資料搬遷，不在這份憑證流程的範圍。

這一節的流程沒有在真實 AWS 上跑過 [INFERENCE]。

## 費用

以 2026-12-11 AWS 公布的雪梨（`ap-southeast-2`）價目估算（AWS 價目表檔，Linux、隨需），未含稅與流量：

| 項目 | 每小時 |
|---|---|
| Fargate ARM：6 個服務各 0.25 vCPU、0.5 GB（`ingest`、`device`、`provisioning`、`query`、`reconciler`、`ca`），加 `grafana` 0.5 vCPU、1 GB（$0.03885／vCPU 小時、$0.00426／GB 小時） | US$0.095 |
| ALB：裝置與 Query API 的一個，加 Grafana 的內部一個（各 $0.0252／小時，另計 LCU） | US$0.050 起 |
| RDS `db.t4g.micro` PostgreSQL 單可用區 | US$0.025 |
| EC2 `t4g.small` | US$0.021 |
| 公網 IPv4：7 個工作、1 台主機、裝置的 ALB 兩個可用區共 10 個（每個 US$0.005／小時，價目表的 in-use 位址；Grafana 的內部 ALB 沒有公開位址） | US$0.050 |
| CloudFront（預設網址）與 VPC origin | 在這個流量下可忽略 [INFERENCE]：未查價目 |
| 設了 `risk_forecast` 時：每天一次的預測任務（0.25 vCPU、0.5 GB，連啟動約 3 分鐘 [INFERENCE]）與它的公網位址；模型檔幾 KB | 平均約 US$0.00004（約 US$0.001／日） |
| 合計（不含儲存與流量） | 約 US$0.24，即約 US$5.8／日 |

新增支出上限是 NT$1,000，約 US$30，約可撐 5 天。依 roadmap 在 12/20 起建、12/24 展示後 `destroy`，約 5 天、US$29，幾乎沒有餘裕；開到 12/30 就會超過。不需要 Grafana 時用 `terraform destroy -target` 拆掉它的資源可省約 US$1.3／日（內部 ALB 與 Fargate 任務）。`service_desired_count = 0` 只停 Fargate（省約 US$2.3／日），ALB、RDS、EC2 與公網位址照計。這份是依 2026-12-11 的價目與資源清單推算，不是帳單。超出預算時，roadmap 的退路是退回本機 compose。

## 本機驗證

```bash
docker run --rm -v "$PWD/..:/w" -w /w/aws hashicorp/terraform:latest init -backend=false
docker run --rm -v "$PWD/..:/w" -w /w/aws hashicorp/terraform:latest validate
docker run --rm --network none -v "$PWD/..:/w:ro" -w /w/aws --entrypoint /bin/sh hashicorp/terraform:latest tests/run.sh
```

本機裝了 Terraform 時，在模組目錄跑 `sh tests/run.sh`。腳本會在暫存目錄產生純文字占位檔，結束後刪除。Docker 要一起掛載 `..`，因為測試讀 `../gateway.conf`。測試使用 mock provider，不連 AWS、不需認證：

| 檢查 | 目的 |
|---|---|
| 裝置 listener 為 mTLS `verify`、不接受過期憑證；配對 listener 不要求用戶端憑證 | 防止改成 passthrough 或把配對也鎖起來 |
| 路徑與目標群組的對應，及其路徑集合、連接埠與 `deploy/gateway.conf` 相同 | 兩個入口不會悄悄分歧 |
| `device`、`provisioning` 沒有遙測庫的連線字串；CA 沒有任何資料庫憑證 | 最小權限 |
| 兩個資料庫只接受來自 ECS 工作的連線，RDS 非公開；服務連接埠只接受 ALB | 憑證標頭可信的前提 |
| CA 的金鑰以 write-only 屬性送出，根金鑰不在 Secrets Manager 內 | 金鑰不進 state、根金鑰不上雲 |
| 有無 Route 53 區域時的網址 | 與憑證的名稱一致 |
| `8443` 要求用戶端憑證，`8444` 與 `8445` 不要求；`8445` 只路由 `/api/*` 到 `query`，裝置的 ALB 的 ingress 只有 `8443`、`8444`、`8445` 三個連接埠 | Query API 的 token 用戶端進得來，且不能碰裝置路徑；Grafana 不經過裝置的 ALB |
| Grafana 只能經 CloudFront 的內部 ALB 到達（私有子網路沒有往外的路由），只讀兩個資料庫；密碼來自 Secrets Manager，不開放註冊 | Grafana 的登入是唯一一道門，其餘網路路徑都關著 |
| 只有 Grafana、Garmin loader、預測任務與 `admin` 的工作有 task role。Grafana 的角色只含 CloudWatch 與 Logs 的讀取動作：`StartQuery`、`GetQueryResults`、`GetLogEvents` 與 `GetLogGroupFields` 只對 `/<name>` 與 `/aws/lambda/<name>-garmin-*` 日誌群組，沒有 `StopQuery`，只有列出日誌群組名稱的 `DescribeLogGroups`（不接受資源）用 `*`，沒有任何一條碰 `/<name>-admin` | 最小權限 |
| `admin` 的 task role 只有對 `<name>/issued/*` 的 `secretsmanager:CreateSecret`（沒有讀取、覆寫、刪除，沒有 `*`），與 `run_task` 輸出的前綴一致；任務帶 `TELEHEALTH_TOKENS_TO_SECRET_ONLY`，服務沒有；Terraform 與執行角色都不管 `issued/` 下的 secret | token 不進日誌與 state，也不能被任務讀回 |
| `service_desired_count = 2` 時 Grafana 仍是 1 份，且換版先停舊任務 | 狀態在工作磁碟上，不能有兩份 |
| `8443`、`8444` 用 `aws_acm_certificate.devices`（`server.*`），`8445` 用 `aws_acm_certificate.app`（`app-server.*`）；trust store 只屬於 `8443`（`tests/certificates.tftest.hcl`） | 換 app 憑證不會牽動裝置入口 |
| 沒設 `garmin` 時沒有 loader；設了之後，loader 是排程的一次性任務，只開遙測庫，有自己的任務角色（只能讀 raw 前綴、讀寫 Garmin 堆疊的名冊與 token），排程角色只能啟動這一個 task definition；`garmin.region` 與 `region` 不同時被拒絕 | 穿戴資料的 loader 不放大任何服務的權限 |
| 沒設 `risk_forecast` 時沒有預測任務與模型的 bucket；設了之後，任務的指令只在給了 `min_history_days` 時放寬歷史，模型檔位置就是上傳的物件，任務角色只有對那一個物件的 `s3:GetObject`，bucket 不公開且只接受 TLS，排程每天早上 7 點（台北）跑 task definition 自己的指令，`run-task.sh risk` 跑同一個；`min_history_days` 不是 1 以上的整數時被拒絕 | 受限的模型檔只給讀它的任務 |
| `image_tag` 必填，`allowed_query_cidrs` 檢查格式 | 輸入檢查 |

共 28 項（`aws.tftest.hcl` 25 項、`certificates.tftest.hcl` 3 項）。

憑證的簽發與預檢另有一支 shell 測試，需要 Docker（用已拉過的 `smallstep/step-ca` 映像）與 openssl，不需要網路或 AWS：

```bash
bash tests/server-cert.sh
```

它用 `bootstrap-pki.sh` 建一個拋棄式 CA，再以不同的網域與區域呼叫 `renew-server-cert.sh`，確認新憑證含新的 SAN、以舊的根驗得過，根、中繼、`client-ca.pem` 與裝置憑證在簽發前後的 SHA-256 完全相同，舊檔有備份、權限是 `0600`；並確認預檢會拒絕缺名稱、將到期、金鑰不符、trust bundle 缺根或缺中繼、別家 CA 簽的與已過期的憑證。

另有：`bootstrap-pki.sh` 實際產出的檔案通過 tflint 的 ACM 憑證格式檢查，並用這些檔案與 `ecs.tf` 的 `ca_script`（手動複製同一段指令）跑起 step-ca 容器，`step ca health` 回 `ok`。

**離線測試涵蓋不到的部分**（需要真實 AWS）：CloudFront VPC origin 到內部 ALB 的實際連通、IAM 權限是否足夠、`admin` 任務實際取得 task role 的憑證、`CreateSecret` 的資源層級授權（`<name>/issued/*`）、Grafana 的 `GetQueryResults` 只對日誌群組授權時儀表板的日誌面板是否照常執行（依 AWS 文件的資源類型設定）、ALB 的 mTLS 與 trust store 實際行為、與 Pi 實機的端到端。結果見下一節。

## 已在 AWS 上驗證

2026-12-12，雪梨（`ap-southeast-2`）：

- `apply` 建立 102 個資源（免費方案要設 `control_db_backup_days = 1`，見上方部署步驟）；五個服務與三個 ALB 目標群組 healthy；`run-task.sh migrate` 建好兩個資料庫的 schema。
- Garmin loader 手動執行：`wearable load` 讀入 receiver 寫的 8 個物件，全部入庫，沒有未授權、拒收或讀不了的物件；`wearable refresh-tokens` 回 `refreshed 0, failed 0`（沒有快到期的 token）。
- 每小時的 `load` 排程自動執行：CloudTrail 記錄 `telehealth-wearable-scheduler` 角色在 08:52、09:52、10:52（UTC）各啟動一次任務。三次分別載入前一小時 receiver 新寫的物件（4、0、4 個），日誌同樣沒有未授權、拒收或讀不了的物件。
- 每日的 `refresh-tokens` 排程**還沒在排程觸發下跑成功**。排程在 07:51 UTC 建立，排程角色 07:52 起了兩個任務（`[INFERENCE]` 兩個排程建立時各觸發一次），當時遙測主機還在初始化，兩個任務在 CloudWatch Logs 都沒有輸出，ECS 已不保留停止原因。下一次觸發是 12/13 約 07:52 UTC，看 `/telehealth` 的 `wearable/` 日誌串流。

2026-12-13，同一個堆疊加上 Grafana（`grafana.tf`，26 個新增資源）：經 CloudFront 預設網址（HTTP 301 轉 HTTPS）開啟，未登入與錯誤密碼回 `401`，資料來源 `Database Connection OK`，儀表板「Telehealth 遙測」載入，經資料來源查 `telemetry_point` 有資料，查 `batch_payload`、`wearable_sample` 回 `permission denied`。同日加上 Garmin 與 CloudWatch：新增 `grafana_task` 角色（3 個新增、1 個替換：Grafana 的 task definition），`grafana_ro` 另外取得兩個歸屬視圖的 `SELECT`；CloudWatch 資料來源健康檢查通過（指標與日誌 API 都查得到），三份儀表板載入，Garmin 儀表板的 8 個查詢都回資料（兩位參與者的心率、睡眠各 2 筆），ECS 指標與 Logs Insights 查詢回資料，`wearable_sample` 基底表仍回 `permission denied`。

以上是 origin/main 的設計（Grafana 以手工建立的 `grafana_ro` 連遙測庫、Grafana 預設直接用 Docker Hub 映像）的結果；合併後的設計換掉了這些，見下一小節。

當時還沒驗證 ALB 的 mTLS 與 trust store 實際行為，以及與 Pi 實機的端到端；之後的結果見下面兩個小節。

### 合併後在 AWS 上驗證（2026-12-14）

從 origin/main 的版本升級，映像標籤 `8000661c39b8`（兩個映像）。以下都是對真實帳號與真實資料跑的結果，不是離線測試。

| 項目 | 結果 |
|---|---|
| 升級流程 | 依上面的步驟：`apply`（`service_desired_count=0`）、`./run-task.sh migrate`（52 秒）、再 `apply`。第一次 `apply` 在 Grafana 服務失敗一次：ECS 在「可用區再平衡」開著時拒絕 `deployment_maximum_percent = 100`，已在 `grafana.tf` 把 `availability_zone_rebalancing` 設為 `DISABLED` 並由離線測試檢查。`migrate` 套用遙測庫 `006` 到 `009` 與控制庫 `005`、`006`，兩個庫都開了 `telehealth_reader` 的登入。ingest 與 device 停了約 4 分鐘（20:33:41 到 20:37 UTC），之後六個服務與五個 ALB 目標群組都 healthy，Pi 沒有重新配對，`uno-01` 的新樣本繼續入庫。升級後 `terraform plan` 沒有差異。 |
| 憑證與 listener | `8445` 送出 `app-server.crt`（指紋與檔案相同，以 `.pki/root_ca.crt` 驗證通過）；`8443`、`8444` 仍送出 `server.crt`。這是 ACM 第一次匯入 `app` 憑證與新 listener。 |
| Query API | 以 `admin issue-query-token` 發出的 token：`/api/metrics`、`/api/overview` 回 `200` 與真實資料；沒帶 token 或帶錯的 token 回 `401`；`8445` 上的 `/healthz` 回 `404`（只路由 `/api/*`）。 |
| token 不進日誌 | 發 token 的任務角色只對 `telehealth/issued/*` 建立了 secret（Secrets Manager 前綴權限在 ECS 任務角色下可用）。發 token 之後查最近 30 分鐘，服務日誌群組（2,971 筆）與 `/telehealth-admin`（7 筆）都沒有出現這個 token；讀完即刪 secret，並已撤銷這個 token。`./register-pi.sh --claim-only --reporter rp-001` 端到端跑通，沒有遺留 secret。 |
| Grafana 入口 | CloudFront 網址：未登入與錯誤密碼回 `401`；`/api/health` 回 Grafana 13.3.2；資料來源 `telemetry`、`control`、`cloudwatch` 都回 OK；8 張儀表板（5 張 Track A、3 張 AWS）都載入。 |
| 儀表板查詢 | 42 條 SQL 面板查詢都以 `telehealth_reader` 跑成功（`uno-01` 的溫度 7 日 2,017 列；Garmin 儀表板選有資料的參與者時 8 個面板都有列）；43 個 CloudWatch 查詢都跑成功並回傳資料框；ALB 選單的 `ConsumedLCUs` 探索列出裝置 ALB（也列出 Grafana 的 ALB，被選單的 regex 濾掉）。 |
| Grafana 的日誌權限 | Logs Insights 對 `/telehealth` 回傳資料列，對 `/telehealth-admin` 回 `AccessDeniedException`（`StartQuery`）：`StartQuery` 與 `GetQueryResults` 限定日誌群組的政策在真實帳號可用。 |
| 唯讀角色 | 經 Grafana 對 `batch_payload`、`batch_receipt`、`wearable_sample`、`wearable_link`、`claim`、`query_token`、`reporter_certificate` 下 `SELECT` 都回 `permission denied`；兩個歸屬視圖、`telemetry_point`、`device_presence` 可讀。`grafana_ro` 已被 migration 008 移除。 |
| Garmin loader | 升級後的第一次每小時排程（20:52 UTC，新映像、新 task definition）跑完：`objects 0, loaded 0, unauthorized records 0, rejected records 0, unreadable objects 0`（這個小時沒有新物件）。 |
| 舊日誌裡的 token | 升級前 `/telehealth` 有 4 個一次性任務的日誌串流含 origin/main 版本印出的明文 claim token：已刪除這 4 個串流（再搜尋沒有 `claim_token`），並對 `rp-001` 作廢 2 個尚未使用的 claim，`rp-002` 沒有。 |

沒有驗證：ALB 對重複的 `X-Amzn-Mtls-Clientcert-*` 標頭的行為；每日 `refresh-tokens` 排程在新映像上的首次觸發；Grafana 以外的使用者登入流程（只驗了 admin）；CloudFront 前的 WAF 與來源限制（沒做）。

### 實機 Pi 在 AWS 上運作（2026-12-20 查詢）

以 Grafana 的唯讀資料來源（`telehealth_reader`）查兩個庫，費用以 Cost Explorer 與 `aws freetier get-account-plan-state` 查。

| 項目 | 結果 |
|---|---|
| 配對與 mTLS 上報 | `rp-001`（`uno-01`）2026-12-13 10:01 UTC、`rp-002`（`uno-002`）17:45 UTC 登記，之後都經 `8443` 持續上報；`telemetry_point` 約 1,120 萬列、3.8 GB，其中約 95% 來自 `uno-01` 兩段取樣過快的期間（見 [Roadmap](../../../../docs/track-a/roadmap.md#現況與前提)）。 |
| 憑證更新 | 用戶端憑證效期 168 小時，兩台都在效期過半時自動更新：到期時間 `rp-001` 2026-12-27 10:12 UTC、`rp-002` 2026-12-24 05:50 UTC。 |
| Heartbeat 與配置 | `device_presence` 兩台的已套用配置都等於期望配置（`edge-default-v1`），待傳批次 0。正式環境沒有開過回補請求。 |
| 告警 | 8 條規則都在評估；`rp-002` 失聯時「Pi 失聯」轉為 firing。通知政策的接收者是 `empty`，沒有聯絡點，所以不會送出通知。 |
| 新儀表板 | 「每日脈絡」5 個面板、「自由比較」3 個面板，以兩台 UNO 與兩位參與者的資料查詢，都在 1.1 秒內回傳。 |
| Garmin | 兩位參與者 2026-12-12 至 12-20 的資料都已入庫；loader 共載入 427 個物件，1 筆衝突。 |
| 費用 | 用量費用（`RECORD_TYPE=Usage`）2026-12-11 至 12-20 共 US$43.42（12/20 未結算完），12/14 起每日約 US$5.81，與上方[費用](#費用)的推算相符；最大項依序是 ECS、負載平衡器、VPC（公網 IPv4）與 RDS。全數由免費方案的抵免額扣抵，實付 US$0；12/20 抵免額剩 US$136.58。 |

沒有驗證：ALB 對重複憑證標頭的行為、正式環境的回補路徑、撤銷。

## 已知限制

- **state 含敏感值。** 兩個資料庫密碼、唯讀角色（`reader-password`）與 Grafana 管理員的密碼、ACM 的私鑰（`aws_acm_certificate` 沒有 write-only 形式）在 state 內。state 放在你建的 S3 bucket（key `aws/terraform.tfstate`，與 `deploy/garmin` 同一個 bucket：加密、有版本、`use_lockfile` 鎖定），不要提交本機 state；本機執行前先 `export AWS_PROFILE=telehealth`。CA 的金鑰是 write-only，不在 state；更換 `.pki/` 的內容後要把 `pki_version` 加一，因為 Terraform 看不到 write-only 值的變化。
- **單點。** 單可用區、單一遙測主機。主機故障時收件回 `503`，Pi 會重送；資料在 EBS 上，換主機（`terraform taint aws_instance.telemetry`）後掛回。沒有 PITR；遙測庫只有每日 EBS 快照，該快照不保證資料庫一致（崩潰一致，PostgreSQL 可由 WAL 復原）。
- **沒有 CRL 與告警。** Grafana 是使用者前端（見 [`grafana`](../../grafana/README.md)）；日誌與指標看 CloudWatch Logs 與 Grafana 的 AWS 儀表板。撤銷靠停用 reporter（見[裝置身分](../../README.md#裝置身分)）。
- **Grafana 前面只有登入這一道門。** 沒有 WAF、IP 白名單或 MFA；CloudFront 的網址是公開的。要限制，在 CloudFront 前加 WAF，或改用 Cognito／OIDC 登入（都沒做）。
- **日誌量隨裝置數線性增加，成本也是。** ingest 與 device 的日誌幾乎全是 uvicorn 對每個請求寫的存取日誌（本機實測，一個正常請求一行）；ALB 已經有請求數與狀態碼，這些行主要是用量。以 roadmap 的容量假設（每台每分鐘一個批次與一次 heartbeat）估，10,000 台約 2,880 萬行、約 2.6 GB 每日（每行約 90 位元組，估算值，沒有量過）。要降低就關掉存取日誌（`uvicorn.run(..., access_log=False)`），代價是本機 compose 也看不到逐請求的行；「AWS 服務與日誌」的日誌區可看目前的量與其中存取行的占比。`log_retention_days` 預設 7 日。
- **Grafana 的 UI 狀態不保存。** 使用者與設定在工作重啟後消失，要長期保存得改用 EFS 或外部資料庫（沒做）。只跑 1 份，換版時先停舊任務再起新任務，所以換版期間 Grafana 短暫不可用。管理員密碼是 Terraform 產生的隨機字串，存在 state 與 Secrets Manager 裡。
- **Grafana 是跨租戶的營運主控台，RDS 控制庫上的唯讀角色擋不住 advisory lock。** 能登入 Grafana 的人（Viewer 也是）可以對兩個庫下任意 SELECT（唯讀角色能讀的範圍），讀到所有租戶；要依租戶限定的用戶端只能用 Query API。advisory lock 要 superuser 才撤銷得掉：遙測庫（EC2 上的 TimescaleDB，`POSTGRES_USER` 是 superuser）由 `migrate` 撤銷了；RDS 的 master 不是 superuser（沒在真實 RDS 驗證，本機用非 superuser 的資料庫擁有者確認過 `migrate` 跑得完、撤銷被略過、唯讀角色仍取得到），所以控制庫上唯讀連線仍取得到。advisory lock 與一般的表鎖、行鎖共用伺服器的同一個鎖表，所以該連線可以把整台控制庫的共用鎖容量用盡（本機實測 `out of shared memory`，連新連線都失敗），這個情境沒有被擋下，也沒有測試。應用程式自己的協調鎖（`migrate`、收件、對帳）改成唯讀角色沒有權限的表與行，所以不會被它卡住（測試確認），但那不等於它不能讓控制庫不可用。要排除，Grafana 的控制庫資料來源得指到唯讀副本（沒做），或限制誰能登入 Grafana。Grafana 的 `connMaxLifetime` 只限制連線的重複使用，不會中止正在執行的連線。細節見[瀏覽器前端與 Query API](../../README.md#瀏覽器前端與-query-api)。
- **已部署過 origin/main 版本的環境，要作廢舊版寫進日誌的 token。** 舊版 `run-task.sh` 把 `admin claim` 的輸出（含 token）寫進服務日誌群組 `/<name>`（Grafana 的舊角色讀得到），目前的版本在 `/<name>-admin` 且不含 token。刪掉日誌不會讓外洩的 token 失效，兩件都要做；沒有部署過就不受影響：
  1. 刪掉舊日誌串流：`aws logs describe-log-streams --log-group-name /<name> --log-stream-name-prefix ingest/ingest/ --query 'logStreams[].logStreamName' --output text | tr '\t' '\n' | while read -r s; do aws logs delete-log-stream --log-group-name /<name> --log-stream-name "$s"; done`（一次性任務的串流前綴依 task definition 的容器名稱）。
  2. 作廢還沒用掉的 claim：`./run-task.sh admin status` 列出 reporter，對每一個 `./run-task.sh admin revoke-claims <reporter_id>`；已兌換的 claim 本來就不能再用。需要時再 `admin claim` 重發。
- **區域固定在雪梨。** 帳號所屬平台把 project 綁在雪梨，無法啟用台北（`ap-east-2`）。資料因此存放在澳洲，不在台灣；[供應商選擇](../../../../docs/track-a/cloud-selection.md#區域與資料位置)記錄了這個決定。
- **映像標籤不可變。** 每次改程式都要新標籤；`push-image.sh` 依 git 狀態與尚未追蹤的檔案內容產生，兩個映像用同一個標籤，已推過的那個會略過，所以中途失敗可以直接重跑。
