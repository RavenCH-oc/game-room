// 分辨「在 Discord 裡」的測試（docs/activity-v1.md 第 3、10 節）。

import { describe, expect, it } from 'vitest';
import { isActivityMode } from '../src/activityMode.ts';

describe('第 3 節 網址的 query 有 frame_id 才是活動模式', () => {
  it('Discord 打開活動時的網址（有 frame_id）：活動模式', () => {
    expect(isActivityMode('?instance_id=i-1234&location_id=gc-1-2&launch_id=5&frame_id=abc123&platform=desktop')).toBe(true);
  });

  it('只有 frame_id 也算活動模式', () => {
    expect(isActivityMode('?frame_id=abc123')).toBe(true);
  });

  it('沒有 query（瀏覽器直接開 http://localhost:3000）：不是活動模式', () => {
    expect(isActivityMode('')).toBe(false);
  });

  it('有其他參數但沒有 frame_id：不是活動模式', () => {
    expect(isActivityMode('?instance_id=i-1234&platform=desktop')).toBe(false);
    expect(isActivityMode('?xframe_id=abc')).toBe(false);
    expect(isActivityMode('?room=ABCD')).toBe(false);
  });
});
