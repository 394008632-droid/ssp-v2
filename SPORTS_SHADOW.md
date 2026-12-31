# SSP 瘦身后的模拟与测量（2026-12-31 用户批准）

只读模拟/测量，不下单。跟单规格不变。历史账本保留，不删除。

## 保留

### 足球早期原配置 fresh 模拟（log_only）
- 按用户 2026-12-31 指示恢复 commit `40a699df` 早期信号配置：home+draw
  （draw 需 high confidence）、prefer home/draw、entry 0.35–0.65、
  min_edge 0.02、fee/slippage 0.02/0.01、无 model_shrinkage、15 个
  discovery tags、赛前 6 小时分析、原四 agent/模型。
- 后来加入的真实伤病与 BSD real stats 喂入已关闭；原 injury agent 结构保留，
  prompt 只收到 no-data/model-only 说明。soccer A/B、影子宽带保持停用。
- 足球仍 `log_only`，绝不下单；原实盘/仓位是否恢复待用户确认，当前
  $7 单笔上限、edge>0.15、转换 cap +0.01 等后加实盘护栏未擅自撤除。
- fresh 样本从 2026-12-31 16:07:26 CST 后单独计数，独立账本
  `soccer_home_midband_v2/log.jsonl` 与 `state.json`，flat 5 股。
- 判定：50 笔已结算后同时看 ROI>0、平均 CLV>=0、Brier(model)<Brier(entry)。

### NBA Pinnacle 相对价值模拟
- NBA 模型实盘已暂停，`config/nba.yaml` 为 `log_only`，`ssp-nba` 服务停用。
- 新版不使用 LLM：Pinnacle h2h 去水 fair 为主锚，候选须满足
  Polymarket ask <= sharp_fair - 0.015，每场最多 1 个候选，flat 5 股。
- 独立账本 `nba_relative_value_v2/log.jsonl` 与 `state.json`；记录全部评估、
  候选、T-5 CLV、结算、ROI、Brier(sharp) 与 Brier(entry)。
- The Odds API 批量使用：每个 NBA slate 日期最多一次请求并缓存，覆盖同批
  全部比赛，不按信号请求。起始约 15 credits；若额度在 50 个已结算候选前
  耗尽，暂停取样并报告，不用旧价或无锚样本凑数。
- 判定：50 笔已结算候选后同时看 ROI>0、平均 CLV>=0、
  Brier(sharp)<Brier(entry)，三项共同决定，不自动上实盘。

### H1 Under 与 CLV/sharp 测量
- H1 继续记录赛前 35–25 分钟主总分 Under 与 T-5 CLV；合格组 ask<=0.55。
- 2026-12-31 修复结算：Gamma `/markets` 查询必须带 `closed=true`，否则
  已结算市场返回空列表；代理改用 `socks5h://127.0.0.1:1080` 做远端 DNS。
- CLV 只为保留线新增记录；已停反向客队/旧 NBA 模型不再新增注册，
  既有在途快照可自然收尾。sharp 状态与额度随 NBA 相对价值批量请求更新。

## 已停（未经用户重提不恢复）
- BTC v6 信号模拟（`ssp-btc-shadow`）
- 足球影子宽带（`ssp-shadow`）
- 当前有缺陷的 soccer A/B 计数（历史 `soccer_ab/` 保留）
- 电竞模拟、NBA 让分模拟、NBA 反向客队当前模拟（对应 cron 停用）
- NBA 旧模型 loop/实盘（`ssp-nba`，配置同时硬停为 `log_only`）
- 原有彩票、ws-monitor、wallet-watch、shadow-sim 继续停机

## 运行线
`ssp-tunnel`、`ssp-soccer`、`ssp-wallet-track`、`ssp-copytrade`、
`ssp-sports-shadow`、`ssp-wechat-notify`、`openclaw-gateway`。
`deploy/install_services.sh` 与此清单一致，虚拟机替换后不得复活已停线。
