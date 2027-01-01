# TODO

## 理清依賴圖（2027-01-01 sol 送分 1101 事件後新增）
- [ ] 畫一頁依賴圖：每個遊戲 (octile/2048/mj5/mine/map/sol) -> api.octile.eu.cc
      -> 線上 worker 是 xsw/workers/octile-worker.js（不是 octile repo 的 octile-proxy）
      -> backend octile_api.py (opc, docker xsw) -> 部署方式（dashboard 手貼）
- [ ] 確認 octile-proxy/index.js 到底綁在哪、還活著嗎，死了就刪，免得改錯支
- [ ] worker 最外層加 try/catch，500 也要帶 CORS header，不然前端只看到 CORS 查不到真因
- [ ] sol: AdMobPlatform.hideBanner 在 web 環境 plugin undefined，要 guard
