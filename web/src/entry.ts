// 網頁入口：只負責分流（docs/activity-v1.md 第 3 節）。
//   在 Discord 活動裡打開 → 只載入遊戲室入口畫面（web/src/activity/），不載入奪旗、不連 /ws
//   其他情況           → 載入原本的奪旗程式 main.ts，行為完全不變
// 用動態 import() 分開載入，兩邊的程式會被打包成不同的檔案，互不影響。

import { isActivityMode } from './activityMode.ts';

if (isActivityMode(location.search)) {
  void import('./activity/app.ts');
} else {
  void import('./main.ts');
}
