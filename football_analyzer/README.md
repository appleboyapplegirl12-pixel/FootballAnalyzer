# Football Quant Analyzer — 足球自動分析與回測系統

一套結合**免費公開數據自動抓取**、**可解釋規則評分**、**統計／機器學習混合模型**與**嚴格 Walk-Forward 歷史回測**的本機 Web Dashboard。

## 核心架構

1. **自動免費數據源 (`data_fetcher.py`)**
   - 歷史戰績、射門／射正統計與莊家賠率：`football-data.co.uk`（無需 API Key，涵蓋英超、西甲、意甲、德甲、法甲、英冠近 3 季）。
   - 即將開賽賽程與賠率：自動整合 `football-data.co.uk/fixtures.csv` 與 `ESPN` 公開賽程 API，並自動進行球隊名稱標準化對齊。
   - 所有數據快取於 `data/` 資料夾，開機即開即用，支援介面右上角「一鍵更新」。

2. **混合預測引擎 (`models.py`)**
   - **動態 Elo 戰力評分**：內含主場優勢加成、淨勝球權重乘數、賽季回歸。
   - **Dixon-Coles 時間衰減 Poisson 模型**：計算主客預期入球（xG）、6×6 波膽機率熱力圖、大小球 1.5/2.5/3.5 與雙方入球 (BTTS)。
   - **L2 正則化多分類邏輯回歸 (ML)**：以無未來洩漏的滾動近況、主客場均分、射正壓制力、Elo 差與體能休息天數訓練，並輸出特徵貢獻拆解。
   - **可解釋規則評分器 (0–100 分)**：從近 5 場狀態、主客績效、射正壓制力、Elo 差距、對賽往績 (H2H) 綜合評分並標註中文戰術／價值標籤。
   - **價值投注與凱利注碼**：自動將莊家賠率去水，計算期望值 (EV%) 與 1/4 凱利建議注碼比例。

3. **Walk-Forward 回測實驗室 (`backtester.py`)**
   - 嚴格按時間順序逐場推演，定期只用「過去場次」重訓模型，杜絕未來數據洩漏。
   - 輸出 ROI%、勝率、最大回撤、資金曲線，以及模型 vs 莊家的 Brier Score / Log-Loss 校準度對比。

## 快速啟動

- **方法一（最簡單）**：雙擊 `start.bat`（會自動開啟瀏覽器前往 `http://127.0.0.1:8765`）。
- **方法二（終端機）**：
  ```powershell
  cd c:\Users\User\Desktop\AutoStockScreener\football_analyzer
  python server.py --refresh
  ```

## 手機雲端全自動模式（返工無電腦專用）

系統已內置 GitHub Actions 排程（`.github/workflows/football_daily.yml`），每日香港時間 **13:17** 及週末 **19:17** 自動執行，完全無需開機：

1. **上傳到你現有的 GitHub Repository**
   - 將 `football_analyzer/` 資料夾與 `.github/workflows/football_daily.yml` 推送／上傳至你的 GitHub Repo（可略過 `football_analyzer/data/` 及 `football_analyzer/dist/`，雲端會自動重新生成）。
2. **開啟 GitHub Pages（只需設定一次）**
   - 打開 GitHub Repo → **Settings** → 左側 **Pages** → **Build and deployment / Source** 選 **GitHub Actions**。
3. **立即手動測試一次**
   - 前往 **Actions** → 選 **Football Quant Daily Analysis & Mobile Dashboard** → 按 **Run workflow**。
   - 跑完後你手機 Telegram 會即時收到每日價值賽事簡報＋手機版 Dashboard 按鈕；打開網址後在 iPhone Safari 按「分享 → 加入主畫面」（或 Android Chrome「安裝應用程式」）即可像 App 一樣使用！
   - 在手機雲端版中，除了瀏覽全部賽程、戰力榜與預跑回測外，仍可直接在「自訂對戰與賠率模擬」輸入馬會即時賠率，即時在手機計算 EV%、1/4 凱利注碼與 6×6 波膽熱力圖。

## 檔案結構

- `config.py` — 聯賽設定、模型權重、球隊別名映射
- `data_fetcher.py` — 免費數據與賽程自動抓取及快取
- `models.py` — Elo、Dixon-Coles Poisson、ML 邏輯回歸、規則引擎
- `backtester.py` — 嚴格時間序 Walk-Forward 回測引擎
- `server.py` — 本機 HTTP 伺服器與 JSON API
- `build_static_site.py` — 靜態手機版 PWA Dashboard 打包腳本
- `telegram_notifier.py` — Telegram 每日價值賽事簡報推播腳本
- `static/` — 雙模式 Dashboard 前端介面（`index.html`, `styles.css`, `app.js`）
- `start.bat` — Windows 一鍵啟動檔
