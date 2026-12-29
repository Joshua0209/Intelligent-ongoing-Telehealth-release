# 素材清單

《Intelligent ongoing Telehealth》期末書面報告的圖、照片、資料與模型。課程要求每個素材註明產生或處理它的工具；「性質」欄區分實測、模擬、歷史資料與示意。

## 目錄

| 資料夾 | 內容 |
|---|---|
| `report.pdf` | 書面報告（A4，ACM 雙欄） |
| `figures/` | 報告每張圖的單張輸出：PDF、PNG（400 dpi），子系統圖另有 SVG。照片與截圖以報告裡的尺寸計算都在 360 ppi 以上 |
| `originals/` | 沒有加標籤的照片與兩張截圖；照片是手機原檔，截圖已裁去參與者代號。附錄 D 的面板截圖在 `report/figures/captures/` |
| `report/` | LaTeX 原始檔、資料、產生圖與資料的程式，可以重新建置（見 `report/README.md`） |
| `presentation/` | 畫子系統圖用的引擎與圖示，和 `report/` 保持相對位置，程式才能執行 |
| `evidence/` | 隔日預測實驗的計畫書與說明 |
| `model/` | 模型檔格式說明，以及用合成資料訓練的同格式示範檔 |

## 圖

| 報告圖號 | 檔案 | 產生工具 | 內容來源 | 性質 |
|---|---|---|---|---|
| 圖 1、2、4、5、6 | `figures/diagram-*.{svg,pdf,png}` | Python 程式 `report/figures/diagrams.py`（引擎 `presentation/architecture.py`）產生 SVG，librsvg 的 `rsvg-convert` 轉 PDF，Poppler 的 `pdftoppm` 轉 PNG | 依實際部署的架構手動排版 | 架構圖 |
| 圖 3 | `figures/fig-photo.*`，原始檔 `originals/rpi-demo.jpg` | Xiaomi POCO X7 手機拍攝；`sips` 縮圖；Pillow 裁切（`report/figures/images.py`）；TikZ 加標籤 | 兩組實機 | 實測，2026-12-15 拍攝 |
| 圖 7 | `figures/fig-compare.*`，原始檔 `originals/compare-2026-12-22.png` | Grafana 13.3 截圖；Pillow 裁去標題與含參與者代號的圖例；TikZ 加標籤 | 正式環境「自由比較」頁，作者本人資料，本人同意展示 | 實測，2026-12-22 |
| 圖 8 | `figures/fig-forecast.*`，原始檔 `originals/forecast-2026-12-24.png` | Grafana 13.3 截圖；Pillow 裁切縮放；TikZ 加標籤 | 正式環境「RHR 預測」頁，作者本人資料，本人同意展示 | 實測輸入（到 12-23）、模型預測 12-24 |
| 圖 9 | `figures/chart-timeline.*` | Python 程式 `report/figures/charts.py` 產生 TikZ，XeLaTeX 編譯 | `report/data/operations.json` | 實測，2026-12-13 至 12-24 |
| 圖 10 | `figures/chart-gantt.*` | 同圖 9 | 計畫取自 `docs/track-a/roadmap.md`，實際取自 GitHub 的提交與合併日期 | 專案紀錄 |
| 圖 11 | `figures/fig-pages.*`，原始檔 `report/figures/captures/` | Grafana 13.3 單一面板截圖；Pillow 裁去圖例與參與者代號；TikZ 排版並重寫面板標題 | 正式環境「六項指標」、「Garmin 穿戴」、「資料庫與收件」、「艦隊與可靠度」頁；手錶資料屬於作者本人，本人同意展示 | 實測，2026-12-17 至 12-24 |

圖示來自 [Iconify](https://iconify.design/)：SVG Logos 與 Simple Icons（CC0）、Material Design Icons（Apache-2.0），逐檔授權見 `presentation/icons/README.md`。商標屬於各自的持有人。

## 資料

| 檔案 | 內容 | 產生工具 | 性質 |
|---|---|---|---|
| `report/data/operations.json` | 兩組裝置在正式環境的筆數、延遲、補傳、重新啟動、逐 5 分鐘狀態 | `report/data/export_operations.py` 經 Grafana 唯讀查詢 TimescaleDB；程式不讀取手錶、授權與預測的資料表 | 實測，2026-12-25 03:00 匯出 |
| `report/data/alert-history.json` | 裝置告警的 48 次狀態變化，2026-12-24 12:00 至 12-25 13:40 | Grafana 的告警歷史 API；只含 Pi 與 UNO 的規則 | 實測 |
| `report/data/results.json` | 其他引用的數字與來源：平台版本、測試、驗收、容量、預測、檢定、測站差異、能耗、費用、工時、零件與手錶售價 | 由倉庫內的報告與紀錄抄錄，每組註明來源 | 混合，逐組標示 |
| `report/data/d1_vs_b2.py`、`d1_vs_b2.json` | 上線模型（D1）對單變量回歸的 RPS 差，由 eval-001 的預測重抽 2000 次（以 28 天為區塊、配對）得到的信賴區間、p 值、每人比較與 Holm 校正；含兩項核對（與 eval-001 已存的結果一致）。腳本使用研究環境的程式與私有的預測檔，只用來說明做法，不能在 ZIP 裡直接執行 | Python（沿用 `track-b/rhr_distribution` 的評分與重抽程式），2026-12-27 在研究主機執行 | 歷史資料的分析 |
| `report/data/ci-summary.txt` | 自動化測試各工作的摘要原文 | GitHub Actions 執行紀錄，用 `gh run view --log` 取出 | 測試紀錄，2026-12-29 |
| `report/data/scheduler_sim.json` | 韌體排程錯誤的重現與修正效果 | `report/data/scheduler_sim.py` | 模擬 |
| `report/data/valuation.json` | 購買與自建的三年費用、淨現值、回收期，每位參與者的設備成本，未來工作的設備、雲端、人力與時間 | `report/data/valuation.py`，假設列在程式內 | 試算 |
| `evidence/rhr-forecast/` | 隔日預測實驗的計畫書（`PROTOCOL.md`）、它沿用的基礎計畫書（`PROTOCOL-base.md`）、環境檢定的計畫書（`PROTOCOL_ENV.md`）與其基礎（`PROTOCOL_ENV-base.md`）、說明 | 手寫；實驗用 LightGBM、scikit-learn | 歷史資料的實驗設計 |

兩組感測器與五個測站的逐時比較（2026-12-14 至 12-20，測站資料取自中央氣象署 CODiS，以 Python 與 NumPy 計算）只附 `results.json` 裡的彙總結果；完整報告列有測站名稱，為了保護作者的住處資訊，沒有放進來。加入測站環境資料的檢定（eval-002）附計畫書與彙總結果。

## 模型

上線的模型檔（`risk-model.v2`）由受限的研究資料衍生，不能公開，因此不附。`model/risk_distribution_model.synthetic.json` 是用**合成資料**訓練的同格式檔，用來示範格式；格式說明在 `model/risk-distribution-format.md`。

報告沒有使用影片。

## AI 工具

程式、文件、圖稿與本報告初稿使用 Anthropic [Claude](https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6) 與 OpenAI [GPT](https://openai.com/index/introducing-gpt-6-2-astra-sol/) 系列模型（經 [omp](https://github.com/can1357/oh-my-pi)、[Claude Code](https://code.claude.com/docs/en/overview) 命令列代理操作），由組員核對並負責。圖都來自程式、截圖或照片，沒有使用影像生成模型。

## 製圖工具

[Python](https://www.python.org/)、[TikZ](https://ctan.org/pkg/pgf)、[Pillow](https://pillow.readthedocs.io/en/stable/)、[librsvg](https://gitlab.gnome.org/GNOME/librsvg)、[Poppler](https://poppler.freedesktop.org/)、[Grafana](https://grafana.com/docs/grafana/latest/)；手機是 [POCO X7](https://www.po.co/global/product/poco-x7/)。
