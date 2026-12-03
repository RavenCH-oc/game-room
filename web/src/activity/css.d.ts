// 讓型別檢查認得「import './activity.css'」這種只為了載入樣式的引用。
// 實際載入 CSS 的是 Vite（打包時會把它拆成獨立的樣式檔，跟著入口畫面的程式一起載入）。
declare module '*.css';
