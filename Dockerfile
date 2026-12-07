# check=skip=InvalidDefaultArgInFrom
# game-room 正式環境的 image（對應 docs/deploy-v1.md 第 4、5 節）。
#
# 請用打包腳本 deploy/build_release.ps1 來 build，不要直接 docker build：
# 腳本會把 Node image 的 digest（node@sha256:…）和 commit 資訊用 build arg 傳進來。
#
# 寫死的 Node 版本：node:24.23.0-trixie-slim。
# 要換版本時，這裡兩個階段的版本檢查（v24.23.0）和 deploy/build_release.ps1 的 $NodeTag 要一起改，
# 而且這是「部署契約」的項目，PR 說明要寫「部署影響」。

# 由打包腳本傳入，例如 node@sha256:0123…（沒有預設值：沒傳就 build 失敗）。
# 第一行的 check=skip 是關掉 docker 對「這個 ARG 沒有預設值」的提醒，這裡是故意不給預設值
ARG NODE_IMAGE

# ───────── 打包階段：產生 web/dist/ ─────────
FROM ${NODE_IMAGE} AS build

# 防止 digest 傳錯：版本或 CPU 架構不對就讓 build 失敗（版本寫死在這裡，不能用 build arg 改）
RUN node -e "if (process.version !== 'v24.23.0' || process.arch !== 'x64') { console.error('Node 版本或架構不對：' + process.version + ' ' + process.arch + '，應該是 v24.23.0 x64'); process.exit(1); }"

WORKDIR /app

# 先只複製套件清單再安裝，套件沒變時 docker 可以沿用上次裝好的結果
COPY package.json package-lock.json ./
RUN npm ci

# 網頁打包需要的檔案（測試資料夾已由 .dockerignore 排除）
COPY tsconfig.json vite.config.ts ./
COPY web/ web/
COPY games/ games/
COPY server/ server/
RUN npm run build

# ───────── 執行階段 ─────────
FROM ${NODE_IMAGE} AS runtime

RUN node -e "if (process.version !== 'v24.23.0' || process.arch !== 'x64') { console.error('Node 版本或架構不對：' + process.version + ' ' + process.arch + '，應該是 v24.23.0 x64'); process.exit(1); }"

ENV NODE_ENV=production
WORKDIR /app

# 只裝執行時需要的套件（不裝 vite、vitest、typescript 這些開發用的）
COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force

# 只放伺服器、遊戲邏輯、打包好的網頁。檔案擁有者是 root，執行身分 node 只能讀不能改
COPY server/ server/
COPY games/ games/
COPY --from=build /app/web/dist/ web/dist/

# 放在最後：commit 每次都不同，放前面會讓上面每一步都要重做
ARG GAME_ROOM_COMMIT
ARG GAME_ROOM_RELEASE
RUN test -n "${GAME_ROOM_COMMIT}" && test -n "${GAME_ROOM_RELEASE}" || { echo '缺少 GAME_ROOM_COMMIT 或 GAME_ROOM_RELEASE，請用 deploy/build_release.ps1 打包' >&2; exit 1; }
LABEL org.opencontainers.image.title="game-room" \
      org.opencontainers.image.version="${GAME_ROOM_RELEASE}" \
      org.opencontainers.image.revision="${GAME_ROOM_COMMIT}"

USER node
EXPOSE 3000
CMD ["node", "server/main.ts"]
