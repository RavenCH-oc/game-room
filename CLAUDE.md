# game-room

給幾個朋友在 Discord 裡玩的網頁小遊戲合集。一個 repo 放多個遊戲，第一個是方塊格奪旗（ctf）。

## 使用者

- 不是專業工程師。回覆請用繁體中文、白話、條列清楚，最後說明下一步要他做什麼。
- 避免沒解釋的術語。需要他操作的指令，請給可以直接複製貼上的完整內容。
- 開發環境：Windows 11，Claude Code 桌面版。指令請用 Windows 能跑的寫法。

## 規則文件是唯一依據

- 每個遊戲的規則寫在 `docs/<遊戲名>-rules.md`（例如 `docs/ctf-rules.md`）。
- 程式行為必須和規則文件一致。
- 規則文件沒寫到的情況：停下來問，不要自己決定。
- 不要自行修改規則文件。規則變更由使用者提供新版本。
- 覺得規則有漏洞或矛盾時，在 PR 說明裡列出來，不要默默繞過。

## 資料夾結構

```
game-room/
├─ docs/              每個遊戲的規則說明
├─ games/
│  └─ <遊戲名>/       一個遊戲一個資料夾
│     ├─ core/        規則邏輯（純邏輯）
│     ├─ bots/        AI 腳本
│     └─ tests/
├─ server/            房間、計時、連線（之後才建）
├─ web/               大廳和畫面（之後才建）
├─ CLAUDE.md
└─ README.md
```

- 遊戲之間互不引用。共用的東西放在 `server/` 或 `web/`。
- `games/<遊戲名>/core/` 不能含畫面、網路、計時器。同樣的輸入必須得到同樣的輸出：不能用 `Math.random`、時間這類每次結果不同的來源；需要隨機時，只能用規則文件指定的、存在場面資料裡的種子亂數。
- 遊戲的可調數字集中放在該遊戲的一個設定檔，不要散落在程式裡。
- 還沒輪到的資料夾（`server/`、`web/`）不要提前建立。

## 技術選擇

- TypeScript + Node.js，套件管理用 npm。
- 測試用 Vitest。
- 整個 repo 共用根目錄的一份 `package.json`。
- 新增套件前先想有沒有必要。能不加就不加，加了要在 PR 說明寫原因。

## 常用指令

- `npm install`：安裝套件
- `npm run dev`：開發用，同時啟動伺服器和網頁（http://localhost:3000），改程式會自動更新。啟動時自動讀根目錄的 `.env`（沒有也能啟動）。不支援在 Discord 活動裡使用
- `npm run build`：打包網頁到 `web/dist/`
- `npm start`：用打包好的網頁啟動伺服器（要先 `npm run build`）。啟動時自動讀根目錄的 `.env`（沒有也能啟動）。在 Discord 活動裡測試一律用這個，完整步驟見 README「Discord 活動（遊戲室入口）」
- `.env`：Discord 活動用的 `DISCORD_CLIENT_ID`、`DISCORD_CLIENT_SECRET`。從 `.env.example` 複製（`if (-not (Test-Path .env)) { Copy-Item .env.example .env }`，已經有 `.env` 就不會覆蓋）再填值；`.env` 不能 commit
- `npm test`：跑全部測試
- `npm run typecheck`：型別檢查
- `npm run ctf:match`：讓兩個範例 AI 對打一場奪旗，在終端機印出每回合場地。可指定兩邊的 AI 和種子：`npm run ctf:match -- attacker runner 42`（AI 名稱：random 亂走、runner 搶旗、attacker 攻擊型）。種子同時決定地圖、旗子位置和 AI 的隨機行為，同樣的種子會重播出同一場。每回合的狀態會印出變短的射程（例如「射程 2」）和「過熱」，旗子重抽時印一行
- `npm run ctf:map`：印出某個種子的 11×11 隨機地圖、牆壁格數、旗子候選格數。可指定種子：`npm run ctf:map -- 42`（沒給種子用 1）
- `npm run ctf:tournament`：批次對打，量兩個 AI 誰比較強。`npm run ctf:tournament -- attacker runner 200 1`（AI 一、AI 二、種子數、起始種子；種子數預設 200、起始種子預設 1）。每個種子打兩場、互換隊伍，印出勝負、平均回合數、每一步花的時間、AI 一輸掉的前 10 場。AI 代號來自 `games/ctf/bots/index.ts` 的 AI 登記表
- `powershell -ExecutionPolicy Bypass -File deploy\build_release.ps1`：打包正式環境的 Docker image（要先開 Docker Desktop、程式都已 commit）。可指定輸出資料夾和 commit：`-OutDir D:\game-room-release -Ref origin/main`。產出 `game-room-<短碼>-linux-amd64.tar` 和 `game-room-<短碼>-release.json`，說明見 README「正式環境打包」和 `docs/deploy-v1.md`
- `docker run --rm -v "${PWD}:/src" -w /src python:3.10-slim python -m unittest discover -s deploy/server -v`：跑伺服器換版腳本（`deploy/server/`）的 Python 測試（要先開 Docker Desktop，電腦上不用裝 Python；用伺服器最低支援的 Python 3.10）。腳本本身只在伺服器上執行，用法見 `docs/server-release-v1.md` 第 11 節

（新增指令時請更新這一段。）

## 工作流程

1. 每個任務從最新的 `main` 開一條新分支，命名 `feat/…`、`fix/…`、`docs/…`。
2. 只做指令要求的範圍。順手想改的其他東西，寫在 PR 說明的「建議」裡，不要直接做。
3. 推送分支前，`npm test` 和 `npm run typecheck` 都要通過。
4. 開 PR，然後停下來等檢查。
5. 檢查後有問題：在同一條分支追加 commit，不要開新的 PR，不要 force push。
6. 不要直接 push 到 `main`，不要自己 merge PR。合併由使用者用 squash merge 完成。

唯一例外：repo 還是空的時候，第一個 commit 直接放在 `main`。

## 部署契約

- 正式環境的 image 怎麼打包、要符合什麼條件，寫在 `docs/deploy-v1.md`。
- 改到 `docs/deploy-v1.md` 第 4 節「部署契約」表格裡的項目時（例如新增環境變數、改連接埠、改 Node 版本、開始需要存檔），PR 說明要多一段「**部署影響**」，寫清楚伺服器那邊要跟著改什麼。
- 改到 `deploy/server/` 的檔案或 `docs/server-release-v1.md` 時，PR 說明也要寫「**部署影響**」：伺服器上的腳本（`/srv/gameroom/bin/gameroom-release`）要重新安裝（步驟由 AMaS 的 Claude Project 給）。

## PR 說明格式

用繁體中文，包含：

- **做了什麼**：兩三句白話說明
- **對應規則**：實作了規則文件的哪幾節
- **測試結果**：貼上 `npm test` 的實際輸出
- **怎麼自己試**：使用者可以直接複製執行的指令
- **疑問與建議**：規則沒寫清楚的地方、想到但沒做的事

## 程式風格

- 變數、函式、檔名用英文；註解和文件用繁體中文。
- 以好讀為優先，不要為了簡短寫得難懂。
- 每條規則至少有一個對應的測試，測試名稱用中文寫出它在驗證哪條規則。
