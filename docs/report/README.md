# 期末書面報告

《Intelligent ongoing Telehealth：隨身環境量測與隔日靜息心率預測》，A4、ACM 雙欄（`acmart` 的 `sigconf`）、內文 10 pt。繳交要求見 [共同規格](../shared.md#書面報告繳交內容)。

| 檔案 | 用途 |
|---|---|
| [`report.pdf`](report.pdf) | 成品 |
| [`main.tex`](main.tex)、[`references.bib`](references.bib) | LaTeX 原始檔與參考資料 |
| [`figures/`](figures/) | `diagrams.py` 畫五張子系統圖；`charts.py` 由 `data/operations.json` 產生運作時間圖，並畫甘特圖（日期寫在程式內）；`images.py` 裁切照片與截圖；`fig-*.tex` 是加在照片與截圖上的標籤；`captures/` 是網站截圖 |
| [`data/`](data/) | 報告引用的數字，以及匯出、模擬與試算的程式 |
| [`MANIFEST.md`](MANIFEST.md) | 每個素材的來源、產生工具與性質，會放進 ZIP |
| [`package.py`](package.py) | 建置 PDF 並打包繳交用的 ZIP（`dist/`，不進版控） |

## 建置

下面的指令從倉庫根目錄執行。在繳交的 ZIP 裡，同樣的檔案在 `report/`，把路徑開頭的 `docs/` 拿掉即可；`package.py` 要在倉庫裡跑。

```bash
python3 docs/report/package.py                                   # report.pdf 與 dist/ 裡的 ZIP
cd docs/report && latexmk -xelatex -outdir=/tmp/report main.tex   # 只看 PDF
```

- 字型用 macOS 內建的 Songti TC、PingFang TC 與 Helvetica Neue；在其他系統上要改 `main.tex` 與 `figures/chart-style.tex` 的字型名稱。
- TeX Live basic 需要補裝：`tlmgr --usermode install acmart xecjk ctex cjkpunct newtx inconsolata libertinus-type1 libertinus-otf libertinus-fonts libertinust1math zhnumber luatex85 sttools`。不要在使用者目錄裝 `l3kernel`、`latex` 這類核心套件，版本和系統的格式檔不合時會無法編譯。
- 另外需要 `rsvg-convert`（librsvg）與 `pdftoppm`（Poppler）；`images.py` 需要 Pillow。

## 更新數字

```bash
python3 docs/report/data/scheduler_sim.py       # 韌體排程模擬
python3 docs/report/data/valuation.py           # 自建與購買的試算
python3 docs/report/figures/charts.py           # 由 operations.json 重畫圖表
python3 docs/report/figures/diagrams.py         # 改了架構才需要
```

數字換了之後，`main.tex` 裡引用的要手動跟著改。

圖表要比主要敘述先出現：排在同一頁或前一頁，不能晚一頁，所以原始碼多半放在前一節；表 11 和圖 11 是例外，晚一頁是為了不在 9.1 節和附錄 C 後留下大片空白。編號照第一次提及的順序。跨欄圖表盡量疊在頁首，不要上下夾住短短的文字。跨欄圖表靠 `stfloats` 放在同一頁：原始碼要落在那一頁的左欄，或前一頁。改了文字或表格後，重新檢查每張圖表的頁碼。

- `data/operations.json` 是定稿，不要再跑 `export_operations.py`：線上資料庫目前停在 2026-12-24 18:00，重新匯出會少掉後來收到的 590 筆樣本。
- `data/alert-history.json` 是 12-24 中午以後的告警紀錄，只含 Pi 與 UNO 的規則。
- `data/results.json` 是從倉庫其他文件抄錄的數字，每組都寫了來源。
- `data/d1_vs_b2.py` 與 `d1_vs_b2.json` 是在研究主機（terra）對 eval-001 的預測重抽 2000 次的結果，報告 7.2 引用它；腳本需要私有的預測檔與研究環境，倉庫內不能重跑。
