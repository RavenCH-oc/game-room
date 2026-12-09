# 正式環境部署第一版（deploy v1）說明

這份文件是「把 game-room 打包成 Docker image、放到伺服器上提供固定網址」第一版的實作依據。

文件沒寫到的情況，請先提問，不要自行決定。

## 1. 目標

- 把 game-room 打包成 Docker image，跑在一台不關機的 Linux 伺服器上，透過 Cloudflare Tunnel 提供固定網址 `gameroom.ravenchlab.com`，給 Discord 活動（遊戲室）使用。
- **遊戲與活動入口的行為完全不改。** 這一版只加打包用的檔案和文件，不改 `server/`、`web/`、`games/` 的程式。
- 如果發現不改程式就做不到第 4 節的要求（例如程式會寫檔），停下來問，不要自己改程式。

## 2. 分工

- **這個 repo 提供**：`Dockerfile`、`.dockerignore`、打包腳本 `deploy/build_release.ps1`、這份文件。
- **不放在這個 repo**：伺服器上的 compose 檔、環境變數檔、Cloudflare Tunnel 的設定、Discord 開發者後台的設定。這些由使用者照另外的部署清單操作（部署方式由 AMaS 的 Claude Project 負責；平常換版照 `docs/server-release-v1.md`）。
- **之後的規則**：改到第 4 節「部署契約」表格裡的任何一項（例如新增環境變數、改連接埠、改 Node 版本、開始需要存檔），PR 說明要多一段「部署影響」，寫清楚伺服器那邊要跟著改什麼。

## 3. 打包和上線的流程

1. 使用者在 Windows 11（Docker Desktop）執行 `deploy/build_release.ps1`，從某個 commit 打包出 image，存成一個 tar 檔。
2. 使用者把 tar 檔傳到伺服器，`docker image load` 載入。
3. 伺服器用 image ID 固定要跑哪一版。

伺服器不裝 Node、不從 GitHub 抓程式。

## 4. 部署契約（image 的行為）

| 項目 | 內容 |
|---|---|
| 平台 | `linux/amd64` |
| Node | 官方 image `node:24.<x>.<y>-trixie-slim`，寫死完整版本號（打包階段與執行階段用同一個）。實作時取 Docker Hub 上 24 版最新的 patch |
| 啟動指令 | `node server/main.ts`（不用 `npm start`：npm 執行時會寫檔，跟唯讀檔案系統衝突） |
| 連接埠 | 容器內 3000（不設 `PORT`） |
| 環境變數 | `DISCORD_CLIENT_ID`、`DISCORD_CLIENT_SECRET`，由伺服器啟動容器時提供。**image 裡不能有 `.env`** |
| 執行身分 | 非 root：官方 Node image 內建的 `node` 使用者 |
| 檔案系統 | 要能在「根目錄唯讀＋`/tmp` 是記憶體暫存」的條件下正常執行，不寫任何檔案 |
| 資料 | 沒有要保存的資料。房間和連線都在記憶體，容器重啟就清空（這一版接受） |
| 停止 | 伺服器用 compose 的 `init: true`，收到停止訊號時程式會正常結束，程式不用改 |
| 紀錄 | 印到 stdout。不能印出 client secret、access token（現在的程式符合） |
| 對外 | 只經過 Cloudflare Tunnel，伺服器不開對外連接埠。用瀏覽器直接開 `https://gameroom.ravenchlab.com` 會看到奪旗大廳，這一版接受（使用者 2026-12-07 決定） |

## 5. Dockerfile

- **兩個階段**：
  - 打包階段：`npm ci` → 複製網頁打包需要的檔案（`web/`、`games/`、`server/`、`tsconfig.json`、`vite.config.ts`）→ `npm run build`，產生 `web/dist/`。
  - 執行階段：同一個 Node image；`npm ci --omit=dev`；只複製 `server/`、`games/`、打包好的 `web/dist/`、`package.json`、`package-lock.json`。測試檔不進 image。
- 執行階段設定：`ENV NODE_ENV=production`、`USER node`、`EXPOSE 3000`、`CMD ["node", "server/main.ts"]`。
- Node image 由打包腳本用 build arg 傳入（`node@sha256:…` 的 digest 形式）。Dockerfile 裡用 `node -e` 檢查 `process.version` 等於寫死的版本、`process.arch` 是 `x64`，不符就讓 build 失敗（防止 digest 傳錯）。
- 不用 `apt-get` 安裝東西，不新增 npm 套件。
- 加 label：標題 `game-room`、版本（commit 前 12 碼）、revision（完整 commit）。

## 6. .dockerignore

- 預設全部排除，只放行打包需要的：`Dockerfile`、`.dockerignore`、`package.json`、`package-lock.json`、`tsconfig.json`、`vite.config.ts`、`server/`、`games/`、`web/`。
- 在放行的資料夾裡再排除：`node_modules`、`dist`、`.env`、`.env.*`、`tests`、`*.log`、`.git`。
- 打包腳本的自我檢查要確認 image 裡沒有 `.env`（第 7 節）。

## 7. 打包腳本 `deploy/build_release.ps1`

參考 AMaS 的同名腳本的做法。要能在 Windows PowerShell 5.1 和 PowerShell 7 執行。

- 參數：`-OutDir`（預設 `D:\game-room-release`）、`-Ref`（預設 `HEAD`）。
- 工作目錄有沒 commit 的修改就停下來；`-Ref` 不是本機的 `origin/main` 時印警告、繼續。
- 用 `git worktree add --detach` 拿到那個 commit 的乾淨檔案來打包，結束後一定移除 worktree（失敗也要移除）。
- `docker pull --platform linux/amd64` 寫死的 Node tag，取出 `node@sha256:…` digest，傳給 build。
- `docker build --platform linux/amd64 --provenance=false`，tag 是 `game-room:<commit 前 12 碼>`。
- **自我檢查**（失敗就停，不產生 tar）：
  1. 用新 image 啟動一個容器：根目錄唯讀、`/tmp` 記憶體暫存、`--init`、不給任何環境變數、連接埠只綁 `127.0.0.1`。
  2. `GET /` 回 200，內容是 HTML（奪旗大廳的網頁）。
  3. `GET /api/activity/config` 回 503（沒設定 Discord 值時的既有行為）。
  4. 容器裡沒有 `/app/.env`。
  5. 停止並移除這個容器。
- `docker save` 存成 `<OutDir>\game-room-<短碼>-linux-amd64.tar`。
- 寫出 `<OutDir>\game-room-<短碼>-release.json`，欄位：`commit`、`commit_short`、`image_tag`、`image_id`、`image_config_id`（從 tar 裡的 `manifest.json` 讀，做法同 AMaS）、`node_image`（digest）、`image_tar`、`image_tar_bytes`、`image_tar_sha256`、`built_at_utc`、`build_seconds`、`self_check`。
- 不連線到伺服器、不 push image、不讀 `.env`。
- 每個外部指令（git、docker）都要檢查有沒有成功，失敗就停並說明是哪一步。

## 8. 文件

- `README.md` 加「正式環境打包」一節：怎麼執行打包腳本、輸出的檔案在哪裡、伺服器部署照另外的部署清單。
- `CLAUDE.md`：
  - 「常用指令」加上打包腳本的指令。
  - 加一條規則：改到 `docs/deploy-v1.md` 第 4 節「部署契約」的項目時，PR 說明要多一段「部署影響」。

## 9. 測試與驗收

- `npm test`、`npm run typecheck` 照常通過（這一版不改程式）。
- 在 Windows 11 執行打包腳本成功，`self_check` 是 `OK`，PR 說明貼上 `release.json` 的內容（裡面沒有秘密）。
- 手動試跑（使用者也可以照做）：

  ```powershell
  docker run --rm --init --read-only --tmpfs /tmp -p 127.0.0.1:3000:3000 --env-file .env game-room:<短碼>
  ```

  瀏覽器開 `http://localhost:3000` 看到奪旗大廳；啟動訊息裡沒有「Discord 活動未設定」。按 `Ctrl + C` 結束。

- 這一版不做：CI 裡加 docker build、健康檢查、資源限制（可以寫在 PR 的「建議」）。
