# Track A：隔天靜息心率預測的營運說明

[Garmin 穿戴資料](garmin-design.md) · [Cloud](cloud-design.md) · [Grafana](../../track-a/cloud/grafana/README.md) · [系統設計](system-design.md)

每天排程預測參與者隔天的靜息心率（RHR）：在自己的系統裡讀遙測庫、算、存回遙測庫。2026-12-23 在 AWS 上線，每天 07:00（台北）執行，用的是[短窗口模型](#換成短窗口模型)；展示結束後，線上環境停在 2026-12-24 18:00。這份是排程與模型檔的營運說明。**示意用，不是診斷，也不是醫療建議。**

預測的是隔天 RHR 的整個分布；模型檔的格式（`risk-model.v2`）、預測的表與讀它的視圖，以及圖怎麼畫，由[分布預測的設計](risk-distribution.md)定義。這一份是營運說明：輸入怎麼讀、`wearable predict` 指令、模型檔放哪、排程、隱私依據。

## 隱私政策：為什麼可以對真實資料跑

[隱私政策](privacy-policy.md#artificial-intelligence)以「Garmin 資料是否交給第三方」為判斷標準（2026-12-18 改版）。預測在我們自己的系統裡算：讀遙測庫、寫回遙測庫，跑在託管於 AWS 的 Fargate 任務上，而 AWS 已經是政策列出的唯一處理者。沒有任何 Garmin 資料或預測送到第三方服務，所以依政策可以進行，不需要另外取得同意。政策也寫明了模型做什麼、模型不是用 Garmin 資料訓練的、預測隨 Garmin 資料一起刪除。

前提是一切留在自己的系統裡。改用第三方的模型或服務（例如託管的推論 API）會把資料交給第三方，要重新評估：先改政策，再取得參與者明確同意。

模型檔由研究資料衍生，是受限輸出。2026-12-17 團隊同意把它放進 AWS 上的私有 bucket，限研究與 demo 使用，這個服務不用於實際照護（[AWS 上每天跑](#aws-上每天跑)）。

## 輸入怎麼讀

- 預測是批次工作，不在 Grafana、資料庫或瀏覽器裡算。
- 輸入只經由歸屬視圖讀（`telehealth_cloud/risk/predict.py` 的 `load_days`：`wearable_summary_attributed` 與 `wearable_sleep_effective`）：授權期間之外的值不會進到預測。不讀 `wearable_*` 基底表。
- 一天的資料要通過戴用檢查（值在 `wearable_decode.RANGES` 內）才算；範圍外的值是「未知」，不截斷。
- 特徵由 `telehealth_cloud/risk/features.py` 算（純 Python，共用映像沒有新增相依套件），和研究端的定義對齊由 `tests/fixtures/make_risk_features_parity.py` 的資料驗證。
- 寫回預測的工作要拿 loader 的鎖（`wearable_loader.exclusive`），與 `withdraw --delete-data` 不會交錯：刪除前寫的會被刪掉，刪除後不會又寫回。
- 不記錄每位參與者的預測或特徵；模型檔的錯誤訊息不引用檔案內容。

## 歷史很短時

**正規的做法是用短窗口重訓**（[換成短窗口模型](#換成短窗口模型)）：模型訓練時就只要幾天的資料，預測有驗證過的規則支持。下面是舊的、28 天窗口模型才用得到的放寬。

研究的規則要 28 天窗口裡至少 20 天有 RHR 才算得出個人基準，新參與者在這之前沒有預測，不是壞了。真實資料只有幾天時，概念驗證可以放寬（AWS 上設 `risk_forecast.min_history_days`）：

- **只用真的有的天**，不補假資料：補成「正常」等於斷言沒有資料的那幾天都很平常，會產生模型訓練時沒看過的輸入；補假資料進資料庫更不行，它會被歸屬視圖當成真的量測。
- 只能放寬，不能收緊：值必須在 1 到「模型訓練要求的天數 − 1」之間。
- 這樣的預測只能當示意：3 到 5 天的中位數很吵，沒有任何驗證支持它的準確度。**正式使用不要設。**
- 每一列都記 `history_days`（依據的天數）與 `trained_history_days`（模型訓練要求的天數）；讀預測的人看這兩個欄位就知道哪些列依據的天數不足，`wearable predict` 的輸出也會說有幾筆。真實資料超過要求的天數後，不加旗標就是研究的規則，新算出來的列不再被標記；之前標過的列保留當時的記錄。

模型用 Track B 的研究資料訓練；Garmin 的欄位定義與研究資料是否相同，**還沒驗證**。

## 模型檔

- 檔案由訓練資料衍生，和訓練資料一樣是受限輸出：**不提交**，執行時由路徑或 `s3://bucket/key` 交給工作（`telehealth_cloud/risk/forecast.py` 的 `load_artifact`，回傳解析後的 JSON，不檢查格式；格式由讀它的預測程式檢查）。
- 錯誤訊息不引用檔案內容。
- 只接受 `risk-model.v2`（格式見[分布預測的設計](risk-distribution.md)）；`load_forecaster` 讀檔並建出預測器，別的 `schema` 會被拒絕，錯誤訊息是 `not a risk-model.v2 model file`。
- 載入失敗（讀不到、不是 JSON、格式不符）時 `wearable predict` 以非零結束，不寫任何列。

## `wearable predict`

```bash
telehealth-cloud wearable predict --model /path/to/model.json [--as-of 2026-12-20] [--days 7] [--min-history-days 3]
```

- 不需要 AWS 名稱，只要資料庫連線；`--model` 也可以用 `TELEHEALTH_RISK_MODEL_FILE`（排程任務用這個）。
- 對每位有歸屬資料的參與者，預測最近 `--days` 個起點日（預設 7，結束在 `--as-of`），所以晚到或被更正的每日摘要會在下次執行時覆蓋舊的列；同一個 `model_id` 重跑覆蓋同一起點日的列，別的模型的列不動。起點日沒有被接受的 RHR 或歷史不足時略過，輸出的 `skipped` 就是這些天。
- **`--as-of` 的預設是 UTC 的今天。** 預測的目標日是起點日的隔天（`origin_date + 1`）。排程在台北早上 7 點跑，那時 UTC 還是前一天，所以最新一列的起點日是台北的昨天，目標日是台北的今天：目標日就是排程當天（台北）。在別的時間手動跑要自己用 `--as-of` 決定。
- 寫入與 `withdraw --delete-data` 共用 loader 的鎖，並確認授權名冊裡還有該使用者才寫，所以不會在刪除之後又寫回。

## 表與視圖

- `risk_distribution`（migration `017_risk_distribution.sql`）：鍵是 `(source, source_user_id, origin_date, model_id)`；欄位見[分布預測的設計](risk-distribution.md#資料表與視圖)。參與者退出並選 `--delete-data` 時與 `wearable_*` 一起刪除。
- `risk_distribution_attributed`：讀預測的唯一入口。歸屬規則：預測所據那一天的每日摘要區間，落在參與者的授權期間內才算他的（起點不早於期間的開始；期間已結束時，區間要在結束前開始也在結束前結束），跨過期間結束的是沒有人的；與 `wearable_summary_attributed` 同一條規則。不含 `source`、`source_user_id`、`origin_start_time`、`origin_duration_s` 與 `features`（模型的完整輸入）。`telehealth_reader` 只被授權讀這個視圖。

## 本機看示範（合成資料）

`telehealth-risk-demo` 在開發用的資料庫寫一位虛構的參與者（`demo-1`），用 `--model` 的模型（預設是測試用的合成模型檔 `tests/fixtures/risk_distribution_model.json`，在合成資料上擬合，只示範格式）預測最近 25 天。**資料與走勢全是編的**。

```bash
telehealth-cloud migrate
telehealth-risk-demo seed [--model model.json] [--days 100] [--forecast-days 25] [--min-history-days 3]   # 取代上一次的示範
telehealth-risk-demo remove                                                                                  # 刪除示範參與者與它的預測
# compose 的 db 公開在本機 5432：--database-url postgresql://telehealth:telehealth@127.0.0.1:5432/telehealth
```

- 只接受本機（`localhost`、`127.0.0.1`、unix socket）或 compose 的 `db`；其他主機一律拒絕，環境變數 `PGHOST` 也算。
- 只動示範使用者自己的列：不同步 `wearable_link`，也不替別人的資料預測。之後的真實 `wearable load` 會把授權名冊同步進 `wearable_link`，示範參與者不在名冊內，所以示範會隨之結束。
- 預設的模型檔在原始碼目錄的 `tests/`，所以從取出的倉庫跑（可編輯安裝）；用別的模型就給 `--model`。

## AWS 上每天跑

`deploy/aws` 設了 `risk_forecast` 變數才有（`risk.tf`，步驟見[部署的 README](../../track-a/cloud/deploy/aws/README.md#部署步驟)；變數名稱是部署設定，沿用）：

- `apply` 把 `model_file` 上傳到自己的私有 bucket（不公開、只接受 TLS）；檔案改了，下一次 `apply` 重新上傳。state 只記雜湊，不記內容。
- EventBridge Scheduler 每天早上 7 點（台北）起一次性 Fargate 任務，跑 `telehealth-cloud wearable predict`，模型檔位置由環境變數 `TELEHEALTH_RISK_MODEL_FILE=s3://…` 給。`predict` 以 UTC 日期為最後一個起點日，台北早上 7 點在 UTC 還是前一天，所以涵蓋剛結束的那天並重算之前六天（見[`wearable predict`](#wearable-predict)）；`model_file` 必須是 `risk-model.v2` 檔。
- 設了 `min_history_days`，任務的指令就多 `--min-history-days N`；不設就照研究的規則。
- 任務角色只能 `s3:GetObject` 那一個物件；資料庫只開遙測庫。loader 的角色沒有放寬。
- `./run-task.sh risk [option ...]` 立刻跑一次同樣的指令，例如 `apply` 之後不想等排程時。

模型檔由研究資料衍生，是受限輸出，原則上只放在 `.private/`；把它放進這個 bucket 是 2026-12-17 團隊為研究與 demo 同意的例外，見[隱私政策](#隱私政策為什麼可以對真實資料跑)。

### 為什麼不併進 loader 的排程

預測共用 loader 的 ECS 叢集，但有自己的 task definition，沒有加進 `wearable.tf` 的 `local.wearable_schedules`。原因是 ECS 的權限跟著 task definition 走：

- **loader 的 task role 權限很大**：讀與刪 Garmin 原始物件、寫參與者名冊、建立與刪除 OAuth token 的 secret。加進 `wearable_schedules` 就是用 loader 的 task definition 起任務，預測程式會帶著這些權限跑，雖然它一個都用不到，只需要遙測庫連線和讀模型檔。
- **反過來也一樣**：要讓 loader 的 task definition 讀得到模型檔，就得在 loader 的 role 加上這個 bucket 的讀取權。loader 每小時跑一次，從此也能讀受限的模型檔。
- 另開 task definition 後，預測任務的 role 只有一條 `s3:GetObject`（那一個物件），loader 的 role 一字未改。多的只是一個 task definition、兩個 IAM role 與一個排程，它們不常駐、不另計費；沒有新的叢集或服務。
- 開關也分開：`risk_forecast` 沒設就沒有預測的任何資源，不影響 loader。排程時間（台北早上 7 點）也有自己的時區設定。

### 換成短窗口模型

Wave 12 的模型要 28 天裡 20 天有 RHR、行為基準要 60 天裡 40 天，而真實資料 2026-12-12 才開始累積。[Wave 12 短窗口變體](../../track-b/rhr_distribution_short/README.md)用最近 7 天的滾動中位數（至少 5 天有值）做個人基準、前 14 天（至少 3 天）做行為基準重訓；窗口寫在模型檔的 `feature_params.spec`，雲端程式與映像不用改，也不用 `migrate`。

1. 在 Terra 取出這個變體所在的 branch，依[重訓與匯出](../../track-b/rhr_distribution_short/README.md#重訓與匯出授權環境terra)跑 `gate` → `tune` → `export`，得到 `.private/runs/<run_id>/risk_model_v2.json`（`model_id` 是 `lgbm-d1-short`）。
2. 把檔案拷到部署的電腦（不進 Git），tfvars 的 `risk_forecast.model_file` 指向它。
3. **不要設 `risk_forecast.min_history_days`**（如果之前為 28 天窗口的模型設過，就拿掉）。這個模型要 5 天的 RHR 才有預測；設成 1 到 4 還是合法的，會更早出預測，但那些列的依據天數少於模型訓練要求（`history_days` < `trained_history_days`），沒有驗證支持：這個模型訓練時最少 5 天，沒看過更少的。作者用同樣方法訓練、最少只要 1 天的前一版（v1.0，已作廢，沒有採用）量過，1、2、3、4 天時預測的期望值比基準低約 2.4、1.6、1.1、0.5 bpm；那是別的模型，不能直接套用到這個模型的 1 到 4 天，只說明不足的天數有可能偏很多。設成 5 以上會在載入模型時被拒絕，任務以非零結束、不寫任何列。
4. `terraform apply`（檔案雜湊變了就重新上傳，task definition 因指令少了一個參數而更新），然後 `./run-task.sh risk` 立刻重算最近 7 天。
5. 看 `wearable predict` 的輸出與 `risk_distribution_attributed`：RHR 累積滿 5 天的參與者應該有列，`history_days` 是依據的天數；不足 5 天的沒有列，`skipped` 會算進去，不是壞了。

- 新模型的 `model_id` 不同於舊的，兩者的列並存（主鍵含 `model_id`），不互相覆蓋；舊模型若從沒產生過列，沒有東西要清。
- 前幾天的預測依據仍然少：基準是 5 到 7 天的中位數，行為因子（步數、睡眠、壓力）要 3 天後才有，之前是缺值。作者用合成的平坦 RHR 序列量過這個模型（v1.1）：5 天以上期望值比基準低約 0.07 bpm，可忽略（只是合成序列上的量測，不是對真實資料的驗證）；`history_days` 讓讀的人看得出來。
- 「我自己最近的分佈（最多 28 天）」有幾列特徵就用幾列：模型要 5 天的 RHR 才有第一筆預測，之後每多一天多一列，最多 28 列；只有 1 到 2 列時它幾乎就是那一兩天的預測，「比平常高或低多少」會接近 0。一列都沒有（第一筆預測當天）才只有全體平均分佈。

### 換模型版本

1. 在授權環境（Terra）匯出新版本的模型檔，用新的執行編號，舊的執行不覆寫（匯出工具見[分布預測的設計](risk-distribution.md)）。
2. 把檔案拷到部署的電腦（不進 Git），tfvars 的 `risk_forecast.model_file` 指向它。
3. `terraform apply`：檔案的雜湊變了，物件會重新上傳；task definition 與映像都不用動。
4. `./run-task.sh risk` 立刻用新模型重算最近 7 天，或等隔天早上的排程。同一個 `model_id` 下，最近 7 天的列換成新版本，更早的列保留舊版本；要並排比較兩個模型，匯出時給新模型不同的 `model_id`。

## 還沒做

- 對真實 Garmin 資料的校準與驗證：線上只有兩位組員十餘天的紀錄，不足以檢驗。
- 對新參與者的獨立驗證：模型依時間切分訓練與測試，還要用 2026 年收集的資料檢驗。
