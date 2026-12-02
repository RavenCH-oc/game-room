// 啟動時讀 .env 的測試（docs/activity-v1.md 第 5 節「環境變數」）。

import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { loadEnvFileIfExists } from '../envFile.ts';

// 測試用的變數名稱，不會跟真的設定撞名
const NAMES = ['GAME_ROOM_TEST_CLIENT_ID', 'GAME_ROOM_TEST_SECRET', 'GAME_ROOM_TEST_ALREADY_SET'];

let dir = '';

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'env-file-test-'));
  for (const name of NAMES) delete process.env[name];
});

afterEach(() => {
  for (const name of NAMES) delete process.env[name];
  rmSync(dir, { recursive: true, force: true });
});

describe('第 5 節 啟動時自動讀 .env', () => {
  it('.env 不存在也能正常啟動：不會出錯，什麼都不讀', () => {
    expect(loadEnvFileIfExists(join(dir, '.env'))).toBe(false);
    expect(process.env.GAME_ROOM_TEST_CLIENT_ID).toBeUndefined();
  });

  it('.env 存在：把裡面的變數讀進環境變數', () => {
    const path = join(dir, '.env');
    writeFileSync(path, '# 說明\nGAME_ROOM_TEST_CLIENT_ID=123456789012345678\nGAME_ROOM_TEST_SECRET=abc\n');
    expect(loadEnvFileIfExists(path)).toBe(true);
    expect(process.env.GAME_ROOM_TEST_CLIENT_ID).toBe('123456789012345678');
    expect(process.env.GAME_ROOM_TEST_SECRET).toBe('abc');
  });

  it('照 .env.example 複製、還沒填值的 .env：變數是空字串（兩個端點會當成沒設定，回 503）', () => {
    const path = join(dir, '.env');
    writeFileSync(path, 'GAME_ROOM_TEST_CLIENT_ID=\n');
    loadEnvFileIfExists(path);
    expect(process.env.GAME_ROOM_TEST_CLIENT_ID).toBe('');
  });

  it('環境裡已經設定的變數，不會被 .env 蓋掉', () => {
    process.env.GAME_ROOM_TEST_ALREADY_SET = 'from-shell';
    const path = join(dir, '.env');
    writeFileSync(path, 'GAME_ROOM_TEST_ALREADY_SET=from-file\n');
    loadEnvFileIfExists(path);
    expect(process.env.GAME_ROOM_TEST_ALREADY_SET).toBe('from-shell');
  });
});
