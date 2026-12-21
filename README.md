# family-hub

家庭电视（TVBoxOSC）专用云端配置仓库。

## 电视端固定接口地址
- 主地址（GitHub Pages，更新后约 1~2 分钟生效）：
  `https://sable-chen.github.io/family-hub/tv.json`
- 备用加速地址（若家里网络直连 github.io 较慢时使用）：
  `https://cdn.jsdelivr.net/gh/sable-chen/family-hub@main/tv.json`

## 手机端日常维护步骤
1. 打开 GitHub App 或手机浏览器进入本仓库。
2. 直播失效修改 `live.m3u`；电影/短剧接口失效修改 `tv.json`。
3. 点击右上角铅笔图标编辑并提交（Commit changes）。
4. 到顶部 **Actions** 确认最新一次提交为绿色对勾（格式无误）。
5. 等待 1~2 分钟，让家里人重启电视软件即可自动同步。
