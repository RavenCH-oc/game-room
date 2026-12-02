// Discord 活動入口的兩個 HTTP 端點（docs/activity-v1.md 第 5 節）：
//   GET  /api/activity/config  告訴網頁應用程式 ID（網頁不用在打包時寫死）
//   POST /api/activity/token   把網頁拿到的一次性 code 送去 Discord 換 access_token
//
// 為了能測試，環境變數、fetch、終端機紀錄都由外面傳進來；測試傳假的，不會真的連 Discord。
// 終端機紀錄只寫發生了什麼事和 HTTP 狀態碼，絕對不能印出 code、access_token、client_secret。

import type { IncomingMessage, ServerResponse } from 'node:http';
import type { Readable } from 'node:stream';
import { DISCORD_ACTIVITY_CONFIG } from './config.ts';

export const ACTIVITY_CONFIG_PATH = '/api/activity/config';
export const ACTIVITY_TOKEN_PATH = '/api/activity/token';
export const DISCORD_TOKEN_URL = 'https://discord.com/api/oauth2/token';

/** 兩個端點會讀的環境變數 */
export interface ActivityEnv {
  DISCORD_CLIENT_ID?: string | undefined;
  DISCORD_CLIENT_SECRET?: string | undefined;
}

export interface ActivityApiOptions {
  /** 環境變數（正式執行傳 process.env；測試傳假的） */
  env: ActivityEnv;
  /** 向 Discord 送請求用的 fetch（測試傳假的） */
  fetch: typeof fetch;
  /** 寫一行終端機紀錄 */
  log: (message: string) => void;
  /** 換 token 最多等幾毫秒。沒給就用設定檔的 10 秒；測試可以改短 */
  tokenExchangeTimeoutMs?: number;
}

type HttpHandler = (request: IncomingMessage, response: ServerResponse) => void;

const LOG_PREFIX = '[Discord 活動]';

const MESSAGES = {
  notConfigured: '遊戲室還沒設定好，請找管理員。',
  configMethod: '這個網址只接受 GET。',
  tokenMethod: '這個網址只接受 POST。',
  tooLarge: '送來的內容太大。',
  badRequest: '送來的內容格式不對。',
  discordFailed: '向 Discord 確認身分失敗，請再試一次。',
  unexpected: '伺服器發生預期外的錯誤，請再試一次。',
} as const;

/**
 * 把兩個活動端點放在原本的處理方式前面。
 * 路徑是這兩個的自己處理；其他請求原封不動交給 fallback（正式模式是網頁檔案，開發模式是 Vite）。
 */
export function withActivityApi(options: ActivityApiOptions, fallback: HttpHandler): HttpHandler {
  return (request, response) => {
    const path = pathWithoutQuery(request.url);
    if (path === ACTIVITY_CONFIG_PATH) {
      handleConfig(request, response, options);
      return;
    }
    if (path === ACTIVITY_TOKEN_PATH) {
      handleToken(request, response, options).catch(() => {
        // 保險：正常情況不會走到這裡。不印錯誤內容，避免把機密帶進紀錄
        options.log(`${LOG_PREFIX} 換 token 時發生預期外的錯誤（HTTP 500）`);
        sendJson(response, 500, { error: MESSAGES.unexpected });
      });
      return;
    }
    fallback(request, response);
  };
}

/** 沒有設定（不存在或是空白）的環境變數名稱。啟動時用來印提示 */
export function missingActivityEnv(env: ActivityEnv): string[] {
  const missing: string[] = [];
  if (!readEnvValue(env.DISCORD_CLIENT_ID)) missing.push('DISCORD_CLIENT_ID');
  if (!readEnvValue(env.DISCORD_CLIENT_SECRET)) missing.push('DISCORD_CLIENT_SECRET');
  return missing;
}

// ───────── GET /api/activity/config ─────────

function handleConfig(request: IncomingMessage, response: ServerResponse, options: ActivityApiOptions): void {
  const clientId = readEnvValue(options.env.DISCORD_CLIENT_ID);
  if (!clientId) {
    sendJson(response, 503, { error: MESSAGES.notConfigured });
    return;
  }
  if (request.method !== 'GET') {
    sendJson(response, 405, { error: MESSAGES.configMethod }, { Allow: 'GET' });
    return;
  }
  sendJson(response, 200, { clientId });
}

// ───────── POST /api/activity/token ─────────

async function handleToken(request: IncomingMessage, response: ServerResponse, options: ActivityApiOptions): Promise<void> {
  const reply = (status: number, body: object, what: string, extraHeaders: Record<string, string> = {}) => {
    options.log(`${LOG_PREFIX} 換 token：${what}（回 HTTP ${status}）`);
    sendJson(response, status, body, extraHeaders);
  };

  const clientId = readEnvValue(options.env.DISCORD_CLIENT_ID);
  const clientSecret = readEnvValue(options.env.DISCORD_CLIENT_SECRET);
  if (!clientId || !clientSecret) {
    reply(503, { error: MESSAGES.notConfigured }, '伺服器沒有設定 DISCORD_CLIENT_ID 或 DISCORD_CLIENT_SECRET');
    return;
  }
  if (request.method !== 'POST') {
    reply(405, { error: MESSAGES.tokenMethod }, `請求方法不是 POST`, { Allow: 'POST' });
    return;
  }

  // 超過 4 KB 就停：有寫內容長度的先看長度，連讀都不讀；沒寫的邊讀邊算
  const maxBytes = DISCORD_ACTIVITY_CONFIG.tokenRequestMaxBytes;
  const declaredLength = Number(request.headers['content-length']);
  const body =
    Number.isFinite(declaredLength) && declaredLength > maxBytes
      ? ({ kind: 'tooLarge' } as const)
      : await readBodyWithLimit(request, maxBytes);
  if (body.kind === 'tooLarge') {
    // 剩下沒讀的內容不再接收：回應後關掉這條連線
    reply(413, { error: MESSAGES.tooLarge }, '送來的內容超過 4 KB', { Connection: 'close' });
    return;
  }
  if (body.kind === 'failed') {
    // 對方在送完之前就斷線了，沒有人能收到回應
    options.log(`${LOG_PREFIX} 換 token：請求還沒送完連線就中斷了`);
    response.destroy();
    return;
  }

  const code = parseCode(body.text);
  if (code === null) {
    reply(400, { error: MESSAGES.badRequest }, '送來的內容不是 JSON，或 code 不對');
    return;
  }

  const result = await exchangeCodeForToken(code, { clientId, clientSecret }, options.fetch, {
    timeoutMs: options.tokenExchangeTimeoutMs ?? DISCORD_ACTIVITY_CONFIG.tokenExchangeTimeoutMs,
  });
  if (!result.ok) {
    reply(502, { error: MESSAGES.discordFailed }, `向 Discord 換 token 失敗：${result.reason}`);
    return;
  }
  // 只回傳 access_token，Discord 回應裡的其他欄位（例如 refresh_token）一律不送給網頁
  reply(200, { access_token: result.accessToken }, '成功');
}

export type BodyReadResult = { kind: 'ok'; text: string } | { kind: 'tooLarge' } | { kind: 'failed' };

/**
 * 讀請求內容，最多 maxBytes 個位元組。
 * 一超過就停止讀取（暫停資料流、不再收集），不會整個讀完再判斷。
 */
export function readBodyWithLimit(stream: Readable, maxBytes: number): Promise<BodyReadResult> {
  return new Promise((resolve) => {
    const chunks: Buffer[] = [];
    let totalBytes = 0;
    let settled = false;

    const finish = (result: BodyReadResult) => {
      if (settled) return;
      settled = true;
      stream.off('data', onData);
      stream.off('end', onEnd);
      stream.off('error', onFailed);
      stream.off('close', onFailed);
      resolve(result);
    };
    const onData = (chunk: Buffer | string) => {
      const buffer = typeof chunk === 'string' ? Buffer.from(chunk) : chunk;
      totalBytes += buffer.length;
      if (totalBytes > maxBytes) {
        stream.pause();
        finish({ kind: 'tooLarge' });
        return;
      }
      chunks.push(buffer);
    };
    const onEnd = () => finish({ kind: 'ok', text: Buffer.concat(chunks).toString('utf8') });
    // 還沒讀完就出錯或關閉（例如對方斷線）
    const onFailed = () => finish({ kind: 'failed' });

    stream.on('data', onData);
    stream.on('end', onEnd);
    stream.on('error', onFailed);
    stream.on('close', onFailed);
  });
}

/**
 * 從請求內容取出 code。格式不對時回傳 null：
 * 不是 JSON、不是物件、沒有 code、code 不是字串、空字串、超過 512 字。
 */
export function parseCode(text: string): string | null {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    return null;
  }
  if (typeof data !== 'object' || data === null || Array.isArray(data)) return null;
  const code: unknown = (data as Record<string, unknown>).code;
  if (typeof code !== 'string') return null;
  if (code.length === 0 || code.length > DISCORD_ACTIVITY_CONFIG.codeMaxLength) return null;
  return code;
}

export type ExchangeResult = { ok: true; accessToken: string } | { ok: false; reason: string };

/**
 * 把 code 送到 Discord 換 access_token。
 * 從送出到讀完 Discord 的回應，整段超過 timeoutMs 就算逾時（就算 fetch 不理會中止訊號也一樣）。
 * 失敗原因只寫發生了什麼事和 HTTP 狀態碼，不含 Discord 回應的內容。
 */
export async function exchangeCodeForToken(
  code: string,
  credentials: { clientId: string; clientSecret: string },
  fetchImpl: typeof fetch,
  options: { timeoutMs: number },
): Promise<ExchangeResult> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<ExchangeResult>((resolve) => {
    timer = setTimeout(() => {
      controller.abort();
      resolve({ ok: false, reason: `逾時（超過 ${options.timeoutMs / 1000} 秒沒有回應）` });
    }, options.timeoutMs);
  });

  const attempt = async (): Promise<ExchangeResult> => {
    let discordResponse: Response;
    try {
      discordResponse = await fetchImpl(DISCORD_TOKEN_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          client_id: credentials.clientId,
          client_secret: credentials.clientSecret,
          grant_type: 'authorization_code',
          code,
        }).toString(),
        signal: controller.signal,
        // 不跟著轉址走：3xx 也算「非 2xx」回 502，而且不會把 client_secret 和 code 送到別的網址
        redirect: 'manual',
      });
    } catch {
      return { ok: false, reason: '連不上 Discord' };
    }
    if (!discordResponse.ok) {
      // 不讀 Discord 的錯誤內容，直接丟掉
      discordResponse.body?.cancel().catch(() => {});
      return { ok: false, reason: `Discord 回應 HTTP ${discordResponse.status}` };
    }
    let data: unknown;
    try {
      data = await discordResponse.json();
    } catch {
      return { ok: false, reason: `Discord 回應 HTTP ${discordResponse.status}，但內容不是 JSON` };
    }
    const accessToken =
      typeof data === 'object' && data !== null ? (data as Record<string, unknown>).access_token : undefined;
    if (typeof accessToken !== 'string' || accessToken === '') {
      return { ok: false, reason: `Discord 回應 HTTP ${discordResponse.status}，但裡面沒有 access_token` };
    }
    return { ok: true, accessToken };
  };

  try {
    return await Promise.race([attempt(), timeout]);
  } finally {
    clearTimeout(timer);
  }
}

// ───────── 小工具 ─────────

/** 去掉 ? 後面的部分，只留路徑 */
function pathWithoutQuery(url: string | undefined): string {
  const raw = url ?? '/';
  const questionMark = raw.indexOf('?');
  return questionMark === -1 ? raw : raw.slice(0, questionMark);
}

/** 環境變數的值；沒設定或只有空白都當成沒設定 */
function readEnvValue(value: string | undefined): string | undefined {
  const trimmed = value?.trim();
  return trimmed ? trimmed : undefined;
}

/** 回應一律是 JSON，而且不讓瀏覽器或代理快取 */
function sendJson(
  response: ServerResponse,
  status: number,
  body: object,
  extraHeaders: Record<string, string> = {},
): void {
  if (response.headersSent) return;
  const text = JSON.stringify(body);
  response.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'Content-Length': String(Buffer.byteLength(text)),
    ...extraHeaders,
  });
  response.end(text);
}
