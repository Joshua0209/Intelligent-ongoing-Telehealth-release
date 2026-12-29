# Track A 雲端：Garmin 穿戴資料的 receiver 堆疊（Terraform）

[Garmin 穿戴資料設計](../../../../docs/track-a/garmin-design.md)路徑 A（Health API push）在 AWS 上收資料的部分：同意頁與 OAuth callback、push receiver、授權名冊、原始物件。資料入庫的 loader 是 [C5](../aws/README.md) 的排程任務（`wearable.tf`），因為它要 C5 的叢集與資料庫；這個堆疊與 C5 分開部署，各有自己的 state。

**狀態。** Python 測試（moto 模擬 DynamoDB、S3、Secrets Manager，真實 TimescaleDB）、`terraform validate` 與 mock provider 的離線測試通過。**完整版已在 2026-12-12 部署到 `ap-southeast-2`**（先前只有第一版的最小 callback）：實測 callback 帶無效 `state` 回 `400`、同意頁回 `200`、錯的 push token 回 `403`；loader 在 C5（2026-12-12 也已部署到雪梨，已確認每小時的排程自動入庫，見 [C5 的驗證紀錄](../aws/README.md#已在-aws-上驗證)）；已用一個真實 Garmin 帳號授權成功（2026-12-12）並收到 `userPermissionsChange` 通知與資料 push（`dailies`、`epochs`、`stressDetails`、`allDayRespiration`，已寫進 S3）。redirect URL 是 `https://<api-id>.execute-api.ap-southeast-2.amazonaws.com/garmin/callback`；第一版實測帶 `code` 回 `503`、帶 `error` 回 `200`、都沒有回 `400`，回應帶 `no-store` 與 `no-referrer`，CloudWatch Logs 裡找不到測試用的 `code`；40 個並發請求中有一部分回 `429`，限流有效。Garmin app「Intelligent Ongoing Telehealth」已用這個網址建立，狀態為 Approved。

**區域與隱私權政策。** 這個堆疊與 [C5](../aws/README.md) 都在雪梨（帳號所屬平台把 project 綁在雪梨，也無法啟用台北區域），redirect URL 又含 API ID、不能換 API。receiver 把健康資料存在雪梨的 S3 與 DynamoDB，loader 在同一區域把它寫進遙測庫，沒有跨區域流量。[隱私權政策](../../../../docs/track-a/privacy-policy.md)寫「資料在澳洲（雪梨）處理與保存」，與此一致。`terraform apply` 已把最小版 callback 換成完整的 receiver，redirect URL 沒變。

```mermaid
flowchart LR
  P["參與者瀏覽器"] -->|"GET、POST /garmin/connect"| API["API Gateway HTTP API（$default stage，限流）"]
  P -->|"Garmin 同意後 GET /garmin/callback"| API
  G["Garmin Connect"] -->|"POST /garmin/push/{token}"| API
  API --> CB["Lambda callback"]
  API --> RX["Lambda receiver"]
  CB --> D[("DynamoDB 授權名冊")]
  CB --> SM["Secrets Manager：Garmin client、token"]
  RX --> D
  RX -->|"PutObject，成功才回 200"| S3[("S3 raw/garmin/，30 天到期")]
  RX --> SM
  S3 --> L["loader（C5 的排程任務）"]
  D --> L
```

## 路由

| 路由 | 做什麼 |
|---|---|
| `GET /garmin/connect` | 同意頁：寫明收哪些資料、怎麼退出，要參與者輸入研究團隊發的登錄碼。 |
| `POST /garmin/connect` | 檢查登錄碼（不使用它），把 PKCE verifier 存進名冊（15 分鐘、只能用一次），導向 Garmin 的同意畫面。登錄碼無效就不會到 Garmin。 |
| `GET /garmin/callback` | 驗證 `state` 的格式與它綁定的瀏覽器 cookie（同意頁設的 `__Host-garmin_flow`，只存雜湊；把同意連結轉給別人，他核准後不會被連到寄件者的參與者），換 token，讀 Garmin `userId` 與權限。沒有 `HEALTH_EXPORT` 或登錄碼已被用掉就立即向 Garmin 解除註冊；否則先存 token，再在同一個交易內用掉登錄碼並建立授權期間（所以有期間就一定有 token，登錄碼被拒時再把 token 刪掉）。使用者拒絕授權回 `200`，沒有 `code` 或 `error` 回 `400`。授權碼、`state`、token 不出現在回應與日誌。 |
| `POST /garmin/push/{token}` | Garmin 的 push。來源 IP 不在 Garmin 公布的網段或路徑 token 不符回 `403`；本文過大 `413`、不是 JSON 或記錄缺少 `userId`／時間（含不可能的時間值）`400`（兩者都記 `ALARM`，因為 Garmin 會重送 7 天然後遺失）；名冊讀不到且快取過期 `503`；其餘只把量測區間與授權期間重疊的記錄寫進 S3 後回 `200`，未授權的記錄與政策沒列的 summary 類型只計數、不保存。Lambda 的 6 MB 事件上限在函式之前就擋下更大的 push，那不會是 `413`：由 API 的 5xx 警報涵蓋。 |

所有回應都帶 `cache-control: no-store` 與 `referrer-policy: no-referrer`。stage 不開存取日誌：callback 的網址含授權碼，push 的網址含路徑 token。

## 部署

前置：AWS 認證（`aws sts get-caller-identity` 可用，登入見下）、Terraform 1.11 以上、已決定區域（見上）。

```bash
aws login                             # 開瀏覽器登入；需要 AWS CLI 2.32 以上，帳號是 state bucket 所在的那個
aws sts get-caller-identity           # 確認帳號

cd track-a/cloud/deploy/garmin
# STATE_BUCKET 與 AWS_REGION：見 ../aws/README.md「準備 Terraform state」
terraform init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION"
# 隱私權政策的網址不寫進 repo：用環境變數傳，同意頁會連到它
export TF_VAR_privacy_policy_url='<公開的政策頁網址>'
terraform plan                        # 先看：API Gateway 的 API 不能被替換（會換掉 redirect URL）；不要用 -out 再 apply 那個計畫
terraform apply
terraform output redirect_url         # Garmin app 的 redirect URL，與先前已登記的相同
terraform output -json secrets        # 兩個 secret 的名稱
```

從最小版升級時，`terraform apply` 若吃 `plan -out` 存的計畫，會在 callback Lambda 報 `Provider produced inconsistent final plan`（`.environment: block count changed from 0 to 1`，AWS provider 6.75 的問題：environment 的值依賴還沒建立的 secret）。這時其他資源已經建好，直接再跑一次不帶計畫檔的 `terraform apply` 即可，2026-12-12 就是這樣收斂的。secret 沒放值之前，callback 與同意頁回 `503`（讀不到 client secret，fail closed），push 路由回 `403`。

Terraform 不經手 secret 的值，由操作者放進去：

```bash
# Garmin app 的 client ID 與 secret（Garmin 開發者入口，Starter 每個帳號一組）
aws secretsmanager put-secret-value --secret-id telehealth-garmin/client \
  --secret-string '{"client_id": "<id>", "client_secret": "<secret>"}'
# push 網址的路徑 token：一個夠長的隨機字串。沒有值時 receiver 對所有 push 回 503。
aws secretsmanager put-secret-value --secret-id telehealth-garmin/push-token \
  --secret-string "$(openssl rand -hex 24)"
```

登記 Garmin 端：在 [endpoint 設定工具](https://apis.garmin.com/tools/endpoints)為 Health API 的 15 種 summary（`dailies`、`epochs`、`sleeps`、`bodyComps`、`stressDetails`、`userMetrics`、`pulseox`、`allDayRespiration`、`healthSnapshot`、`hrv`、`bloodPressures`、`skinTemp`、`nutrition`、`hydration`、`breathingVariations`，隱私權政策都有列）與 Activity API 的四種（`activities`、`activityDetails`、`manuallyUpdatedActivities`、`moveIQActivities`），以及 `deregistrations`、`userPermissionsChange` 啟用 push；`activityFiles` 不要啟用（只是 24 小時內只能下載一次的網址，receiver 會丟棄，而 `activityDetails` 已含 GPS 軌跡與全部感測資料），網址都填 `terraform output push_url_template` 的結果，把 `<token>` 換成上面的 token。其他類型不要啟用；啟用了 receiver 也會丟棄。要先收到通知再接上 receiver 時，用 On Hold（設計文件第 4 節）。

核對（網址換成實際的）：

```bash
curl -i "$(terraform output -raw redirect_url)?code=test"      # 400：沒有有效的 state
curl -i "$(terraform output -raw connect_url)"                  # 200：同意頁
curl -i -X POST "https://<api>/garmin/push/wrong"               # 403：來源或 token 不符
```

## 營運

```bash
export AWS_DEFAULT_REGION=ap-southeast-2 TELEHEALTH_WEARABLE_TABLE=... TELEHEALTH_WEARABLE_TOKEN_PREFIX=...
# 名稱都在 `terraform output -json loader`
telehealth-cloud wearable issue-code --participant p-07 --deployment install-042   # 登錄碼只顯示一次
```

把同意頁網址（`connect_url`）與登錄碼給參與者。`load`、`refresh-tokens` 與 `withdraw`（要連遙測庫）由 C5 的排程任務與 `run-task.sh wearable ...` 執行，也可以在能連到資料庫、有 AWS 認證的地方直接跑（例如對本機 compose）。退出研究：`withdraw --participant p-07 --keep-data` 或 `--delete-data`，兩者必須擇一（依同意書）。它結束該參與者的期間、撤銷未用的登錄碼、向 Garmin 解除註冊並刪 token；`--delete-data` 另外先把帳號標為 purged（之後晚到的資料也不收、不載入），等 120 秒讓 receiver 的快取過期，再刪 S3 物件與資料庫列。解除註冊失敗或有物件刪不掉時指令以非零結束，可以重跑。

## 不能重建 API

redirect URL 內含 API 的 ID（`https://<api-id>.execute-api.ap-southeast-2.amazonaws.com/garmin/callback`），API 重建就換網址。`aws_apigatewayv2_api` 設了 `prevent_destroy`，所以 `terraform destroy` 會失敗，這是刻意的。名冊表也開了刪除保護與 point-in-time recovery，因為它是同意的紀錄。

- **保管 state。** state 放在同一個帳號的 S3 bucket（[建立方式](../aws/README.md#準備-terraform-state)，key 是 `garmin/terraform.tfstate`），已開啟 versioning、SSE-S3 加密、封鎖公開存取，並拒絕非 TLS 存取，用 `use_lockfile` 鎖定。bucket 是手動建立的，不由這個 stack 管理。state 遺失後 Terraform 無法再管理這個 API（可以 `terraform import` 接回）。
- 真的要拆，先確認 Garmin app 已改用其他網址或不再使用，再移除 `prevent_destroy` 與 `deletion_protection_enabled`。

## 費用

API Gateway、Lambda、S3、DynamoDB（隨用隨付）與 CloudWatch Logs 合計估計每月不到 US$1；Secrets Manager 每個 secret 每月約 US$0.40（兩個固定，加每位參與者一個 token），依牌價推算，沒有實際試算。兩條限流（`throttle_rate_per_s`、`push_throttle_rate_per_s`）限制被大量請求時的費用。

## 本機驗證

```bash
cd track-a/cloud && pip install -e '.[dev]' && pytest tests/test_garmin_*.py tests/test_wearable_*.py   # 需要 TimescaleDB，見上層 README
cd deploy/garmin && terraform init -backend=false && terraform validate && terraform test
docker run --rm -v "$PWD:/data" -w /data --entrypoint /bin/sh ghcr.io/terraform-linters/tflint:latest -c 'tflint --init && tflint'
```

AWS provider 在 Terraform 測試是 mock，不連 AWS；Lambda 套件用真的 archive provider 建。

| 檢查 | 目的 |
|---|---|
| redirect URL 等於 API 位址加 callback 路徑，`$default` stage 沒有前綴；callback 的 `REDIRECT_URI` 與輸出相同 | 填進 Garmin 的網址確實打得到 callback，換 token 時送的也是同一個 |
| 每條路由只能呼叫自己的函式；push 路由的 source ARN 以 `*` 取代 `{token}`（API Gateway 依實際路徑授權，寫死 `{token}` 會讓每一個 push 在進函式前就被拒）；receiver 只能 `PutObject` 到 `raw/garmin/*`，不能讀、列、刪，只能刪 token，DynamoDB 只到 `link#garmin_health#*`；callback 只讀 Garmin client secret | 最小權限，被攻破的 receiver 讀不到健康資料，也碰不到登錄碼與授權中的狀態 |
| stage 沒有存取日誌、有限流，push 路由有自己的限流 | 授權碼與路徑 token 不進日誌；限制費用 |
| bucket 封鎖公開存取、加密、拒絕非 TLS、30 天到期（超過 30 天的設定被拒） | 與隱私權政策一致 |
| 名冊有刪除保護與 PITR，鍵與 TTL 屬性與程式一致 | 同意紀錄不會被誤刪 |
| receiver 拿到 Garmin 的七個網段（空清單被拒）；`ALARM` 日誌與 API 的 5xx 觸發警報 | 不被 Garmin 以外的來源呼叫；無法保存或進不了函式的 push 有人知道 |
| `tests/test_garmin_lambda_package.py`：打包進 Lambda 的 `garmin_*.py` 只匯入標準函式庫、boto3 與彼此 | Lambda 執行環境沒有其他套件，缺了只會在 AWS 冷啟動時失敗 |

## 已知限制

- **解除註冊通知沒有時間。** callback 自己呼叫的 `DELETE /user/registration` 也會產生通知；參與者在通知送達前重新授權成功（通常只有 receiver 回 `503` 時才發生），新的期間會被舊通知結束。窗口很窄，期間被結束後重新授權即可。
- **公開入口擋不住灌流量。** HTTP API 沒有來源網段過濾也不能掛 WAF，網段與路徑 token 的檢查在函式內；持續灌 push 路由會用掉它的限流，Garmin 的 push 得到 `429` 並依每小時重送。要改善得換 REST API 或前面放 CloudFront 加 WAF。
- **記錄整筆保留。** 與授權期間重疊的記錄連同期間之外的偏移量（例如授權前同一天的心率）原樣存在 S3 與 `wearable_summary.record`；分析只讀 `wearable_*_attributed`／`wearable_sleep_effective` 視圖。
- **名冊的 IAM 範圍。** 只有 receiver 限制在 `link#garmin_health#*`（`dynamodb:LeadingKeys`）；callback 要讀寫登錄碼與授權狀態，loader 要掃描，兩者的範圍是整張表。C5 的 loader 任務角色另有 `dynamodb:DeleteItem`，限在 `code#*`，用來在退出時撤銷未用的登錄碼。
- **長活動的明細可能超過上限。** `activityDetails` 每秒可有一個樣本、最長 24 小時；單一 push 超過 6 MB（約數小時的高頻活動）時，在函式之前就被擋下，Garmin 重送 7 天後遺失，由 API 的 5xx 警報涵蓋。這時活動的摘要（`activities`）仍會收到。
- **Lambda 並發。** 帳號的並發上限很低時（第一版實測疑似 10），同時到達的 push 與頁面請求會被節流，Garmin 依每小時重送。

**已用真實帳號驗證**（2026-12-12）：Garmin 的 token 端點接受表單參數形式的 client ID 與 secret；Garmin 保留 push 網址的路徑 token，來源通過網段檢查（授權後約 5 秒收到 `userPermissionsChange`）；callback 的權限足以存 token 與建立期間；receiver 的權限足以寫 S3，四個物件解碼無誤。第一次授權時 Garmin 回 `403`，同一個帳號重試後成功；Garmin 文件把 403 定義為「User Access Token 未知」，`[INFERENCE]` 是剛發出的 token 在 Wellness API 還查不到，所以 callback 對 `user/id` 與 `user/permissions` 遇到 403 最多重試三次（等 1、2、4 秒），授權碼交換不重試（授權碼只能用一次）。日誌現在會記下失敗的呼叫與狀態碼，要確認這個推論，需要另一個從沒授權過的帳號再試一次。

**還沒驗證：** 拒絕授權時導回的參數、同一 epoch 的各活動記錄是否在同一次 push 送達（設計文件 2.3、第 5 節；目前只收到一筆 240 秒的 epoch）。loader 入庫已在雪梨的 C5 上驗證，見[設計文件第 5 節](../../../../docs/track-a/garmin-design.md#5-下一步與驗證紀錄)。
