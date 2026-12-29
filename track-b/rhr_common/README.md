# rhr_common: 跨實驗共用的程式

兩個以上的實驗用到的程式放在這裡；實驗目錄之間不互相複製程式，也不從別的實驗目錄 import 輔助函式（短窗口變體與環境檢定重用 Wave 12 與 Wave 14 的實驗程式本身，是刻意的）。每個檔案只有一個主題，合成測試（`test_*.py`）放在旁邊，不讀 `IOT/`。

| 檔案 | 內容 | 用到的實驗 |
|---|---|---|
| `runs.py` | 私有 run 目錄（exclusive 建立、不覆寫）、`run.json` 與 `manifest.json` 的 provenance、輸入完整性檢查、輸出成 JSON 前的清理（非有限值寫成 null） | 全部 |
| `inference.py` | 28 天日期區塊 bootstrap、Holm 校正、加權 AUROC、成對評估器 | Wave 12、環境檢定 |
| `onset.py` | 隔日新偏高事件（onset）的有風險起點、AUROC、操作點與逐人摘要 | Wave 12、環境檢定 |
| `learners.py` | `Settings`、LightGBM 的擬合（網格與 validation 早停）、`hgb`（scikit-learn 的 gradient boosting）與前處理 `Prep` | Wave 12、環境檢定 |
| `garmin.py` | Garmin 日資料的清理、穿戴品質檢查、個人異常與行為特徵欄位 | 輸入準備、面板 |
| `air.py` | 測站空品序列、氣候值與異常、暴露視窗、參與者與測站的對應、v2 日資料 | 輸入準備、面板 |
| `environment.py` | 測站環境特徵（族 `E`）、安慰劑（`Ep*`）與 oracle（`EO`） | 面板、環境檢定 |
| `static.py` | 問卷共變數（族 `Z`） | 輸入準備、面板 |
| `panels.py` | 人 × 起點日的面板與特徵族：`extended_panel`、`families`、`load_inputs`、日曆與動態特徵，以及核對用的 Wave 5 參考面板 | 全部預測實驗 |
| `prepare.py` | 從原始資料建 v2 輸入、與 v1 核對、只輸出計數的 gate | 輸入準備 |
| `synthetic.py` | 合成的原始資料、輸入與小型面板，測試用 | 測試 |
| `build_calendar.py`、`calendar_tw.json` | 公開的政府辦公日曆與颱風停班停課日，以及產生它的一次性程式 | 面板 |

## 測試

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
PYTHONPATH=track-b python -m unittest discover -s track-b/rhr_common -t track-b -p 'test_*.py' -v
```

## 規則

- 實驗呼叫 `runs.new_run_directory(run_id, root)`、`runs.start_run(run_dir, details, package_dir)` 時要自己傳 `root` 與 `package_dir`：私有目錄與要記錄雜湊的原始碼目錄屬於各實驗，這裡沒有預設值。
- 這裡不放真實資料路徑以外的狀態；真實資料只在各實驗的 `.private/`。
- 改動這裡的程式會同時影響所有預測實驗，要重跑它們的合成測試。
