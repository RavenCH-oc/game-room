# game-room

給幾個朋友在 Discord 裡一起玩的網頁小遊戲合集。一個 repo 放多個遊戲。

## 遊戲

| 遊戲 | 資料夾 | 規則 |
|---|---|---|
| 方塊格奪旗（ctf） | `games/ctf/` | [docs/ctf-rules.md](docs/ctf-rules.md) |

## 開發

- 語言：TypeScript + Node.js
- 測試：Vitest
- 開發規範請看 [CLAUDE.md](CLAUDE.md)

## Discord 活動（遊戲室入口）

在 Discord 裡用「活動」打開這個網頁，會看到「遊戲室」入口畫面，列出現在誰在這個活動裡。遊戲還沒接進來。
用瀏覽器直接開 `http://localhost:3000` 還是原本的奪旗大廳。說明文件：[docs/activity-v1.md](docs/activity-v1.md)。

### 一、Discord 開發者後台要做的設定

到 [Discord 開發者後台](https://discord.com/developers/applications)，在**測試用應用程式**上做這些設定：

1. **Activities → Settings**：開啟 Activities（已經開了就跳過）。
2. **Activities → URL Mappings**：設定兩條，**順序要照下表**：`/cdn` 在前、`/` 在最後。
   兩條的開頭重疊時，Discord 規定比較短的要排最後；`/` 排在前面的話，`/cdn` 永遠用不到，頭像會全部載入失敗。

   | PREFIX | TARGET |
   |---|---|
   | `/cdn` | `cdn.discordapp.com` |
   | `/` | Cloudflare 臨時網址的主機名稱，例如 `xxxx.trycloudflare.com`（**不含** `https://`） |

   臨時網址每次重開 cloudflared 都會變，`/` 那一條要跟著改（見下面第二部分的第 5 步）。
   如果畫面上不能調整順序：兩條都刪掉，先加 `/cdn`，再加 `/`。
3. **OAuth2 → Redirects**：加一筆 `https://127.0.0.1`（Discord 要求要有，實際上不會用到）。
4. **OAuth2 → Client Secret**：按 **Reset Secret**，把 **Client ID** 和 **Client Secret** 填進 `.env`（見下面第二部分的第 1 步）。
   - Client Secret 只會顯示一次。不小心外流的話，再按一次 Reset Secret 換新的，然後更新 `.env`。
5. 在 Discord 用戶端開啟開發者模式：**使用者設定 → 進階 → 開發者模式**。
   之後到測試伺服器的語音或文字頻道，從應用程式啟動器（App Launcher，火箭形狀的按鈕）打開這個活動。
   - 在文字頻道找不到時，先進語音頻道再找（Discord 官方的測試說明是從語音頻道開）。
   - 還是找不到：到 **OAuth2 → URL Generator** 勾 `applications.commands`，用產生的網址把測試用應用程式加進測試伺服器。

### 二、在 Discord 裡測試的步驟

一律用正式模式（先打包再啟動）。`npm run dev` 的開發模式不支援在 Discord 裡使用。
下面的指令都在 repo 資料夾（`game-room`）裡的 PowerShell 執行。

**1. 建立 `.env`（只要做一次）**

複製範例檔（已經有 `.env` 的話這行什麼都不做，不會蓋掉填好的值）：

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

用記事本打開，在 `DISCORD_CLIENT_ID=` 和 `DISCORD_CLIENT_SECRET=` 的等號後面貼上第一部分第 4 步拿到的值，存檔：

```powershell
notepad .env
```

`.env` 不會進 git，也不要傳給別人。

**2. 安裝 cloudflared（只要做一次）**

```powershell
winget install --id Cloudflare.cloudflared
```

裝完後把 PowerShell 視窗關掉再重開，`cloudflared` 指令才找得到。

**3. 安裝套件、打包網頁**（改了程式之後要重新打包）

```powershell
npm install
```

```powershell
npm run build
```

**4. 啟動伺服器**

```powershell
npm start
```

- 啟動訊息裡**沒有**「Discord 活動未設定」就代表 `.env` 讀到了。有的話，檢查 `.env` 的兩個值，再重新啟動。
- 沒有 `.env` 也能啟動，奪旗照常可以玩，只是會看到「Discord 活動未設定」這一行。
- 這個視窗不要關。

**5. 開臨時網址給 Discord**（再開一個新的 PowerShell 視窗）

```powershell
cloudflared tunnel --url http://localhost:3000
```

- 畫面上會出現一個 `https://xxxx.trycloudflare.com` 的網址。把 `xxxx.trycloudflare.com` 這段（不含 `https://`）填到開發者後台 **Activities → URL Mappings** 的 `/` 那一條，存檔。
- 這個視窗也不要關。關掉再開，網址就會變，要重新填。

**6. 在 Discord 裡打開活動**

照第一部分第 5 步，從應用程式啟動器打開這個活動。第一次打開會跳出授權視窗，按「授權」。
畫面會依序顯示「連線中…」「確認身分…」「開門…」，然後出現「遊戲室」和「誰在這裡」清單（自己那一行標「你」）。

**7. 結束**

兩個 PowerShell 視窗各按一次 `Ctrl + C`。

### 畫面上的錯誤訊息

| 看到的狀況 | 常見原因 |
|---|---|
| Discord 或 Cloudflare 自己的錯誤頁、整塊空白 | `npm start` 或 cloudflared 沒在執行，或 URL Mappings 的 `/` 不是現在的臨時網址（cloudflared 重開過就要重填） |
| 遊戲室還沒設定好，請找管理員。 | `.env` 沒填，或填了之後沒有重新 `npm start` |
| 連不上遊戲室，請再試一次。 | 網頁載入了，但向伺服器拿設定失敗。看執行 `npm start` 的視窗有沒有錯誤訊息 |
| 要授權才能進遊戲室。 | 授權視窗按了取消。重新打開活動再授權 |
| 確認身分失敗，請再試一次。 | Client Secret 不對（執行 `npm start` 的視窗會有一行 `[Discord 活動] 換 token：…` 的紀錄，寫著 Discord 回的 HTTP 狀態碼），或 OAuth2 → Redirects 沒有加 `https://127.0.0.1` |
| 拿不到在場的名單，請再試一次。 | Discord 那邊暫時有問題。關掉活動再重新打開 |
| 頭像都只顯示名字的第一個字 | URL Mappings 少了 `/cdn` → `cdn.discordapp.com`，或 `/` 排在 `/cdn` 前面（`/cdn` 要在前） |

之後從測試用應用程式換成正式的應用程式時，只要改伺服器 `.env` 裡的兩個值（新的應用程式也要做第一部分的設定），不用改程式、不用重新打包。

## 正式環境打包

把 game-room 打包成 Docker image（`linux/amd64`），存成一個 tar 檔，傳到伺服器上跑。說明文件：[docs/deploy-v1.md](docs/deploy-v1.md)。

### 需要先準備

- Docker Desktop 已開啟（右下角圖示顯示 running）。
- 要打包的程式都已經 commit。打包用的是 commit 裡的檔案，不是你正在改的檔案；有還沒 commit 的修改時，腳本會停下來。
- 不需要 `.env`：腳本不會讀它，image 裡也不會有。Discord 的兩個值由伺服器啟動容器時提供。

### 執行

腳本打包的是**你電腦上這份 repo** 的 commit，不是 GitHub 上的。要打包最新合併的版本，先在 repo 根目錄開 PowerShell，切到 main 並抓最新的程式：

```powershell
git switch main
```

```powershell
git pull --ff-only
```

再打包目前的 commit：

```powershell
powershell -ExecutionPolicy Bypass -File deploy\build_release.ps1
```

指定輸出資料夾和要打包的 commit（例如 `origin/main`）：

```powershell
powershell -ExecutionPolicy Bypass -File deploy\build_release.ps1 -OutDir D:\game-room-release -Ref origin/main
```

`-Ref` 不是本機的 `origin/main` 時，會印一行黃色警告，但會繼續打包。第一次要下載 Node image 和套件，會花幾分鐘。

腳本做的事：用那個 commit 的乾淨檔案打包 → 用「根目錄唯讀、不給環境變數」的條件啟動一次，確認首頁能開、Discord 設定端點回 503、image 裡沒有 `.env` → 都通過才存成 tar 檔。

### 輸出的檔案

放在 `D:\game-room-release`（或 `-OutDir` 指定的資料夾）：

| 檔案 | 用途 |
|---|---|
| `game-room-<短碼>-linux-amd64.tar` | image 本體。傳到伺服器用 `docker image load` 載入 |
| `game-room-<短碼>-release.json` | 這次打包的摘要：commit、image ID、tar 檔的 SHA256 等，沒有秘密 |

`<短碼>` 是 commit 編號的前 12 碼。

### 在自己電腦上試跑

打包完可以先在本機跑跑看（要有填好的 `.env`；把 `<短碼>` 換成上面的 12 碼）：

```powershell
docker run --rm --init --read-only --tmpfs /tmp -p 127.0.0.1:3000:3000 --env-file .env game-room:<短碼>
```

瀏覽器開 `http://localhost:3000` 會看到奪旗大廳，啟動訊息裡沒有「Discord 活動未設定」。按 `Ctrl + C` 結束。

### 伺服器部署

伺服器那邊（載入 image、compose 檔、環境變數、Cloudflare Tunnel、Discord 開發者後台的正式網址）不在這個 repo，請照另外的部署清單操作。

### 部署到伺服器

打包好的兩個檔案（`.tar` 和 `release.json`）傳到伺服器之後，用伺服器上的換版腳本 `gameroom-release` 換成新版本。腳本會自己確認遊戲室正常，不正常就自動換回原本的版本；也可以手動退回上一版、查看現在的狀態。步驟見 [docs/server-release-v1.md](docs/server-release-v1.md) 第 11 節。
