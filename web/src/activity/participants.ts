// 「誰在這裡」清單用到的純函式（docs/activity-v1.md 第 6 節）：名字、頭像網址、排序。
// 這個檔案不引用 Discord 的套件，測試可以在沒有瀏覽器的環境直接跑。

/** Discord 使用者資料裡，清單會用到的欄位 */
export interface DiscordUserLike {
  id: string;
  username: string;
  global_name?: string | null;
  avatar?: string | null;
}

/** 清單裡的一行 */
export interface ParticipantRow {
  id: string;
  name: string;
  avatarUrl: string;
  /** 圖片載入失敗時顯示的字：名字的第一個字 */
  initial: string;
  /** 是不是自己（要標「你」） */
  isSelf: boolean;
}

/** 名字：有 global_name 用 global_name，沒有用 username（伺服器暱稱這一版不做） */
export function displayName(user: DiscordUserLike): string {
  return user.global_name ? user.global_name : user.username;
}

/**
 * 頭像網址。一律用 /cdn 開頭的相對路徑，經過 Discord 的代理轉到 cdn.discordapp.com
 * （開發者後台要有 /cdn → cdn.discordapp.com 這條 URL Mapping）。
 *   有 avatar：/cdn/avatars/<使用者 ID>/<avatar>.png?size=64
 *   沒有：     Discord 的預設頭像 /cdn/embed/avatars/<編號>.png
 */
export function avatarUrl(user: DiscordUserLike): string {
  if (user.avatar) {
    return `/cdn/avatars/${encodeURIComponent(user.id)}/${encodeURIComponent(user.avatar)}.png?size=64`;
  }
  return `/cdn/embed/avatars/${defaultAvatarIndex(user.id)}.png`;
}

/**
 * 預設頭像的編號：使用者 ID 往右移 22 位元後除以 6 的餘數。
 * ID 超過 JavaScript 數字能精確表示的範圍，所以用 BigInt 計算。
 * ID 不是數字（正常不會發生）時用 0 號。
 */
export function defaultAvatarIndex(userId: string): number {
  if (!/^\d+$/.test(userId)) return 0;
  return Number((BigInt(userId) >> 22n) % 6n);
}

// 用「看起來是一個字」的單位切字：國旗、組合表情符號、帶附加符號的字母都算一個字
const graphemeSegmenter = new Intl.Segmenter('zh-Hant', { granularity: 'grapheme' });

/** 名字的第一個字（圖片載入失敗時顯示） */
export function nameInitial(name: string): string {
  for (const { segment } of graphemeSegmenter.segment(name.trim())) return segment;
  return '?';
}

// 名字排序用繁體中文（zh-Hant）的排序規則：中文排在英文前面，中文之間照筆畫，英文不分大小寫
const nameCollator = new Intl.Collator('zh-Hant');

/** 比較兩個使用者 ID 的數字大小（ID 是一串數字，可能超過 JavaScript 數字的精確範圍，所以先比長度再比字串） */
function compareIds(a: string, b: string): number {
  if (a.length !== b.length) return a.length - b.length;
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * 把在場的人排成清單：自己第一個，其他人照名字排（名字一樣時照 ID 的數字大小，讓順序固定）。
 * 不會改動傳進來的陣列。
 */
export function buildParticipantRows(participants: readonly DiscordUserLike[], selfId: string): ParticipantRow[] {
  const rows = participants.map((user): ParticipantRow => {
    const name = displayName(user);
    return { id: user.id, name, avatarUrl: avatarUrl(user), initial: nameInitial(name), isSelf: user.id === selfId };
  });
  return rows.sort((a, b) => {
    if (a.isSelf !== b.isSelf) return a.isSelf ? -1 : 1;
    const byName = nameCollator.compare(a.name, b.name);
    if (byName !== 0) return byName;
    return compareIds(a.id, b.id);
  });
}
