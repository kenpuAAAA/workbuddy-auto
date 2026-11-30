# 中国移动 App 自动签到（全套活动）

基于 `mli84/cmcc-auto-checkin` 适配，代码在本目录。GitHub Actions 每天定时运行，结果通过 Server酱推送微信。上游完整文档见 `README.upstream.md`。

## 覆盖功能

| 脚本 | 功能 | 频率（北京时间） |
|---|---|---|
| `cmcc_sign.py` | 每日签到 + 领累计/连签奖励 + AI豆任务 + 拓展活动 | 每天 08:23 |
| `cmcc_wed.py` | 周三充值日任务 + 拼图 + 集齐领券 | 周三 09:17 |
| `cmcc_rate.py` | 评价有礼，攒币兑话费/流量券 | 周一 09:17 |
| `cmcc_gold.py` | 签到 AI豆兑话费券（顶格兑） | 每天 09:37 |
| `cmcc_seckill.py` | 假期限时秒杀 | 活动日 07:55 |

风控提示：上游作者曾因高频现签触发 `214103` 导致 App 端被封。本配置已内置随机延迟与静默机制，但仍只用于本人号码、不要频繁手动触发。

## 一次性配置：手机抓包拿凭证

本机没有中国移动 App 的登录态，必须手机抓包一次：

1. 手机装抓包工具（iPhone 用 **Stream** / **Proxyman**，安卓用 **Charles** / **HttpCanary**），对“中国移动”App 开启 HTTPS 抓包（需安装并信任 CA 证书）。
2. 打开中国移动 App →「我的」→「签到领流量」，进入签到页。
3. 在抓包记录里找到：
   ```
   POST https://wx.10086.cn/qwhdsso/appTokenLogin
   ```
4. 打开这条请求，**请求体**里找到：
   - `token` 字段完整值 → `CMCC_APP_TOKEN`，形如 `JSESSIONID=xxx; UID=xxx; Comment=SessionServer-unity; Path=/;HTTPOnly; ticketID=xxx`
   - `provinceCode` → `CMCC_PROVINCE_CODE`（如 `731`）
   - `cityCode` → `CMCC_CITY_CODE`（如 `0731`）
5. 会话模板（`CMCC_SESSION_TEMPLATE`，可选但推荐；用于会话过期自动恢复）：本地配好凭证后运行
   ```bash
   python3 cmcc_session.py --print-template
   ```
   把输出整串存为 Secret。

凭证属于账号敏感信息，只通过 GitHub Secrets 注入，不要写进代码或提交。

## 仓库 Secrets

GitHub 仓库 Settings → Secrets and variables → Actions 添加：

| Secret | 值 |
|---|---|
| `CMCC_APP_TOKEN` | 抓包得到的 token 完整值 |
| `CMCC_PHONE` | 手机号（11 位） |
| `CMCC_PROVINCE_CODE` | 省份编码 |
| `CMCC_CITY_CODE` | 城市编码 |
| `CMCC_SESSION_TEMPLATE` | `cmcc_session.py --print-template` 的输出（可选） |
| `CMCC_SERVERCHAN_SENDKEY` | Server酱 SendKey（微信推送） |

## 本地验证

```bash
cd cmcc
pip install -r requirements.txt
python3 cmcc_session.py --self-test    # 离线自检加密与风控冷却
python3 cmcc_sign.py --dry-run         # 配好凭证后只查状态不执行
```

## 结果推送

所有活动脚本共用 `CMCC_SERVERCHAN_SENDKEY`，每步结果自动推送到微信。未配置推送时仍会写入 Actions 日志。
