// 啟動時讀 repo 根目錄的 .env（docs/activity-v1.md 第 5 節：Discord 活動用的 DISCORD_CLIENT_ID、DISCORD_CLIENT_SECRET）。
//
// 用 Node 內建的 process.loadEnvFile 在程式裡讀，不用 node 的 --env-file-if-exists 參數：
// 那個參數會讓 npm run dev 的監看模式連 .env 所在的整個根目錄一起監看，
// Vite 每次啟動都會在 node_modules 裡寫暫存檔，伺服器就會一直重啟。

import { existsSync } from 'node:fs';

/**
 * 檔案存在就把裡面的變數讀進 process.env；不存在就什麼都不做（伺服器照常啟動）。
 * 已經設定在環境裡的變數不會被 .env 蓋掉。
 * @returns 有沒有讀到檔案
 */
export function loadEnvFileIfExists(path: string): boolean {
  if (!existsSync(path)) return false;
  process.loadEnvFile(path);
  return true;
}
