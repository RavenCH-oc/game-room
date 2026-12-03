// 遊戲室入口畫面（docs/activity-v1.md 第 4、6 節）。
// 只在 Discord 活動模式載入（見 web/src/entry.ts）；不載入奪旗的程式，也不連 /ws。
//
// 流程：連線 → 確認身分 → 開門 → 顯示「誰在這裡」。哪一步失敗就停在那一步，顯示白話訊息和「重新試一次」。
// 網址一律用相對路徑（經過 Discord 的代理），不能寫死 localhost，也不能連外部網址。
// 注意：不能在畫面或主控台印出 code、access_token。
// （SDK 準備好之後，主控台的內容會被轉送到 Discord 用戶端的紀錄裡，更要小心。）

import './activity.css';
import { DiscordSDK, Events } from '@discord/embedded-app-sdk';
import { buildParticipantRows, type DiscordUserLike, type ParticipantRow } from './participants.ts';

type StepId = 'connect' | 'identify' | 'open';

const STEPS: Record<StepId, { name: string; progress: string; failed: string }> = {
  connect: { name: '連線', progress: '連線中…', failed: '連不上遊戲室，請再試一次。' },
  identify: { name: '確認身分', progress: '確認身分…', failed: '確認身分失敗，請再試一次。' },
  open: { name: '開門', progress: '開門…', failed: '拿不到在場的名單，請再試一次。' },
};

const MESSAGES = {
  notConfigured: '遊戲室還沒設定好，請找管理員。',
  needAuthorize: '要授權才能進遊戲室。',
} as const;

/** 某一步失敗。userMessage 顯示在畫面上；detail 只寫進主控台，內容由這裡自己組，不含任何機密 */
class StepError extends Error {
  readonly userMessage: string;
  readonly detail: string;
  constructor(userMessage: string, detail: string) {
    super(detail);
    this.userMessage = userMessage;
    this.detail = detail;
  }
}

void start();

async function start(): Promise<void> {
  document.title = '遊戲室';
  const screen = createScreen();
  let step: StepId = 'connect';

  try {
    // 1. 連線：向伺服器拿應用程式 ID，建立 SDK，等 Discord 回應
    screen.showProgress(step);
    const clientId = await fetchClientId();
    const sdk = createSdk(clientId);
    await sdk.ready();

    // 2. 確認身分：authorize 拿 code → 伺服器換 access_token → authenticate
    step = 'identify';
    screen.showProgress(step);
    const code = await authorize(sdk, clientId);
    const accessToken = await exchangeToken(code);
    const self = await authenticate(sdk, accessToken);

    // 3. 開門：拿在場名單，有人進出時更新
    step = 'open';
    screen.showProgress(step);
    await watchParticipants(sdk, (participants) => {
      screen.renderParticipants(buildParticipantRows(participants, self.id));
    });

    // 4. 顯示入口畫面
    screen.showRoom();
  } catch (error) {
    const failure = error instanceof StepError ? error : new StepError(STEPS[step].failed, '預期外的錯誤');
    console.warn(`[遊戲室] 在「${STEPS[step].name}」這一步失敗：${failure.detail}`);
    screen.showError(step, failure.userMessage);
  }
}

// ───────── 1. 連線 ─────────

async function fetchClientId(): Promise<string> {
  const failed = STEPS.connect.failed;
  let response: Response;
  try {
    response = await fetch('/api/activity/config', { cache: 'no-store' });
  } catch {
    throw new StepError(failed, '連不上 /api/activity/config');
  }
  if (response.status === 503) throw new StepError(MESSAGES.notConfigured, '伺服器回 503（還沒設定）');
  if (!response.ok) throw new StepError(failed, `/api/activity/config 回 HTTP ${response.status}`);

  const data: unknown = await response.json().catch(() => null);
  const clientId = readStringField(data, 'clientId');
  if (!clientId) throw new StepError(failed, '/api/activity/config 的回應裡沒有 clientId');
  return clientId;
}

function createSdk(clientId: string): DiscordSDK {
  try {
    return new DiscordSDK(clientId);
  } catch {
    // 網址少了 Discord 會帶的參數（instance_id、platform 等）時會走到這裡
    throw new StepError(STEPS.connect.failed, '建立 SDK 失敗（網址缺少 Discord 的參數）');
  }
}

// ───────── 2. 確認身分 ─────────

async function authorize(sdk: DiscordSDK, clientId: string): Promise<string> {
  try {
    const { code } = await sdk.commands.authorize({
      client_id: clientId,
      response_type: 'code',
      state: '',
      prompt: 'none',
      scope: ['identify'],
    });
    return code;
  } catch {
    // 使用者在授權視窗按取消，或其他原因：不用分辨，一律當成沒有授權
    throw new StepError(MESSAGES.needAuthorize, 'authorize 沒有成功（沒有授權）');
  }
}

async function exchangeToken(code: string): Promise<string> {
  const failed = STEPS.identify.failed;
  let response: Response;
  try {
    response = await fetch('/api/activity/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
      cache: 'no-store',
    });
  } catch {
    throw new StepError(failed, '連不上 /api/activity/token');
  }
  if (response.status === 503) throw new StepError(MESSAGES.notConfigured, '伺服器回 503（還沒設定）');
  if (!response.ok) throw new StepError(failed, `/api/activity/token 回 HTTP ${response.status}`);

  const data: unknown = await response.json().catch(() => null);
  const accessToken = readStringField(data, 'access_token');
  if (!accessToken) throw new StepError(failed, '/api/activity/token 的回應裡沒有 access_token');
  return accessToken;
}

async function authenticate(sdk: DiscordSDK, accessToken: string): Promise<DiscordUserLike> {
  let auth: Awaited<ReturnType<DiscordSDK['commands']['authenticate']>> | null | undefined;
  try {
    auth = await sdk.commands.authenticate({ access_token: accessToken });
  } catch {
    throw new StepError(STEPS.identify.failed, 'authenticate 沒有成功');
  }
  // 回傳空值視為失敗
  if (!auth) throw new StepError(STEPS.identify.failed, 'authenticate 回傳空值');
  return auth.user;
}

// ───────── 3. 開門 ─────────

/**
 * 拿目前在這個活動裡的人，並訂閱進出事件，每次有變化就呼叫 onChange。
 * 先訂閱再拿名單：訂閱和拿名單之間有人進出也不會漏掉。
 * Discord 的回應照順序送達，所以一律用最後收到的那份名單。
 */
async function watchParticipants(
  sdk: DiscordSDK,
  onChange: (participants: readonly DiscordUserLike[]) => void,
): Promise<void> {
  try {
    await sdk.subscribe(Events.ACTIVITY_INSTANCE_PARTICIPANTS_UPDATE, (event) => onChange(event.participants));
    const { participants } = await sdk.commands.getActivityInstanceConnectedParticipants();
    onChange(participants);
  } catch {
    throw new StepError(STEPS.open.failed, '拿在場名單或訂閱進出事件失敗');
  }
}

// ───────── 畫面 ─────────

interface ActivityScreen {
  showProgress(step: StepId): void;
  showError(step: StepId, message: string): void;
  renderParticipants(rows: readonly ParticipantRow[]): void;
  showRoom(): void;
}

/** 入口畫面的元素由程式自己建立（奪旗的元素在 index.html 裡本來就是隱藏的，維持隱藏） */
function createScreen(): ActivityScreen {
  const root = element('main', 'activity');

  const header = element('header', 'activity-header');
  const title = element('h1', 'activity-title', '遊戲室');
  const progress = element('p', 'activity-progress');
  progress.setAttribute('role', 'status');
  header.append(title, progress);

  const errorBox = element('section', 'activity-error');
  errorBox.setAttribute('role', 'alert');
  errorBox.hidden = true;
  const errorMessage = element('p', 'activity-error-message');
  const retryButton = element('button', 'activity-retry', '重新試一次');
  retryButton.type = 'button';
  retryButton.addEventListener('click', () => location.reload());
  errorBox.append(errorMessage, retryButton);

  const content = element('div', 'activity-content');
  content.hidden = true;

  const people = element('section', 'activity-card activity-people');
  const peopleTitle = element('h2', 'activity-card-title', '誰在這裡');
  const list = element('ul', 'activity-list');
  people.append(peopleTitle, list);

  const games = element('section', 'activity-card activity-games');
  games.append(element('h2', 'activity-card-title', '遊戲'), element('p', 'activity-note', '遊戲準備中，之後會在這裡開放'));

  content.append(people, games);
  root.append(header, errorBox, content);
  document.body.append(root);

  return {
    showProgress(step) {
      progress.hidden = false;
      progress.textContent = STEPS[step].progress;
    },
    showError(step, message) {
      progress.hidden = false;
      progress.textContent = `停在「${STEPS[step].name}」這一步`;
      errorMessage.textContent = message;
      errorBox.hidden = false;
      content.hidden = true;
    },
    renderParticipants(rows) {
      list.replaceChildren(...rows.map(participantRow));
    },
    showRoom() {
      progress.hidden = true;
      errorBox.hidden = true;
      content.hidden = false;
    },
  };
}

function participantRow(row: ParticipantRow): HTMLLIElement {
  const item = element('li', row.isSelf ? 'activity-person is-self' : 'activity-person');

  const avatar = element('span', 'activity-avatar');
  avatar.setAttribute('aria-hidden', 'true');
  const image = element('img', 'activity-avatar-image');
  image.alt = '';
  image.width = 40;
  image.height = 40;
  // 圖片載入失敗時改顯示名字的第一個字
  image.addEventListener(
    'error',
    () => {
      avatar.classList.add('is-fallback');
      avatar.replaceChildren(row.initial);
    },
    { once: true },
  );
  image.src = row.avatarUrl;
  avatar.append(image);

  const name = element('span', 'activity-name', row.name);
  item.append(avatar, name);

  if (row.isSelf) item.append(element('span', 'activity-you', '你'));
  return item;
}

/** 建立元素。文字一律用 textContent 放進去，名字裡有特殊符號也不會被當成網頁標籤 */
function element<K extends keyof HTMLElementTagNameMap>(tag: K, className: string, text?: string): HTMLElementTagNameMap[K] {
  const result = document.createElement(tag);
  result.className = className;
  if (text !== undefined) result.textContent = text;
  return result;
}

/** 從 JSON 物件拿一個非空字串欄位；拿不到回傳 null */
function readStringField(data: unknown, field: string): string | null {
  if (typeof data !== 'object' || data === null) return null;
  const value: unknown = (data as Record<string, unknown>)[field];
  return typeof value === 'string' && value !== '' ? value : null;
}
