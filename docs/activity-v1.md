# Discord 遊戲室入口第一版（activity v1）說明

這份文件是「在 Discord 裡打開遊戲室」第一版的實作依據。這一版只做**入口**：在 Discord 裡開啟後能連上、確認身分、看到誰在房間裡。遊戲還不接進來。

文件沒寫到的情況，請先提問，不要自行決定。

相對原稿的補充（2026-12-02，放進 repo 前和 main 0381b62、Discord 官方文件核對過）：

- 取得在場名單改用新名字 `getActivityInstanceConnectedParticipants`（第 4 節）。
- 授權那一步失敗一律當成「沒有授權」處理（第 4 節）。
- 兩個端點：比對路徑時忽略 `?` 後面的部分、回應都不快取；設定端點用錯方法回 405（第 5 節）。
- 入口畫面用自己的樣式檔；純函式的檔案不引用 SDK（第 3、6 節）。
- 網頁測試放 `web/tests/`（第 10 節）。
- 找不到活動時先進語音頻道（第 8 節）。

2026-12-03 修正（實測後）：

- URL Mappings 的順序：`/cdn` 要排在 `/` 前面（第 8 節）。原本 `/` 在前，頭像全部載入失敗。

## 1. 目標

- 在 Discord 裡用「活動」（Discord Activity）開啟這個網頁時，顯示一個遊戲室入口畫面，列出現在誰在這個活動裡，有人進出時即時更新。
- 用瀏覽器直接開 `http://localhost:3000` 時，**一切照舊**：還是原本的奪旗大廳，行為不能有任何改變。
- 畫面先求清楚，不求好看。美術（立繪、背景）之後再做。

## 2. 背景：Discord 活動是什麼

- Discord 活動是放在 Discord 裡的網頁（iframe）。網頁用 Discord 官方的套件 `@discord/embedded-app-sdk`（以下叫 SDK）跟 Discord 溝通。
- 網頁的所有連線都經過 Discord 的代理：網頁看到的網址是 `https://<應用程式 ID>.discordsays.com/...`，Discord 再把請求轉給我們的伺服器（轉到哪裡由使用者在 Discord 開發者後台的「URL Mappings」設定）。
- 因為經過代理，網頁**不能直接連外部網址**（會被擋，錯誤是 `blocked:csp`）。網頁裡的所有網址都要用相對路徑（例如 `/api/...`），不能寫死 `http://localhost:3000`，也不能用外部字型或 CDN。
- WebSocket 可以經過代理使用（之後接遊戲會用到，這一版的入口不用）。
- 這一版先用使用者自己建立的**測試用應用程式**（不是 AMaS 本身）和 Cloudflare 的臨時網址測試。之後會換成 AMaS 的應用程式和固定網址，**換的時候只改環境變數，不改程式、不重新打包**（見第 5 節的設定端點）。

## 3. 怎麼分辨「在 Discord 裡」

- Discord 打開活動時，網址會帶 `frame_id` 等參數。網址的 query 有 `frame_id` → 活動模式；沒有 → 原本的奪旗大廳。
- 判斷寫成一個純函式（輸入 `location.search`，回傳是否為活動模式），要有測試。
- 網頁入口改成一個很小的分流檔（例如 `web/src/entry.ts`），`web/index.html` 改載入它：
  - 活動模式：只載入入口畫面的程式（`web/src/activity/` 下），**不能載入奪旗的 `main.ts`，也不能連 `/ws`**。
  - 不是活動模式：載入原本的 `main.ts`，行為完全不變。
  - 用動態 `import()` 分開載入，讓兩邊的程式互不影響。`main.ts` 本身不要改。
- 奪旗的畫面元素在 `index.html` 裡一開始都是 `hidden`，活動模式下維持隱藏即可；入口畫面的元素可以加在 `index.html`，或由程式自己建立。活動模式下網頁標題改成「遊戲室」。
- 入口畫面的樣式寫在自己的樣式檔（例如 `web/src/activity/activity.css`），由入口畫面的程式自己載入。奪旗的 `web/src/style.css` 不要改。
- 純函式（分辨模式、名字、頭像網址、排序）放在**不引用 SDK** 的檔案裡，測試才能在沒有瀏覽器的環境直接跑。

## 4. 入口畫面的流程

開啟後依序做下面幾步，畫面上用一條簡單的進度顯示目前在哪一步（文字即可，例如「連線中…」「確認身分…」「開門…」）：

1. **連線**：向伺服器取得設定（第 5 節的 `GET /api/activity/config`），用拿到的應用程式 ID 建立 SDK，等待 SDK 的 `ready()`。
2. **確認身分**：
   1. 呼叫 SDK 的 `commands.authorize`：`client_id` 是應用程式 ID、`response_type: "code"`、`state: ""`、`prompt: "none"`、`scope: ["identify"]`。拿到一次性的 `code`。
   2. 把 `code` 送到伺服器（`POST /api/activity/token`），伺服器換成 `access_token` 回傳。
   3. 呼叫 SDK 的 `commands.authenticate({ access_token })`。回傳空值視為失敗。成功後得到自己的使用者資料。
3. **開門**：呼叫 SDK 的 `commands.getActivityInstanceConnectedParticipants()` 取得目前在這個活動裡的人（舊名字 `getInstanceConnectedParticipants` 在 2026-10 被 Discord 標為之後會移除，不要用），並訂閱 `ACTIVITY_INSTANCE_PARTICIPANTS_UPDATE` 事件，人數變化時更新清單。
4. 顯示入口畫面（第 6 節）。

失敗時：

- 任何一步失敗：停在那一步，顯示白話的錯誤訊息和「重新試一次」按鈕（重新整理頁面即可）。
- `commands.authorize` 這一步失敗（使用者在授權視窗按取消，或其他原因，不用分辨）：顯示「要授權才能進遊戲室」和「重新試一次」。
- 伺服器回應「還沒設定」（503）：顯示「遊戲室還沒設定好，請找管理員」。
- 不要在畫面或瀏覽器主控台印出 `code`、`access_token`。

## 5. 伺服器

新增兩個 HTTP 端點（例如寫在 `server/discordActivity.ts`），在 `server/main.ts` 裡**比網頁檔案（正式模式）和 Vite（開發模式）更早處理**。路徑不是這兩個的請求，照原本的方式處理。

兩個端點共通：

- 比對路徑時忽略 `?` 後面的部分（例如 `/api/activity/config?x=1` 也算設定端點）。
- 所有回應（成功和錯誤）都加 `Cache-Control: no-store`，不讓瀏覽器或代理留下舊的內容。
- 回應內容一律是 JSON；錯誤回應的格式是 `{ "error": "<白話訊息>" }`。

### `GET /api/activity/config`

- 回傳 `{ "clientId": "<應用程式 ID>" }`。
- 讀環境變數 `DISCORD_CLIENT_ID`。沒設定時回 503 和白話訊息。
- 方法不是 GET：405。
- 用途：網頁不用在打包時寫死應用程式 ID。之後從測試用應用程式換成 AMaS 的應用程式，只改伺服器的環境變數。

### `POST /api/activity/token`

- 請求內容：JSON `{ "code": "<字串>" }`。
- 伺服器用 `fetch` 送到 `https://discord.com/api/oauth2/token`：
  - `Content-Type: application/x-www-form-urlencoded`
  - 內容：`client_id`（`DISCORD_CLIENT_ID`）、`client_secret`（`DISCORD_CLIENT_SECRET`）、`grant_type=authorization_code`、`code`
  - 逾時 10 秒。
- 成功：只回傳 `{ "access_token": "<Discord 回的 access_token>" }`，Discord 回應的其他欄位（例如 refresh token）一律不回傳。
- 錯誤處理：

| 狀況 | 回應 |
|---|---|
| 兩個環境變數有任何一個沒設定 | 503 |
| 方法不是 POST | 405 |
| 請求內容超過 4 KB | 413（不要整個讀完再判斷，超過就停） |
| 不是 JSON、沒有 `code`、`code` 不是字串、`code` 是空字串或超過 512 字 | 400 |
| Discord 回非 2xx、逾時、連不上、回應裡沒有 `access_token` | 502 |

- 錯誤回應只放白話訊息，**不能把 Discord 的原始回應內容轉給網頁**。
- 伺服器的紀錄（終端機）只能寫發生了什麼事和 HTTP 狀態碼，**不能印出 `code`、`access_token`、`client_secret`**。
- 程式要能在測試裡替換 `fetch` 和環境變數（例如把它們當參數傳進處理函式），測試不能真的連 Discord。

### 環境變數

- `DISCORD_CLIENT_ID`、`DISCORD_CLIENT_SECRET`。放在 repo 根目錄的 `.env`（`.gitignore` 已經排除 `.env`，不能 commit）。
- 新增 `.env.example`，只寫變數名稱和說明，不寫真的值。
- `npm run dev`、`npm start` 改成啟動時自動讀 `.env`，檔案不存在也能正常啟動（例如 Node 的 `--env-file-if-exists=.env`；`package.json` 的 `engines` 是 `>=22.18`，請確認這個版本支援）。
- 沒有設定這兩個變數時，伺服器照常啟動，奪旗大廳照常可以玩，只有兩個新端點回 503。啟動時在終端機印一行提示「Discord 活動未設定」。

## 6. 入口畫面

- 標題「遊戲室」。
- 「誰在這裡」清單：每個人一行，顯示頭像和名字，自己那一行標「你」。排序：自己第一個，其他人照名字排。
  - 名字：有 `global_name` 用 `global_name`，沒有用 `username`。（伺服器暱稱需要額外的授權，這一版不做。）
  - 頭像：有 `avatar` 時是 `/cdn/avatars/<使用者 ID>/<avatar>.png?size=64`；沒有時用 Discord 的預設頭像 `/cdn/embed/avatars/<編號>.png`，編號是「使用者 ID 往右移 22 位元後除以 6 的餘數」（ID 超過 JavaScript 數字的精確範圍，要用 `BigInt` 計算）。圖片載入失敗時改顯示名字的第一個字。
  - `/cdn` 開頭的網址要經過 Discord 代理轉到 `cdn.discordapp.com`（使用者會在開發者後台加這條 URL Mapping，見第 8 節）。不要直接連 `cdn.discordapp.com`。
  - 名字、頭像網址、排序寫成純函式，要有測試。
- 遊戲區塊：先放一段文字「遊戲準備中，之後會在這裡開放」。不要列出奪旗或任何遊戲的按鈕。
- 版面在一般電腦的 Discord 視窗裡要能完整看到，不用捲動也能看到「誰在這裡」。手機版面能看就好，不用細調。

## 7. 在 Discord 裡測試的方式

- 一律用正式模式：`npm run build` 後 `npm start`，再用 Cloudflare 臨時網址把 `http://localhost:3000` 開給 Discord（`cloudflared tunnel --url http://localhost:3000`）。
- 開發模式（`npm run dev`）不需要支援在 Discord 裡使用。
- PR 說明要寫出「怎麼自己試」的完整步驟（含第 8 節使用者要做的設定），指令要能在 Windows 直接複製執行。

## 8. 使用者在 Discord 開發者後台要做的設定（寫進 README，不是程式）

在測試用應用程式上：

1. Activities → Settings：開啟 Activities（使用者已經開了）。
2. Activities → URL Mappings（**順序很重要**：開頭重疊的兩條，比較短的要放最後，否則長的那條永遠用不到。所以 `/cdn` 在前、`/` 在最後）：
   - `/cdn` → `cdn.discordapp.com`
   - `/` → Cloudflare 臨時網址的主機名稱（例如 `xxxx.trycloudflare.com`，不含 `https://`）。臨時網址每次重開都會變，要跟著改。
3. OAuth2 → Redirects：加一筆 `https://127.0.0.1`（Discord 要求要有，實際上不會用到）。
4. OAuth2 → Client Secret：按 Reset Secret，把 Client ID 和 Client Secret 填進 `.env`。
5. 在 Discord 用戶端開啟開發者模式（使用者設定 → 進階 → 開發者模式），到測試伺服器的語音或文字頻道，從應用程式啟動器（App Launcher）打開這個活動。在文字頻道找不到時，先進語音頻道再找（Discord 官方的測試說明是從語音頻道開）。還是找不到，再用 OAuth2 → URL Generator 勾 `applications.commands`，把測試用應用程式加進測試伺服器。

## 9. 套件

- 這次允許新增 `@discord/embedded-app-sdk`。其他要加的話在 PR 說明寫原因。

## 10. 必須涵蓋的測試

伺服器（不能真的連 Discord，用假的 `fetch`）：

- `GET /api/activity/config`：有設定時回傳 `clientId`；沒設定時 503；方法不對 405；網址帶 `?` 參數也能用。
- 兩個端點的回應都有 `Cache-Control: no-store`。
- `POST /api/activity/token`：
  - 沒設定環境變數：503，而且不會呼叫 `fetch`。
  - 方法不對：405。
  - 內容超過 4 KB：413。
  - 不是 JSON、沒有 `code`、`code` 不是字串、空字串、超過 512 字：400，而且不會呼叫 `fetch`。
  - 送給 Discord 的請求：網址、`Content-Type`、四個欄位都正確。
  - Discord 回成功：回應只有 `access_token`（Discord 回應裡多放的欄位，例如 `refresh_token`，不能出現在回應裡）。
  - Discord 回非 2xx、`fetch` 丟例外、逾時、回應沒有 `access_token`：502，回應內容不含 Discord 的原始回應。
  - 任何回應內容都不含 `client_secret` 的值。
  - 終端機紀錄不含 `code`、`access_token`、`client_secret` 的值。
- 不是這兩個路徑的請求，照原本的方式處理（例如 `/` 還是送網頁）。

網頁（純函式）。測試檔放 `web/tests/`，並在 `vitest.config.ts` 的 `include` 加上 `web/tests/**/*.test.ts`（現在的設定只會找 `games/` 和 `server/tests/`）、在 `tsconfig.json` 的 `include` 加上 `web/tests/**/*.ts`（型別檢查才會看到）：

- 有 `frame_id` 是活動模式；沒有不是。
- 名字：有 `global_name` 用它，沒有用 `username`。
- 頭像網址：有 `avatar`；沒有 `avatar` 時的預設頭像編號（用一個超過 `Number` 精確範圍的真實格式 ID 驗證）。
- 排序：自己第一個，其他人照名字。

原本的測試全部要通過。畫面部分不用寫自動測試，在 PR 說明寫出實際在 Discord 裡試過哪些情況（至少：一個人打開、第二個人加入後清單更新、第二個人離開後清單更新、在瀏覽器直接開 localhost 還是奪旗大廳）。

## 11. 這一版不做

- 把奪旗或任何遊戲接進活動
- 活動模式連 `/ws`、多人房間、同一個活動裡的人一起進同一個房間
- 伺服器暱稱、頭像以外的個人資料
- 跟 AMaS Bot 的連動（AMaS 的指令、卡片之後由 AMaS 那邊做）
- 部署到伺服器、Docker、固定網址
- 美術素材、立繪、動畫、音效
- 手機版面的細部調整
