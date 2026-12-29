# Wave 14: 分布預測中的環境特徵檢定（暫定編號）

[Wave 12](../rhr_distribution/README.md) 的 D1（`S + G`）是最終採用的做法，不含環境特徵。本波在 Wave 12 的面板、切分與鍵上，用分布層級的指標檢查「加入環境」是否有可偵測、且有實用大小的增益，作為報告說明為什麼不用環境的依據。既有證據只有 Wave 8 的事件層級分析（舊切分、`F4 → F5`）；本波補上最終特徵集、Wave 12 切分與整個預測分布。

只做預測評估，不是因果推論或臨床預警。結論只對測站環境特徵、這個學習器、這個樣本量與居住測站假設成立，不等於環境對 RHR 無生理影響。

**狀態：** [PROTOCOL.md](PROTOCOL.md) 已凍結 v1.0（2026-12-23）；凍結前只執行了僅含計數、缺值率與鍵核對的 `gate-002`（見 PROTOCOL §11）。`tune`、`evaluate` 各執行一次；結果留在 `.private/runs/`，見 [VALIDATION.md](VALIDATION.md)。切分、起點與鍵與 Wave 12 相同，**不是**未碰過的 holdout。

## 設計摘要

- **主要比較**：D1 的 `S + G + E` 對 `S + G`；ΔRPS 與 T_onset 的 ΔAUROC（K = 3, 5）共 3 個 Holm 檢定。
- **歸因**：三個安慰劑環境（`Ep1092`／`Ep1456`／`Ep1820`）；增益須優於三者才算環境的資訊。
- **效應大小**：相對 ΔRPS 的 95% 區間下界 > −1%，才說「排除實用大小的增益」；否則報告最小可偵測效應。
- **描述性**：oracle（`t+1` 環境）上界、逐閾值 ΔBrier、位置／尺度拆解（D4）、寬度與條件校準、季節分層、擬合種子底線、固定超參數敏感度、D0 對齊 Wave 8 的 AUROC，以及只補一次 `F4 + E` 的穩健性檢查。

## 檔案

- `design.py`：凍結的設定（特徵集 A0–A5、B0／B1、種子、δ、D4 變體、季節月份）。
- `fitters.py`：可指定 LightGBM 種子或固定超參數的 D1，以及位置與尺度模型可用不同欄位的 D4；預設參數下與 Wave 12 的 `forms.fit_d1`／`forms.fit_d4` 逐位相同。
- `rules.py`：預先登記的判讀規則：環境判讀（有增益且優於安慰劑、不歸因於環境、較差、未偵測到）、相對 ΔRPS 的區間與最小可偵測效應、種子底線。
- `study.py`：`gate`（計數、環境缺值率，並與 Wave 12 的 `gate-001`、`eval-001` 核對鍵與類別）、`tune`（只載入 train 與 validation，並核對基底重現 Wave 12 的 `tune`）、`evaluate_run`。
- `run.py`：入口與 run 生命週期；`synthetic.py`、`test_*.py`：不讀 `IOT/` 的合成測試（植入位置、尺度、尾部與 oracle 效應的世界）。

## 指令

從含有 `rhr_common` 等套件的目錄執行（本倉庫為 `track-b`；Terra 為 checkout 根目錄）。測試需要 `lightgbm`、`scikit-learn`、`scipy`、`pyarrow`（不需要 `torch` 或 `shap`）。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export PYTHONPATH=track-b

python -m unittest discover -s track-b/rhr_distribution_env -t track-b -p 'test_*.py' -v

# 授權環境（Terra）；輸入為 rhr_inputs_v2 的 v2-001；Wave 12 的 gate-001、eval-001、tune-001、tune-f4-001 須為 complete
python -m rhr_distribution_env.run gate --run-id gate-002 --ref-gate gate-001 --ref-eval eval-001
# PROTOCOL.md 已凍結（檔頭為 Frozen），可執行：
python -m rhr_distribution_env.run tune --run-id tune-001 --gate-run gate-002 --ref-tune tune-001 --ref-tune-f4 tune-f4-001
python -m rhr_distribution_env.run evaluate --run-id eval-001 --tune-run tune-001
```

`gate` 只輸出計數、環境缺值率與核對結果，不擬合任何模型。`tune` 只載入 train 與 validation。`evaluate` 重新擬合並核對與 `tune` 一致後才計分 test，另寫出 `distributions.npz`（test 的逐列機率與鍵，僅限 `.private/`）。真實資料輸出一律寫入 `.private/`，不得移入追蹤目錄。

## 與其他波的關係

- 重用 Wave 12 的 `rhr_distribution`（擬合、計分、bootstrap），**不修改**它；也重用 [`rhr_inputs_v2`](../rhr_inputs_v2/README.md) 的環境特徵族。
