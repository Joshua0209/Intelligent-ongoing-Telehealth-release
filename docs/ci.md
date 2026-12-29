# CI

[`ci.yml`](../.github/workflows/ci.yml) 依這次變更的檔案決定要跑哪些檢查：先由 `plan` 讀 git 差異，其餘工作只在 plan 要求時才執行。pull request 看差異；推到 `main` 或 release 分支（`release/v*`，不含 `release/v1.0-cleanup` 這類帶後綴的工作分支）與手動執行則全部都跑，當作選測可能漏掉東西時的保險。

## 約定

- 實作放在 `track-a/`、`track-b/`，文件放在 `docs/`，CI 輔助程式放在 `tools/`。
- 軌道底下以元件為單位（`track-a/edge`、`track-a/firmware`、`track-a/cloud`、`track-b`）。每個元件自含 README、相依宣告與測試，不引用其他元件的程式碼。
- 一個元件對應一個可重用工作流程 `.github/workflows/_<軌道>-<元件>.yml`。`ci.yml` 呼叫它，日後的 e2e 與 CD 也呼叫同一份。

## 哪個變更跑哪個工作

| 工作 | 什麼時候跑 | 內容 |
|---|---|---|
| `leaks` | 每次 | gitleaks 逐一掃 PR 的每個 commit（後來刪掉的密鑰也抓得到）；推到 `main` 或 release 分支與手動執行時掃全部歷史。`tools/ci/check_paths.py` 擋下 `IOT/`、任何層級的 `.private/`、SQLite 資料庫、金鑰、`.env`、csv／parquet。 |
| `docs` | 有 `*.md` 變動，或任何檔案被刪除、改名 | `tools/ci/check_links.py`：相對連結與標題錨點是否存在。 |
| `workflows` | `.github/**` | actionlint。 |
| `tools` | `tools/**`、`ruff.toml` | `tools/ci` 的測試。 |
| `lint` | 任何 `.py`、`ruff.toml` | `ruff check`，只檢查不改格式。 |
| `edge` 測試 | `track-a/edge/**` | 只跑被變更影響的測試檔，Python 3.11 與 3.12 各一次，見下節。 |
| `edge` audit | `track-a/edge/pyproject.toml`、每次完整執行 | `pip-audit` 檢查解析後的相依套件。 |
| `firmware` build | `track-a/firmware/src/**`、`platformio.ini` | 編譯 `uno-fast` 與 `uno-field`。 |
| `firmware` wokwi project | `track-a/firmware/` 下非 Markdown 檔 | 不跑模擬，檢查 `diagram.json`、`wokwi.toml`、場景檔與韌體是否一致（腳位、建置環境、開機行、序列埠號）。 |
| `cloud` | `track-a/cloud/` 下非 Markdown 檔 | 以 `timescale/timescaledb` 服務容器跑 pytest（Python 3.12），含中止 Ingest 與並行重送的驗收測試；沒有資料庫時測試失敗而不是略過。 |
| `experiments` | `track-b/**` 下非 Markdown 檔 | 獨立環境（`track-b/requirements.txt`）執行共用程式與各預測實驗的合成測試；不讀取 `IOT/` 或現有 `.private/`。新模組須把無資料指令加入 `_track-b-experiments.yml`。 |
| `CI passed` | 每次 | 彙總。branch protection 只要求這一個；被 plan 略過的工作視為通過，失敗或取消則不通過。 |

改到工作流程本身也會執行它所定義的內容：改 `_track-a-edge.yml` 會跑 edge 全部測試與 audit，改 `_track-a-cloud.yml` 會跑 cloud 測試，改 `ci.yml` 會跑全部。

## edge 測試怎麼選

`tools/ci/edge_tests.py` 從 `telehealth_edge/` 與 `tests/` 的 import 建出相依圖，找出變更的檔案會牽動哪些測試：測試直接或間接 import 了變更的模組，或使用了變更的 `conftest.py` 裡的 fixture。例如改 `protocol.py` 幾乎全跑，改 `clock.py` 只跑用到它的測試。

資料檔視為其讀取者的變更：`scenarios/` 屬於 `replay`。`*.md` 與 `systemd/` 不影響任何測試。

圖解釋不了的變更一律跑全部測試，選錯只會多花時間，不會少測：`pyproject.toml`、任何 `__init__.py`、被刪除或不認得的檔案，以及沒有任何測試碰得到的原始檔（目前是 `cli.py`）。

## 本機重現

```bash
python tools/ci/plan.py --base origin/main          # 目前工作目錄（含未提交的檔案）會跑哪些工作
python tools/ci/check_paths.py --all                # 不該入庫的檔案
python tools/ci/check_links.py                      # 文件連結
(cd tools/ci && uvx pytest@8.4.2)                   # CI 輔助程式的測試
uvx ruff@0.14.10 check .                            # lint
gitleaks git --redact                               # 密鑰，需先安裝 gitleaks
```

各元件的測試與建置指令見其 README。

## 加入 e2e 與 CD

1. 在 `tools/ci/plan.py` 的 `FLAGS` 加一個旗標與觸發它的路徑，例如 e2e 在 `track-a/edge/**` 或 `track-a/firmware/**` 變動時跑。`tools/ci/tests/test_plan.py` 補上對應案例。
2. 新增可重用工作流程 `_track-a-e2e.yml`（`on: workflow_call`），測試放在 `track-a/e2e/`；在 `ci.yml` 加一個 `needs: plan` 的工作，用 `if:` 讀旗標並加進 `CI passed` 的 `needs`。
3. CD 另開 `cd.yml`，以 tag 或 `workflow_run` 觸發，先 `uses:` 同一批可重用工作流程當關卡，再部署；部署需要的 secrets 與環境保護規則設在 GitHub 的 environment，不寫進程式。

## 一次性設定

在 GitHub 的 branch protection 把 `CI passed` 設為必要檢查。Wokwi 模擬進 CI 需要 `WOKWI_CLI_TOKEN` secret，目前沒有，所以只做靜態檢查。
