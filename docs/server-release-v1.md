# 伺服器上的換版與退版腳本（server release v1）說明

這份文件是「在伺服器上用一個腳本把 game-room 換成新版本、出問題時退回上一版」第一版的實作依據，也是使用說明（第 11 節）。

文件沒寫到的情況，請先提問，不要自行決定。

## 1. 目標

- 取代目前手動的部署步驟（搬檔、載入 image、核對 image ID、改 compose、啟動、確認）和手動退版。
- 腳本跑在伺服器上，有三個功能：
  - `status`：看現在跑的是哪一版、上一版是哪一版、遊戲室有沒有正常回應。**不改任何東西。**
  - `deploy <release.json 的路徑>`：換成打包好的新版本。
  - `rollback`：退回上一版。
- 換版或退版之後，腳本自己確認遊戲室正常；不正常就**自動換回原本的版本**。
- 這一版只加腳本、測試、文件。**不改 `server/`、`web/`、`games/` 的程式，不改 `Dockerfile`、`.dockerignore`、`deploy/build_release.ps1`，不改 `docs/deploy-v1.md` 第 4 節「部署契約」。**

## 2. 分工與安裝

- 腳本放在這個 repo 的 `deploy/server/gameroom_release.py`，測試放 `deploy/server/test_gameroom_release.py`。
- 伺服器上的安裝位置是 `/srv/gameroom/bin/gameroom-release`（root 擁有、權限 700）。**第一次安裝與之後重新安裝，由 AMaS 的 Claude Project 給步驟**（伺服器的部署方式歸 AMaS Project 管）。
- 改到 `deploy/server/` 的檔案或這份文件時，PR 說明要寫「部署影響」：伺服器上的腳本要重新安裝。這種 PR 先不要部署，交給 AMaS Project 審查。
- **用 Python 寫**：伺服器不裝 Node（`docs/deploy-v1.md` 第 3 節），Ubuntu 內建 Python 3。只能用標準函式庫，不裝任何套件。要能在 **Python 3.10 以上**執行。
- 檔案第一行是 `#!/usr/bin/env python3`。檔案用 UTF-8、LF 換行（`.gitattributes` 已經會處理）。

## 3. 固定的值

寫在腳本最上面，不做成指令參數（避免打錯）。測試要能換成暫存資料夾裡的路徑（例如用一個設定物件傳進去），不能碰到真的路徑。

| 名稱 | 值 |
|---|---|
| compose 檔 | `/srv/gameroom/compose.prod.yaml` |
| compose project | `gameroom-prod` |
| 服務名稱 | `game-room` |
| 容器名稱 | `gameroom-prod-game-room-1` |
| 打包檔資料夾 | `/srv/gameroom/releases` |
| 紀錄檔（目前與上一版） | `/srv/gameroom/deploy-state.json` |
| 歷史紀錄 | `/srv/gameroom/deploy-history.log` |
| 鎖定檔 | `/srv/gameroom/.deploy.lock` |
| 公開檢查網址 | `https://gameroom.ravenchlab.com/api/activity/config` |
| 等容器啟動最多 | 60 秒（每 2 秒看一次） |
| 啟動後再觀察 | 10 秒 |
| 等公開檢查最多 | 60 秒（每 3 秒試一次，每次最多等 10 秒） |

- docker 指令一律是 `docker --context default …`；compose 指令一律是 `docker --context default compose -p gameroom-prod -f <compose 檔> …`。
- 每個子程序都加環境變數 `COMPOSE_DISABLE_ENV_FILE=1`（其他環境變數照原樣傳下去）。
- 子程序一律用參數清單執行，不經過 shell（不用 `shell=True`）。

## 4. 安全規則（一定要遵守）

- **秘密不能出現在畫面上**：
  - 不讀 `/etc/game-room/` 底下的任何檔案。
  - `compose config` 只能用 `config --quiet`（不加 `--quiet` 會把 env 檔的秘密印出來）。不用 `config` 的其他輸出（`--format`、`--images` 也不用）。
  - `docker inspect`、`docker image inspect` 一律帶 `--format`，只取第 5～9 節列出的欄位。**不能取整份資料**（容器的整份資料裡有環境變數，也就是秘密）。
  - 公開檢查只看 HTTP 狀態碼，不讀、不印回應內容。
  - 要印 log 時只印 game-room 容器這次啟動之後的最後 30 行（依部署契約，game-room 的 log 沒有秘密）。不印 cloudflared 的 log。
- **只動 game-room**：啟動一律用 `up -d --no-deps game-room`。不碰 cloudflared 服務，不執行 `down`、`stop`、`restart`。
- **不刪東西**：不刪 image、打包檔、compose 的備份檔（不執行 `image prune`、`rm`）。
- 一定要用 root 執行（有效使用者 ID 是 0），不是的話印「請先 `sudo -i` 再執行」並結束。
- 同時只能有一個 `deploy` 或 `rollback` 在跑：用鎖定檔（`fcntl.flock`，拿不到鎖就馬上結束，印「另一個部署或退版正在進行」）。`status` 不用鎖。
- 寫檔（compose、紀錄檔）一律先寫到同一個資料夾的暫存檔、權限設成 600，再用 `os.replace` 換上去，避免寫到一半的檔案。
- 只能用到 Unix 才有的模組（例如 `fcntl`）的地方，在函式裡面才 import，讓測試檔在別的環境也能被載入。

## 5. 找出「現在跑的版本」

`deploy`、`rollback` 開始時都先做這件事，`status` 也會用到：

1. 讀容器 `gameroom-prod-game-room-1` 的 `{{.Image}}`（image ID，`sha256:` 加 64 個小寫十六進位字）。容器不存在就停下來。
2. compose 檔裡，這個 ID 的完整字串要**剛好出現一次**。0 次或 2 次以上就停下來（代表 compose 被手動改過），印「compose 檔跟正在跑的容器對不起來，請帶回 AMaS Project」。
3. 紀錄檔：
   - **不存在**：第一次使用。用步驟 1 的 ID 建立紀錄檔，`current` 是它、`previous` 是空的（`null`）；commit 從 image 的 label 讀（`docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' <ID>`），讀不到就記空字串。歷史紀錄寫一行 `init`。印「第一次使用，已建立紀錄檔」。
   - **存在**：`current.image_id` 要等於步驟 1 的 ID，不等就停下來，印「紀錄檔跟正在跑的容器對不起來，請帶回 AMaS Project」。

## 6. `deploy` 的流程

指令：`gameroom-release deploy <release.json 的路徑>`。路徑可以在任何資料夾（通常是 `/home/ch/`）。

1. 檢查 root、拿鎖、compose 檔存在、`compose config --quiet` 成功。
2. 找出現在跑的版本（第 5 節）。
3. **檢查 release.json**（用 `utf-8-sig` 讀，容許 BOM）。以下任何一項不符就停下來、說明是哪一項：
   - `commit`：40 個小寫十六進位字。
   - `commit_short`：等於 `commit` 的前 12 個字。
   - `image_tag`：等於 `game-room:<commit_short>`。
   - `image_id`：`sha256:` 加 64 個小寫十六進位字。
   - `image_tar`：等於 `game-room-<commit_short>-linux-amd64.tar`（不能有資料夾路徑）。
   - `image_tar_sha256`：64 個小寫十六進位字。
   - `self_check`：等於 `OK`。
   - release.json 自己的檔名等於 `game-room-<commit_short>-release.json`。
   - tar 檔要在 release.json 同一個資料夾。
4. 算 tar 檔的 SHA256，要等於 `image_tar_sha256`。不等就停下來（傳檔可能壞了，重新傳一次）。
5. **把兩個檔搬到打包檔資料夾**：
   - release.json 已經在打包檔資料夾：不用搬。
   - 打包檔資料夾裡已經有同名的檔：內容（SHA256）一樣就直接用那邊的，原本的檔不動，印一行說明；不一樣就停下來。
   - 沒有同名的檔：搬過去，權限改成 600。
6. **載入**：`docker image load -i <tar>`。
7. **核對 ID**：`docker image inspect --format '{{.Id}}' <image_tag>` 要等於 `image_id`。
   - 不等，但等於 release.json 的 `image_config_id`：停下來，印「伺服器的 Docker 存 image 的方式跟以前不一樣，請帶回 AMaS Project」。
   - 其他不等：停下來。
   - 再確認 image 的 label `org.opencontainers.image.revision` 等於 `commit`，不等就停下來。
8. 新 ID 等於現在跑的 ID：印「正式環境已經是這一版，不用換」，**結束，不改任何東西**（結束代碼 0）。
9. 新 ID 已經出現在 compose 檔裡（例如跟 cloudflared 的 ID 一樣）：停下來。
10. **確認**：印出「現在：`<commit_short>`（`<ID 前 19 字>`）→ 新：`<commit_short>`（`<ID 前 19 字>`）」，問「確定要換嗎？輸入 yes 繼續：」。輸入不是 `yes`（包括直接按 Enter、輸入結束）就印「已取消，沒有變更」，結束（結束代碼 0）。
11. **備份 compose**：複製成 `compose.prod.yaml.bak-<UTC 時間 YYYYMMDDTHHMMSSZ>`（保留權限）。
12. **換 compose**：把現在的 ID 字串換成新 ID（剛好一處）→ 寫到暫存檔 → 用暫存檔跑一次 `compose -f <暫存檔> config --quiet`（project 名稱一樣）→ 成功才 `os.replace` 換上去。失敗就刪掉暫存檔、停下來（compose 沒變）。
13. **啟動**：`up -d --no-deps game-room`。
14. **確認正常**（第 8 節）。
15. **成功**：更新紀錄檔（`previous` ← 原本的 `current`，`current` ← 新版本）、歷史紀錄寫一行，印出結果（第 10 節）。
16. **第 13、14 步失敗**（包括 `up` 回傳非 0、按 Ctrl+C）：自動換回原本的版本（第 9 節）。

## 7. `rollback` 的流程

指令：`gameroom-release rollback`。

1. 檢查 root、拿鎖、compose 檔存在、`compose config --quiet` 成功。
2. 找出現在跑的版本（第 5 節）。
3. 紀錄檔的 `previous` 是空的：印「沒有上一版可以退」，結束（結束代碼 1）。
4. 上一版的 image 要還在伺服器上（`docker image inspect --format '{{.Id}}' <previous 的 ID>` 成功而且相同）。不在就停下來，印「上一版的 image 不在伺服器上，可以用它的 release.json 重新 deploy」。
5. 上一版的 ID 已經出現在 compose 檔裡：停下來。
6. **確認**：跟 `deploy` 第 10 步一樣，問題改成「確定要退回上一版嗎？輸入 yes 繼續：」。
7. 備份 compose、換 compose、啟動、確認正常：跟 `deploy` 第 11～14 步一樣。
8. **成功**：紀錄檔的 `current` 和 `previous` 對調、歷史紀錄寫一行，印出結果。所以連續退兩次會回到原本的版本。
9. **失敗**：自動換回退版前的版本（第 9 節）。
- 要退到比上一版更早的版本：用那一版的 release.json（在打包檔資料夾裡）跑 `deploy`。

## 8. 確認正常

`deploy`、`rollback`、自動換回都用同一套檢查。目標是一個 image ID。

1. **容器**（最多等 60 秒，每 2 秒看一次）。用 `docker inspect --format` 讀 `{{.Image}}`、`{{.State.Status}}`、`{{.RestartCount}}`、`{{.State.StartedAt}}`，用 `docker logs --since <StartedAt> gameroom-prod-game-room-1`（stdout 和 stderr 都收，用 UTF-8 解碼、解不開的字換掉）讀這次啟動之後的 log。全部符合才通過：
   - image 是目標 ID；
   - 狀態是 `running`；
   - `RestartCount` 是 0；
   - log 裡有 `伺服器已啟動（正式模式）`。
   - log 裡出現 `Discord 活動未設定` 時**馬上判定失敗**（環境變數沒進去）。
2. **再觀察 10 秒**：之後再讀一次，狀態仍是 `running`、`RestartCount` 仍是 0、image 仍是目標 ID。
3. **公開檢查**（最多 60 秒）：用 `urllib` 對公開檢查網址送 GET（User-Agent 設成 `gameroom-release/1`），回 HTTP 200 就通過。連不上或不是 200 就等 3 秒再試。只印狀態碼。
4. 失敗時印出：哪一項沒通過、最後一次看到的值、game-room 這次啟動之後的 log 最後 30 行。

## 9. 失敗時自動換回

`deploy` 或 `rollback` 換過 compose 之後失敗：

1. 印「新版本沒有通過檢查，自動換回 `<原本的 commit_short>`」。
2. 把第 11 步的備份檔內容寫回 compose 檔（一樣用暫存檔＋`os.replace`），`up -d --no-deps game-room`，用第 8 節檢查原本的 ID。
3. 換回成功：紀錄檔不變，歷史紀錄寫一行，印結果「失敗，已經自動換回 `<原本的 commit_short>`，這次的變更沒有生效」，結束代碼 1。
4. 換回也失敗：歷史紀錄寫一行，印結果「失敗，自動換回也失敗，遊戲室現在可能打不開。請把這個畫面的內容帶到 AMaS Project」，再印 compose 備份檔的路徑，結束代碼 2。紀錄檔不變。

換 compose 之前就失敗的情況（第 6 節第 1～12 步、第 7 節第 1～6 步），伺服器上的東西都沒變，直接結束（結束代碼 1）。搬進打包檔資料夾的檔、載入的 image 留著沒關係。

## 10. 紀錄檔、歷史紀錄、畫面輸出

**紀錄檔** `/srv/gameroom/deploy-state.json`（權限 600）：

```json
{
  "version": 1,
  "current": {
    "image_id": "sha256:…",
    "commit": "40 碼",
    "commit_short": "12 碼",
    "release": "game-room-<12 碼>-release.json",
    "since": "2026-12-10T12:00:00Z"
  },
  "previous": null
}
```

- `release`：用哪一份 release.json 部署的；第一次使用建立時是 `null`。退版對調時整筆一起對調。
- `since`：這一版開始在正式環境跑的時間（UTC）。

**歷史紀錄** `/srv/gameroom/deploy-history.log`（權限 600，只會往後加）：一行一筆，`<UTC 時間> <動作> <結果> <舊 commit_short> -> <新 commit_short>`，用空白隔開。動作與結果：`init ok`、`deploy ok`、`deploy reverted`（失敗、已自動換回）、`deploy broken`（自動換回也失敗）、`rollback ok`、`rollback reverted`、`rollback broken`。`init` 那行的舊版本寫 `-`。取消、沒有變更、換 compose 之前就失敗的不寫。

**畫面輸出**：

- 用繁體中文、白話。每一步開始時印一行（例如「核對 image ID…」），通過時印結果。
- image ID 印前 19 個字（`sha256:` 加 12 碼）。
- 最後一行一定是「結果：…」，只有這幾種：
  - `結果：成功，現在是 <commit_short>（上一版 <commit_short>）`
  - `結果：沒有變更（<原因>）`
  - `結果：失敗，沒有變更（<原因>）`
  - `結果：失敗，已經自動換回 <commit_short>，這次的變更沒有生效`
  - `結果：失敗，自動換回也失敗，遊戲室現在可能打不開`
- 成功時，在結果前面多印一行怎麼退版：`要退回上一版：/srv/gameroom/bin/gameroom-release rollback`。

**結束代碼**：0 成功、沒有變更、取消；1 失敗但伺服器沒變（包括已自動換回）；2 自動換回也失敗。

**`status` 印出**（不改任何東西，紀錄檔不存在也不建立）：

- 紀錄檔的 `current`、`previous`（commit_short、ID 前 19 字、`since`）；沒有紀錄檔時印「還沒有紀錄檔（第一次 deploy 時會建立）」。
- 容器的 image（前 19 字）、狀態、`RestartCount`、`StartedAt`，以及容器的 image 跟紀錄檔的 `current` 一不一樣。
- 現在的 ID 在 compose 檔裡出現幾次（應該是 1）。
- 公開檢查的結果（只試一次，印狀態碼或「連不上」）。
- 最後一行 `結果：正常` 或 `結果：有地方不對（<哪一項>）`。

## 11. 使用方式

**換新版本**

1. Windows 11：照 README「正式環境打包」在 game-room repo 打包（`git switch main` → `git pull --ff-only` → `powershell -ExecutionPolicy Bypass -File deploy\build_release.ps1 -Ref origin/main -OutDir D:\game-room-release`）。
2. 用 scp 把 `D:\game-room-release` 裡這次的 `game-room-<12 碼>-linux-amd64.tar` 和 `game-room-<12 碼>-release.json` 傳到伺服器 `ch` 的家目錄。
3. 登入伺服器，`sudo -i`，執行：
   ```bash
   /srv/gameroom/bin/gameroom-release deploy /home/ch/game-room-<12 碼>-release.json
   ```
   畫面問「確定要換嗎？」時輸入 `yes`。
4. 看最後一行「結果：」。成功後在 Discord 打開遊戲室，確認這次改的東西有出現。

**退回上一版**

```bash
/srv/gameroom/bin/gameroom-release rollback
```

**看現在的狀態**

```bash
/srv/gameroom/bin/gameroom-release status
```

**什麼時候帶回 AMaS Project**：「結果：」是「自動換回也失敗」；畫面寫「請帶回 AMaS Project」；或 `status` 的結果是「有地方不對」而且自己看不出原因。

## 12. 測試

- `deploy/server/test_gameroom_release.py`，用標準函式庫的 `unittest`。**不能呼叫真的 docker、不能連網、不能碰真的 `/srv`、`/etc` 路徑**：docker、網路、時間、輸入（yes）、有效使用者 ID 都換成假的，檔案放在暫存資料夾。
- 假的 docker 要把每次呼叫的參數記下來，測試檢查：
  - `config` 一定帶 `--quiet`；
  - `inspect`、`image inspect` 一定帶 `--format`；
  - `up` 一定是 `up -d --no-deps game-room`；
  - 沒有 `down`、`stop`、`restart`、`rm`、`prune`；
  - 每次都帶 `--context default`、`COMPOSE_DISABLE_ENV_FILE=1`。
- 至少要有這些情況（測試名稱用中文寫出在驗證什麼）：
  - release.json 每一個欄位不符的情況各一個；`image_tar` 帶資料夾路徑；tar 的 SHA256 不符。
  - 搬檔：已經在打包檔資料夾；同名同內容；同名不同內容。
  - 載入後 ID 不符；ID 等於 `image_config_id`；label 的 commit 不符。
  - 現在的 ID 在 compose 裡出現 0 次、2 次；紀錄檔跟容器對不起來；容器不存在。
  - 第一次使用建立紀錄檔（`previous` 是 `null`、歷史紀錄有 `init`）。
  - 新版本等於現在的版本：沒有變更、沒有備份檔、compose 沒變。
  - 輸入不是 `yes`：沒有變更、沒有備份檔。
  - 成功：compose 裡新 ID 剛好一處、**cloudflared 的 ID 沒變**、有備份檔、紀錄檔 `current`／`previous` 正確、歷史紀錄一行、結束代碼 0。
  - 檢查失敗的每一種原因（image 不對、沒有 `running`、`RestartCount` 不是 0、等不到啟動訊息、出現「Discord 活動未設定」、觀察 10 秒內重啟、公開檢查不是 200）→ 自動換回：compose 回到原本內容、紀錄檔沒變、結束代碼 1。
  - `up` 回傳非 0 → 自動換回。
  - 自動換回也失敗 → 結束代碼 2。
  - `rollback`：沒有上一版；上一版 image 不在；成功後對調；連續退兩次回到原本的版本；失敗自動換回。
  - `status`：不改任何檔案（紀錄檔不存在時也不建立）。
  - 不是 root → 停下來；拿不到鎖 → 停下來。
  - 換 compose 時暫存檔的 `config --quiet` 失敗 → compose 沒變。
- 執行方式（Windows 用 Docker Desktop 跑一次性的 container，測最低支援的 Python 3.10）：
  ```powershell
  docker run --rm -v "${PWD}:/src" -w /src python:3.10-slim python -m unittest discover -s deploy/server -v
  ```
- GitHub Actions 的 CI 加一步：`python3 -m unittest discover -s deploy/server -v`（`ubuntu-latest` 內建 Python 3）。
- `npm test`、`npm run typecheck` 照常通過（這一版不改程式）。

## 13. 文件

- `README.md` 的「正式環境打包」最後加一小段「部署到伺服器」：打包好的檔案用伺服器上的部署腳本換版，說明見 `docs/server-release-v1.md` 第 11 節。
- `CLAUDE.md` 的「部署契約」加一條：改到 `deploy/server/` 的檔案或 `docs/server-release-v1.md` 時，PR 說明也要寫「部署影響」（伺服器上的腳本要重新安裝）。
- `docs/deploy-v1.md` 第 2 節第 2 點，括號裡的「部署由 AMaS 的 Claude Project 負責規劃」改成「部署方式由 AMaS 的 Claude Project 負責；平常換版照 `docs/server-release-v1.md`」。第 4 節不改。
