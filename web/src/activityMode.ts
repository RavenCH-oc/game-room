// 分辨網頁是不是在 Discord 活動裡打開的（docs/activity-v1.md 第 3 節）。
// 純函式：不引用 Discord 的套件，測試可以直接跑。

/**
 * Discord 打開活動時，網址的 query 會帶 frame_id 等參數。
 * 有 frame_id → 活動模式（遊戲室入口）；沒有 → 原本的奪旗大廳。
 * @param search 網址 ? 開始的部分，也就是 location.search
 */
export function isActivityMode(search: string): boolean {
  return new URLSearchParams(search).has('frame_id');
}
