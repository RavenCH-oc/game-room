// Discord 活動入口兩個端點的測試（docs/activity-v1.md 第 5、10 節）。
// 真的開一個本機伺服器來送請求，但向 Discord 換 token 的 fetch 一律是假的，不會真的連 Discord。

import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, request as httpRequest, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Readable } from 'node:stream';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DISCORD_ACTIVITY_CONFIG } from '../config.ts';
import {
  exchangeCodeForToken,
  missingActivityEnv,
  readBodyWithLimit,
  withActivityApi,
  type ActivityEnv,
} from '../discordActivity.ts';
import { serveStaticFile } from '../staticFiles.ts';

// 每個值都做得很好認，方便檢查有沒有出現在回應或紀錄裡
const CLIENT_ID = '111122223333444455';
const CLIENT_SECRET = 'SECRET-must-never-leak-9f8e7d';
const CODE = 'CODE-one-time-abc123';
const ACCESS_TOKEN = 'ACCESS-token-xyz789';
const REFRESH_TOKEN = 'REFRESH-token-must-not-pass';
const DISCORD_RAW_MARKER = 'DISCORD-RAW-RESPONSE-MARKER';

const FULL_ENV: ActivityEnv = { DISCORD_CLIENT_ID: CLIENT_ID, DISCORD_CLIENT_SECRET: CLIENT_SECRET };
const LOBBY_HTML = '<!doctype html><title>方塊格奪旗</title><p>奪旗大廳</p>';

type FetchMock = ReturnType<typeof vi.fn<typeof fetch>>;

interface TestServer {
  baseUrl: string;
  fetchMock: FetchMock;
  logs: string[];
  fallbackUrls: string[];
}

/** Discord 換 token 成功時的回應（多放一些 Discord 真的會回的欄位） */
function discordSuccess(): Response {
  return Response.json({
    access_token: ACCESS_TOKEN,
    token_type: 'Bearer',
    expires_in: 604800,
    refresh_token: REFRESH_TOKEN,
    scope: 'identify',
  });
}

/** Discord 回錯誤，而且內容裡夾帶了機密和原始訊息（測試這些不會被轉給網頁） */
function discordError(status: number): Response {
  return Response.json(
    { error: 'invalid_grant', error_description: `${DISCORD_RAW_MARKER} ${CODE} ${CLIENT_SECRET}` },
    { status },
  );
}

let servers: Server[] = [];
let staticDir = '';

beforeEach(() => {
  staticDir = mkdtempSync(join(tmpdir(), 'activity-test-'));
  writeFileSync(join(staticDir, 'index.html'), LOBBY_HTML);
});

afterEach(async () => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  for (const server of servers) {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
  servers = [];
  rmSync(staticDir, { recursive: true, force: true });
});

/** 開一個本機伺服器：活動端點在前，其他路徑交給「原本的方式」（這裡用正式模式的送網頁檔案） */
async function startServer(
  options: { env?: ActivityEnv; fetch?: typeof fetch; tokenExchangeTimeoutMs?: number } = {},
): Promise<TestServer> {
  const fetchMock: FetchMock = vi.fn<typeof fetch>(options.fetch ?? (async () => discordSuccess()));
  const logs: string[] = [];
  const fallbackUrls: string[] = [];
  const fallback = (request: IncomingMessage, response: ServerResponse) => {
    fallbackUrls.push(request.url ?? '');
    serveStaticFile(staticDir, request, response);
  };
  const handler = withActivityApi(
    {
      env: options.env ?? FULL_ENV,
      fetch: fetchMock,
      log: (message) => logs.push(message),
      ...(options.tokenExchangeTimeoutMs === undefined ? {} : { tokenExchangeTimeoutMs: options.tokenExchangeTimeoutMs }),
    },
    fallback,
  );
  const server = createServer(handler);
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  return { baseUrl: `http://127.0.0.1:${port}`, fetchMock, logs, fallbackUrls };
}

function postToken(baseUrl: string, body: string): Promise<Response> {
  return fetch(`${baseUrl}/api/activity/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body,
  });
}

/** 用 node:http 送請求（可以分段送、不寫內容長度） */
function rawRequest(
  url: string,
  options: { method: string; headers?: Record<string, string>; chunks: string[] },
): Promise<{ status: number; headers: IncomingMessage['headers']; body: string }> {
  return new Promise((resolve, reject) => {
    const outgoing = httpRequest(url, { method: options.method, headers: options.headers }, (response) => {
      const parts: Buffer[] = [];
      response.on('data', (part: Buffer) => parts.push(part));
      response.on('end', () =>
        resolve({ status: response.statusCode ?? 0, headers: response.headers, body: Buffer.concat(parts).toString('utf8') }),
      );
    });
    outgoing.on('error', reject);
    for (const chunk of options.chunks) outgoing.write(chunk);
    outgoing.end();
  });
}

/** 檢查回應是 JSON 錯誤格式 { error: 白話訊息 }，而且不快取 */
async function expectJsonError(response: Response, status: number): Promise<string> {
  expect(response.status).toBe(status);
  expect(response.headers.get('cache-control')).toBe('no-store');
  expect(response.headers.get('content-type')).toContain('application/json');
  const text = await response.text();
  const body = JSON.parse(text) as Record<string, unknown>;
  expect(Object.keys(body)).toEqual(['error']);
  expect(typeof body.error).toBe('string');
  expect((body.error as string).length).toBeGreaterThan(0);
  return text;
}

/** 剛好 n 個位元組、而且 code 正確的 JSON */
function jsonOfExactBytes(bytes: number): string {
  const base = JSON.stringify({ code: CODE, pad: '' });
  const result = JSON.stringify({ code: CODE, pad: 'x'.repeat(bytes - Buffer.byteLength(base)) });
  expect(Buffer.byteLength(result)).toBe(bytes);
  return result;
}

// ───────── GET /api/activity/config ─────────

describe('第 5 節 GET /api/activity/config', () => {
  it('有設定 DISCORD_CLIENT_ID 時回傳 { clientId }', async () => {
    const { baseUrl } = await startServer();
    const response = await fetch(`${baseUrl}/api/activity/config`);
    expect(response.status).toBe(200);
    expect(response.headers.get('content-type')).toContain('application/json');
    expect(await response.json()).toEqual({ clientId: CLIENT_ID });
  });

  it('只需要 DISCORD_CLIENT_ID：沒設定 Client Secret 也能回傳 clientId', async () => {
    const { baseUrl } = await startServer({ env: { DISCORD_CLIENT_ID: CLIENT_ID } });
    const response = await fetch(`${baseUrl}/api/activity/config`);
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ clientId: CLIENT_ID });
  });

  it('沒設定 DISCORD_CLIENT_ID 時回 503 和白話訊息', async () => {
    const { baseUrl } = await startServer({ env: {} });
    await expectJsonError(await fetch(`${baseUrl}/api/activity/config`), 503);
  });

  it('DISCORD_CLIENT_ID 是空的（例如 .env 寫了等號但沒填值）也當成沒設定：503', async () => {
    const { baseUrl } = await startServer({ env: { DISCORD_CLIENT_ID: '  ', DISCORD_CLIENT_SECRET: CLIENT_SECRET } });
    await expectJsonError(await fetch(`${baseUrl}/api/activity/config`), 503);
  });

  it.each(['POST', 'PUT', 'DELETE', 'PATCH'])('方法是 %s（不是 GET）時回 405', async (method) => {
    const { baseUrl } = await startServer();
    const response = await fetch(`${baseUrl}/api/activity/config`, { method });
    await expectJsonError(response, 405);
    expect(response.headers.get('allow')).toBe('GET');
  });

  it('HEAD 也不是 GET：回 405', async () => {
    const { baseUrl } = await startServer();
    const response = await fetch(`${baseUrl}/api/activity/config`, { method: 'HEAD' });
    expect(response.status).toBe(405);
    expect(response.headers.get('cache-control')).toBe('no-store');
  });

  it('比對路徑時忽略 ? 後面的部分：/api/activity/config?x=1 也算設定端點', async () => {
    const { baseUrl, fallbackUrls } = await startServer();
    const response = await fetch(`${baseUrl}/api/activity/config?x=1&frame_id=abc`);
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ clientId: CLIENT_ID });
    expect(fallbackUrls).toEqual([]);
  });
});

// ───────── 兩個端點共通 ─────────

describe('第 5 節 兩個端點共通：所有回應都加 Cache-Control: no-store', () => {
  it('設定端點：成功、503、405 都有 no-store', async () => {
    const configured = await startServer();
    const notConfigured = await startServer({ env: {} });
    const responses = [
      await fetch(`${configured.baseUrl}/api/activity/config`),
      await fetch(`${configured.baseUrl}/api/activity/config`, { method: 'POST' }),
      await fetch(`${notConfigured.baseUrl}/api/activity/config`),
    ];
    expect(responses.map((response) => response.status)).toEqual([200, 405, 503]);
    for (const response of responses) expect(response.headers.get('cache-control')).toBe('no-store');
  });

  it('換 token 端點：200、400、405、413、502、503 都有 no-store', async () => {
    const ok = await startServer();
    const failing = await startServer({ fetch: async () => discordError(401) });
    const notConfigured = await startServer({ env: {} });
    const responses = [
      await postToken(ok.baseUrl, JSON.stringify({ code: CODE })),
      await postToken(ok.baseUrl, 'not json'),
      await fetch(`${ok.baseUrl}/api/activity/token`),
      await postToken(ok.baseUrl, 'x'.repeat(DISCORD_ACTIVITY_CONFIG.tokenRequestMaxBytes + 1)),
      await postToken(failing.baseUrl, JSON.stringify({ code: CODE })),
      await postToken(notConfigured.baseUrl, JSON.stringify({ code: CODE })),
    ];
    expect(responses.map((response) => response.status)).toEqual([200, 400, 405, 413, 502, 503]);
    for (const response of responses) expect(response.headers.get('cache-control')).toBe('no-store');
  });

  it('換 token 端點也忽略 ? 後面的部分', async () => {
    const { baseUrl, fetchMock } = await startServer();
    const response = await fetch(`${baseUrl}/api/activity/token?x=1`, {
      method: 'POST',
      body: JSON.stringify({ code: CODE }),
    });
    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

// ───────── POST /api/activity/token ─────────

describe('第 5 節 POST /api/activity/token：環境變數和方法', () => {
  it.each([
    ['兩個都沒設定', {}],
    ['只設定了 DISCORD_CLIENT_ID', { DISCORD_CLIENT_ID: CLIENT_ID }],
    ['只設定了 DISCORD_CLIENT_SECRET', { DISCORD_CLIENT_SECRET: CLIENT_SECRET }],
    ['DISCORD_CLIENT_SECRET 是空的', { DISCORD_CLIENT_ID: CLIENT_ID, DISCORD_CLIENT_SECRET: '' }],
  ] as const)('%s：回 503，而且不會呼叫 fetch', async (_label, env) => {
    const { baseUrl, fetchMock } = await startServer({ env });
    await expectJsonError(await postToken(baseUrl, JSON.stringify({ code: CODE })), 503);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each(['GET', 'PUT', 'DELETE'])('方法是 %s（不是 POST）：回 405，而且不會呼叫 fetch', async (method) => {
    const { baseUrl, fetchMock } = await startServer();
    const response = await fetch(`${baseUrl}/api/activity/token`, { method });
    await expectJsonError(response, 405);
    expect(response.headers.get('allow')).toBe('POST');
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('第 5 節 POST /api/activity/token：內容大小上限 4 KB', () => {
  it('內容超過 4 KB（有寫內容長度）：回 413，而且不會呼叫 fetch', async () => {
    const { baseUrl, fetchMock } = await startServer();
    const body = jsonOfExactBytes(DISCORD_ACTIVITY_CONFIG.tokenRequestMaxBytes + 1);
    await expectJsonError(await postToken(baseUrl, body), 413);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('內容剛好 4 KB 不算超過：照常換 token', async () => {
    const { baseUrl, fetchMock } = await startServer();
    const response = await postToken(baseUrl, jsonOfExactBytes(DISCORD_ACTIVITY_CONFIG.tokenRequestMaxBytes));
    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('內容超過 4 KB（沒寫內容長度、分段送）：邊讀邊算，回 413', async () => {
    const { baseUrl, fetchMock } = await startServer();
    const response = await rawRequest(`${baseUrl}/api/activity/token`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Transfer-Encoding': 'chunked' },
      chunks: ['{"code":"', 'x'.repeat(3000), 'x'.repeat(3000), '"}'],
    });
    expect(response.status).toBe(413);
    expect(response.headers['cache-control']).toBe('no-store');
    expect(Object.keys(JSON.parse(response.body) as object)).toEqual(['error']);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('超過上限就停止讀取，不會把內容整個讀完再判斷', async () => {
    // 一個讀不完的資料流：每次被讀就再產生 1 KB
    let producedChunks = 0;
    const endless = new Readable({
      // 固定緩衝區大小：預設值 Windows 是 16 KB、Linux 是 64 KB，不固定的話產生的量會因平台而不同
      highWaterMark: 1024,
      read() {
        producedChunks += 1;
        this.push(Buffer.alloc(1024, 'x'));
      },
    });
    const result = await readBodyWithLimit(endless, DISCORD_ACTIVITY_CONFIG.tokenRequestMaxBytes);
    expect(result).toEqual({ kind: 'tooLarge' });
    // 給資料流一點時間：已經停了的話，產生的量不會一直增加
    await new Promise((resolve) => setTimeout(resolve, 50));
    const afterWait = producedChunks;
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(producedChunks).toBe(afterWait);
    // 上限 4 KB：讀到第 5 個 1 KB 就停，加上暫停時緩衝區最多再預先產生的少量資料
    expect(producedChunks).toBeLessThanOrEqual(8);
    expect(endless.isPaused()).toBe(true);
    endless.destroy();
  });

  it('沒超過上限時讀完整個內容', async () => {
    const result = await readBodyWithLimit(Readable.from([Buffer.from('{"code":'), Buffer.from('"abc"}')]), 4096);
    expect(result).toEqual({ kind: 'ok', text: '{"code":"abc"}' });
  });
});

describe('第 5 節 POST /api/activity/token：內容格式不對回 400，而且不會呼叫 fetch', () => {
  it.each([
    ['不是 JSON', 'code=abc'],
    ['空的內容', ''],
    ['JSON 但不是物件（陣列）', JSON.stringify([CODE])],
    ['JSON 但不是物件（null）', 'null'],
    ['JSON 但不是物件（字串）', JSON.stringify(CODE)],
    ['沒有 code', JSON.stringify({ token: CODE })],
    ['code 不是字串（數字）', JSON.stringify({ code: 123 })],
    ['code 不是字串（null）', JSON.stringify({ code: null })],
    ['code 不是字串（物件）', JSON.stringify({ code: { value: CODE } })],
    ['code 是空字串', JSON.stringify({ code: '' })],
    ['code 超過 512 字', JSON.stringify({ code: 'a'.repeat(DISCORD_ACTIVITY_CONFIG.codeMaxLength + 1) })],
  ])('%s：回 400', async (_label, body) => {
    const { baseUrl, fetchMock } = await startServer();
    await expectJsonError(await postToken(baseUrl, body), 400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('code 剛好 512 字可以', async () => {
    const { baseUrl, fetchMock } = await startServer();
    const response = await postToken(baseUrl, JSON.stringify({ code: 'a'.repeat(DISCORD_ACTIVITY_CONFIG.codeMaxLength) }));
    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('第 5 節 POST /api/activity/token：向 Discord 換 token', () => {
  it('送給 Discord 的請求：網址、Content-Type、四個欄位都正確', async () => {
    const { baseUrl, fetchMock } = await startServer();
    await postToken(baseUrl, JSON.stringify({ code: CODE }));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(String(url)).toBe('https://discord.com/api/oauth2/token');
    expect(init?.method).toBe('POST');
    // 不跟著轉址走（3xx 也要回 502，也不能把 client_secret 送到別的網址）
    expect(init?.redirect).toBe('manual');
    expect(new Headers(init?.headers).get('content-type')).toBe('application/x-www-form-urlencoded');
    const form = new URLSearchParams(String(init?.body));
    expect(Object.fromEntries(form)).toEqual({
      client_id: CLIENT_ID,
      client_secret: CLIENT_SECRET,
      grant_type: 'authorization_code',
      code: CODE,
    });
    expect([...form.keys()]).toHaveLength(4);
  });

  it('Discord 回成功：回應只有 access_token，refresh_token 等其他欄位不會出現', async () => {
    const { baseUrl } = await startServer();
    const response = await postToken(baseUrl, JSON.stringify({ code: CODE }));
    expect(response.status).toBe(200);
    expect(response.headers.get('content-type')).toContain('application/json');
    const text = await response.text();
    expect(JSON.parse(text)).toEqual({ access_token: ACCESS_TOKEN });
    expect(text).not.toContain(REFRESH_TOKEN);
    expect(text).not.toContain('expires_in');
  });

  const badDiscordCases: Array<[string, typeof fetch]> = [
    ['Discord 回 401', async () => discordError(401)],
    ['Discord 回 400', async () => discordError(400)],
    ['Discord 回 500', async () => discordError(500)],
    ['Discord 回 302（不是 2xx）', async () => new Response(DISCORD_RAW_MARKER, { status: 302 })],
    [
      'fetch 丟例外（連不上）',
      async () => {
        throw new TypeError(`fetch failed ${DISCORD_RAW_MARKER} ${CLIENT_SECRET}`);
      },
    ],
    ['Discord 回 200 但沒有 access_token', async () => Response.json({ token_type: 'Bearer', note: DISCORD_RAW_MARKER })],
    ['Discord 回 200 但 access_token 是空字串', async () => Response.json({ access_token: '', note: DISCORD_RAW_MARKER })],
    ['Discord 回 200 但內容不是 JSON', async () => new Response(`<html>${DISCORD_RAW_MARKER}</html>`, { status: 200 })],
  ];

  it.each(badDiscordCases)('%s：回 502，回應不含 Discord 的原始內容', async (_label, fakeFetch) => {
    const { baseUrl, fetchMock } = await startServer({ fetch: fakeFetch });
    const text = await expectJsonError(await postToken(baseUrl, JSON.stringify({ code: CODE })), 502);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(text).not.toContain(DISCORD_RAW_MARKER);
    expect(text).not.toContain('invalid_grant');
    expect(text).not.toContain(CLIENT_SECRET);
    expect(text).not.toContain(CODE);
  });

  it('逾時（Discord 一直不回應）：回 502', async () => {
    const neverAnswers: typeof fetch = () => new Promise(() => {});
    const { baseUrl } = await startServer({ fetch: neverAnswers, tokenExchangeTimeoutMs: 30 });
    await expectJsonError(await postToken(baseUrl, JSON.stringify({ code: CODE })), 502);
  });

  it('逾時是 10 秒：9.999 秒時還在等，滿 10 秒就算失敗，並通知 fetch 中止', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    let signal: AbortSignal | undefined;
    const neverAnswers: typeof fetch = (_url, init) => {
      signal = init?.signal ?? undefined;
      return new Promise(() => {});
    };
    let settled = false;
    const result = exchangeCodeForToken(CODE, { clientId: CLIENT_ID, clientSecret: CLIENT_SECRET }, neverAnswers, {
      timeoutMs: DISCORD_ACTIVITY_CONFIG.tokenExchangeTimeoutMs,
    }).then((value) => {
      settled = true;
      return value;
    });

    expect(DISCORD_ACTIVITY_CONFIG.tokenExchangeTimeoutMs).toBe(10_000);
    await vi.advanceTimersByTimeAsync(9_999);
    expect(settled).toBe(false);
    expect(signal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(settled).toBe(true);
    expect((await result).ok).toBe(false);
    expect(signal?.aborted).toBe(true);
  });

  it('Discord 回了標頭但內容一直沒送完，也算逾時：回 502', async () => {
    const stalledBody: typeof fetch = async () =>
      new Response(new ReadableStream({ start() {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    const { baseUrl } = await startServer({ fetch: stalledBody, tokenExchangeTimeoutMs: 30 });
    await expectJsonError(await postToken(baseUrl, JSON.stringify({ code: CODE })), 502);
  });
});

describe('第 5 節 機密不外流：回應和終端機紀錄', () => {
  /** 把各種情況都跑一遍，收集所有回應內容和紀錄 */
  async function runEveryScenario(): Promise<{ bodies: string[]; logs: string[] }> {
    const bodies: string[] = [];
    const logs: string[] = [];
    const scenarios: Array<{ env?: ActivityEnv; fetch?: typeof fetch; tokenExchangeTimeoutMs?: number }> = [
      { fetch: async () => discordSuccess() },
      { fetch: async () => discordError(401) },
      { fetch: async () => discordError(500) },
      {
        fetch: async () => {
          throw new Error(`${CLIENT_SECRET} ${CODE}`);
        },
      },
      { fetch: async () => Response.json({ refresh_token: REFRESH_TOKEN }) },
      // 逾時
      { fetch: () => new Promise(() => {}), tokenExchangeTimeoutMs: 20 },
      { env: { DISCORD_CLIENT_ID: CLIENT_ID } },
    ];
    for (const scenario of scenarios) {
      const server = await startServer({
        ...(scenario.env ? { env: scenario.env } : {}),
        ...(scenario.fetch ? { fetch: scenario.fetch } : {}),
        ...(scenario.tokenExchangeTimeoutMs ? { tokenExchangeTimeoutMs: scenario.tokenExchangeTimeoutMs } : {}),
      });
      const requests = [
        () => postToken(server.baseUrl, JSON.stringify({ code: CODE })),
        () => postToken(server.baseUrl, JSON.stringify({ code: CODE, extra: CLIENT_SECRET })),
        () => postToken(server.baseUrl, `${CODE} is not json`),
        () => postToken(server.baseUrl, JSON.stringify({ code: CODE.repeat(100) })),
        // 超過 4 KB（413）
        () => postToken(server.baseUrl, JSON.stringify({ code: CODE, pad: 'x'.repeat(5000) })),
        () => fetch(`${server.baseUrl}/api/activity/token?code=${CODE}`),
        () => fetch(`${server.baseUrl}/api/activity/config`),
      ];
      for (const send of requests) bodies.push(await (await send()).text());
      logs.push(...server.logs);
    }
    return { bodies, logs };
  }

  it('任何回應內容都不含 client_secret 的值', async () => {
    const { bodies } = await runEveryScenario();
    expect(bodies.length).toBeGreaterThan(0);
    for (const body of bodies) expect(body).not.toContain(CLIENT_SECRET);
  });

  it('終端機紀錄不含 code、access_token、client_secret 的值', async () => {
    const consoleSpies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((level) =>
      vi.spyOn(console, level).mockImplementation(() => {}),
    );
    const { logs } = await runEveryScenario();
    expect(logs.length).toBeGreaterThan(0);
    const printedToConsole = consoleSpies.flatMap((spy) => spy.mock.calls.map((call) => call.map(String).join(' ')));
    for (const line of [...logs, ...printedToConsole]) {
      expect(line).not.toContain(CODE);
      expect(line).not.toContain(ACCESS_TOKEN);
      expect(line).not.toContain(CLIENT_SECRET);
      expect(line).not.toContain(REFRESH_TOKEN);
    }
  });

  it('紀錄會寫發生了什麼事和 HTTP 狀態碼', async () => {
    const { baseUrl, logs } = await startServer({ fetch: async () => discordError(401) });
    await postToken(baseUrl, JSON.stringify({ code: CODE }));
    expect(logs.join('\n')).toContain('401');
    expect(logs.join('\n')).toContain('502');
  });
});

describe('第 5 節 不是這兩個路徑的請求，照原本的方式處理', () => {
  it('/ 還是送網頁（奪旗大廳）', async () => {
    const { baseUrl, fallbackUrls } = await startServer();
    const response = await fetch(`${baseUrl}/`);
    expect(response.status).toBe(200);
    expect(await response.text()).toBe(LOBBY_HTML);
    expect(fallbackUrls).toEqual(['/']);
  });

  it('帶 frame_id 的網址也還是送網頁（由網頁自己分辨模式）', async () => {
    const { baseUrl } = await startServer();
    const response = await fetch(`${baseUrl}/?frame_id=abc&instance_id=def&platform=desktop`);
    expect(await response.text()).toBe(LOBBY_HTML);
  });

  it.each(['/api/activity', '/api/activity/', '/api/activity/configx', '/api/activity/config/', '/api/activity/other', '/api/activity/token/'])(
    '%s 不是這兩個端點：交給原本的處理方式',
    async (path) => {
      const { baseUrl, fallbackUrls, fetchMock } = await startServer();
      const response = await fetch(`${baseUrl}${path}`, { method: 'POST', body: JSON.stringify({ code: CODE }) });
      expect(response.status).toBe(200);
      expect(await response.text()).toBe(LOBBY_HTML);
      expect(fallbackUrls).toEqual([path]);
      expect(fetchMock).not.toHaveBeenCalled();
    },
  );

  it('兩個活動端點不會交給原本的處理方式', async () => {
    const { baseUrl, fallbackUrls } = await startServer();
    await fetch(`${baseUrl}/api/activity/config`);
    await postToken(baseUrl, JSON.stringify({ code: CODE }));
    expect(fallbackUrls).toEqual([]);
  });
});

describe('第 5 節 啟動時的「Discord 活動未設定」提示', () => {
  it('列出沒設定（或是空白）的環境變數名稱', () => {
    expect(missingActivityEnv({})).toEqual(['DISCORD_CLIENT_ID', 'DISCORD_CLIENT_SECRET']);
    expect(missingActivityEnv({ DISCORD_CLIENT_ID: CLIENT_ID })).toEqual(['DISCORD_CLIENT_SECRET']);
    expect(missingActivityEnv({ DISCORD_CLIENT_ID: ' ', DISCORD_CLIENT_SECRET: CLIENT_SECRET })).toEqual([
      'DISCORD_CLIENT_ID',
    ]);
    expect(missingActivityEnv(FULL_ENV)).toEqual([]);
  });
});
