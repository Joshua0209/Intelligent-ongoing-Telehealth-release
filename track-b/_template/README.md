# Experiment Template

複製此資料夾為 `track-b/<experiment_name>/`，並完成下列檔案後再實作模型：

1. [PROTOCOL.md](PROTOCOL.md)：凍結假說、資料來源、chronological split、baselines、指標與停止條件。
2. 程式實作：
   - 所有敏感輸出與中間檔寫入 `.private/<experiment_name>/<run_id>/`，設定 `os.umask(0o077)` 與 resolved-path 檢查（含 symlink）；每次 run 以 exclusive 建立，禁止覆寫。
   - 記錄 `manifest.json`（protocol hash、git SHA、dirty/source 與資料 SHA-256、Python/套件版本、seed、切分日期、`status`）；開始前記錄，結束／失敗／抑制時更新狀態，保留失敗紀錄。
   - 禁止輸出 `.csv` / `.parquet` / `.db` 到 repo tracked 目錄。
3. 合成測試（不讀取 `IOT/`）：驗證時間防洩漏、缺值處理、數值正確性與隱私揭露 gate。
4. [VALIDATION.md](VALIDATION.md)：記錄編譯、lint、CI 路徑／連結檢查與合成測試結果。
5. 更新上層 [實驗總帳本](../README.md)。

新模組加入後，將無資料 synthetic test 指令與相依加入 [實驗 CI](../../.github/workflows/_track-b-experiments.yml)。不得把讀取真實資料的入口接到 CI；既有 retrospective 歸檔不能改標成事前凍結的 protocol。
