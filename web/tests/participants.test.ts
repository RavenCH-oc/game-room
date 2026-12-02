// 「誰在這裡」清單的純函式測試（docs/activity-v1.md 第 6、10 節）：名字、頭像網址、排序。

import { describe, expect, it } from 'vitest';
import {
  avatarUrl,
  buildParticipantRows,
  defaultAvatarIndex,
  displayName,
  nameInitial,
  type DiscordUserLike,
} from '../src/activity/participants.ts';

function user(id: string, username: string, extra: Partial<DiscordUserLike> = {}): DiscordUserLike {
  return { id, username, ...extra };
}

describe('第 6 節 名字', () => {
  it('有 global_name 用 global_name', () => {
    expect(displayName(user('1', 'raven_c', { global_name: '烏鴉' }))).toBe('烏鴉');
  });

  it('沒有 global_name 用 username', () => {
    expect(displayName(user('1', 'raven_c'))).toBe('raven_c');
    expect(displayName(user('1', 'raven_c', { global_name: null }))).toBe('raven_c');
  });

  it('global_name 是空字串時也用 username', () => {
    expect(displayName(user('1', 'raven_c', { global_name: '' }))).toBe('raven_c');
  });
});

describe('第 6 節 頭像網址', () => {
  it('有 avatar：/cdn/avatars/<使用者 ID>/<avatar>.png?size=64', () => {
    const someone = user('80351110224678912', 'nelly', { avatar: '8342729096ea3675442027381ff50dfe' });
    expect(avatarUrl(someone)).toBe('/cdn/avatars/80351110224678912/8342729096ea3675442027381ff50dfe.png?size=64');
  });

  it('動態頭像（a_ 開頭）也照同樣的格式', () => {
    const someone = user('80351110224678912', 'nelly', { avatar: 'a_1269e74af4df7417b13759eae50c83dc' });
    expect(avatarUrl(someone)).toBe('/cdn/avatars/80351110224678912/a_1269e74af4df7417b13759eae50c83dc.png?size=64');
  });

  it('網址是 /cdn 開頭的相對路徑，不會直接連 cdn.discordapp.com', () => {
    for (const someone of [user('80351110224678912', 'a', { avatar: 'abc' }), user('80351110224678912', 'b')]) {
      const url = avatarUrl(someone);
      expect(url.startsWith('/cdn/')).toBe(true);
      expect(url).not.toContain('discordapp.com');
      expect(url).not.toContain('://');
    }
  });

  it('沒有 avatar：用預設頭像 /cdn/embed/avatars/<編號>.png', () => {
    expect(avatarUrl(user('80351110224678912', 'nelly'))).toBe('/cdn/embed/avatars/5.png');
    expect(avatarUrl(user('80351110224678912', 'nelly', { avatar: null }))).toBe('/cdn/embed/avatars/5.png');
  });

  it('預設頭像編號 =（使用者 ID 往右移 22 位元）除以 6 的餘數，用 BigInt 算', () => {
    // 這些 ID 都超過 JavaScript 數字能精確表示的範圍
    expect(Number.isSafeInteger(Number('80351110224678912'))).toBe(false);
    expect(defaultAvatarIndex('80351110224678912')).toBe(5);
    expect(defaultAvatarIndex('175928847299117063')).toBe(2);
    expect(defaultAvatarIndex('1234567890123456789')).toBe(1);
  });

  it('預設頭像編號：用一般數字算會算錯的 ID，用 BigInt 算對', () => {
    // 這個 ID 的低 22 位元全是 1，轉成一般數字時會被進位，往右移 22 位元的結果就多了 1
    const id = '80350889121939455';
    expect(Math.floor(Number(id) / 2 ** 22) % 6).toBe(0);
    expect(defaultAvatarIndex(id)).toBe(5);
    expect(avatarUrl(user(id, 'someone'))).toBe('/cdn/embed/avatars/5.png');
  });
});

describe('第 6 節 排序：自己第一個，其他人照名字排', () => {
  const self = user('300000000000000003', 'zz_me', { global_name: '自己' });
  // 顯示的名字順序（amy → Bob → carol）刻意和 username 順序、ID 順序都不一樣，
  // 這樣才測得出「照顯示的名字排」，而不是剛好照 username 或 ID 排
  const amy = user('900000000000000009', 'zz_amy', { global_name: 'amy' });
  const bob = user('100000000000000001', 'yy_bob', { global_name: 'Bob' });
  const carol = user('500000000000000005', 'aa_carol', { global_name: 'carol' });

  it('自己排第一個，就算名字排起來不是最前面', () => {
    const rows = buildParticipantRows([carol, bob, self, amy], self.id);
    expect(rows[0]?.id).toBe(self.id);
    expect(rows[0]?.isSelf).toBe(true);
  });

  it('其他人照名字（顯示出來的那個名字）排', () => {
    const rows = buildParticipantRows([carol, self, bob, amy], self.id);
    expect(rows.map((row) => row.name)).toEqual(['自己', 'amy', 'Bob', 'carol']);
  });

  it('只有自己那一行標「你」', () => {
    const rows = buildParticipantRows([amy, self, bob], self.id);
    expect(rows.filter((row) => row.isSelf).map((row) => row.id)).toEqual([self.id]);
  });

  it('只有自己一個人', () => {
    const rows = buildParticipantRows([self], self.id);
    expect(rows).toHaveLength(1);
    expect(rows[0]?.isSelf).toBe(true);
  });

  it('中文和英文名字混在一起：照繁體中文的排序規則，中文在前（照筆畫），英文在後（不分大小寫）', () => {
    const others = [
      user('110000000000000011', 'zed', { global_name: 'Zed' }),
      user('120000000000000012', 'wang', { global_name: '王小明' }),
      user('130000000000000013', 'adam'),
      user('140000000000000014', 'yi', { global_name: '一二三' }),
    ];
    expect(buildParticipantRows([...others, self], self.id).map((row) => row.name)).toEqual([
      '自己',
      '一二三',
      '王小明',
      'adam',
      'Zed',
    ]);
  });

  it('名字一樣時照 ID 的數字大小排，順序固定', () => {
    // 17 位數的 ID 比 18 位數的小；照字串比會排反
    const shortId = user('99999999999999999', 'twin');
    const longId = user('100000000000000000', 'twin');
    expect(buildParticipantRows([longId, shortId], self.id).map((row) => row.id)).toEqual([shortId.id, longId.id]);
    expect(buildParticipantRows([shortId, longId], self.id).map((row) => row.id)).toEqual([shortId.id, longId.id]);
  });

  it('每一行帶著名字、頭像網址和圖片載入失敗時用的第一個字', () => {
    const rows = buildParticipantRows([bob], self.id);
    expect(rows[0]).toEqual({
      id: bob.id,
      name: 'Bob',
      avatarUrl: avatarUrl(bob),
      initial: 'B',
      isSelf: false,
    });
  });

  it('不會改動傳進來的陣列', () => {
    const input = [carol, bob, self];
    buildParticipantRows(input, self.id);
    expect(input).toEqual([carol, bob, self]);
  });
});

describe('第 6 節 頭像載入失敗時顯示名字的第一個字', () => {
  it('中文、英文、表情符號都取第一個字', () => {
    expect(nameInitial('烏鴉')).toBe('烏');
    expect(nameInitial('raven')).toBe('r');
    expect(nameInitial('😀smile')).toBe('😀');
  });

  it('國旗、組合表情符號、帶附加符號的字母都算一個字，不會被切開', () => {
    expect(nameInitial('🇹🇼台灣')).toBe('🇹🇼');
    expect(nameInitial('👨‍👩‍👧家')).toBe('👨‍👩‍👧');
    expect(nameInitial('émile')).toBe('é');
  });

  it('名字前後的空白不算', () => {
    expect(nameInitial('  小明')).toBe('小');
  });
});
