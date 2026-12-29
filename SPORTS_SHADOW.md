# 体育影子测量（2026-12-29 用户拍板，审计顺序执行；H1 同日 21:15 批准）

只读、不下单、不改实盘逻辑/仓位/价带/护栏。足球实盘继续 log_only；
NBA 主线/反向试错/跟单规格原样；停机线不拉起。

## 运行
- 服务：`ssp-sports-shadow`（systemd，Restart=always，已加入
  `deploy/install_services.sh` 运行线，VM 替换后随重装恢复）
- 代码：`sports_shadow.py`（45 秒一周期）；测试：`tests/test_sports_shadow.py`

## 1. CLV 记录
- 文件：`clv/clv_log.jsonl`（append-only 事件）、`clv/state.json`（注册表/覆盖率/CLV 汇总）
- 覆盖：足球 `signals/`、NBA `signals_nba/`、反向客队 `signals_nba_away_shadow/`
- 四时点 bid/ask/mid：`t_signal`（账本 entry+market_prob）、`t_30`
  （开赛前 35–25 分钟）、`t_5`（7–3 分钟，主 CLV 口径）、`t_0`（开赛前 2 分钟至开赛后 2 分钟）
- 成交状态：filled / unfilled / blocked / converted / convert_blocked(+reason) /
  pending / sim_only，含硬帽拦截；结算 outcome/won 同步记录
- 派生：`clv_signal = mid(t_5) − signal_ask`，`clv_fill = mid(t_5) − fill_price`，
  按线与成交状态分组汇总在 state.json `coverage`
- 抓不到记 missing+reason，绝不用赛后价补；覆盖率 <90% 不下结论

## 2. 足球 A/B 并行计数
- 文件：`soccer_ab/ab_log.jsonl`、`soccer_ab/state.json`（计数器+判定线）
- 同窗口（部署时点起）、主队、ask 0.35–0.65、flat10 记账、只记录不下单
- A：原始 edge（k=0.25 收缩的数学逆运算重构 raw 概率）
- B：现行规格（收缩 k=0.25 + BSD）
- **口径 caveat**：A 的 BSD 输入无法从 B 的记录中剥离，标记为
  `raw_edge_reconstruction_bsd_input_not_removed`；纯无 BSD 的 A 臂需第二条
  LLM loop（额外模型花费），未启动，需另行拍板
- 判定线：每组 50 已结算初判 / 100 正式判；恢复实盘门槛与停损线写在
  state.json `judgement_lines`

## 3. NBA sharp 锚免费影子
- 文件：`sharp/sharp_log.jsonl`、`sharp/state.json`
- 状态：`blocked_no_key` —— The Odds API 免费档需注册 key，按边界未替用户注册
- 用户一步：the-odds-api.com 免费注册后把 `ODDS_API_KEY=...` 放进
  `~/workspace/ssp/.env`，记录器自动接通，无需改代码
- 接通后记录：Pinnacle h2h 去水 `sharp_fair`、匹配率、抓取延迟、
  `ask_minus_sharp_fair`，并可与 CLV 汇总 join 看预测力；只对照不改下单
- 匹配/去水骨架已用 fixture 测试覆盖（`match_sharp_event`/`devig_two_way`）

## 4. H1 NBA 总分 Under 无条件影子（2026-12-29 21:15 CST 用户批准）
- 背景：Ronaldinfung 逆向（`Ronaldinfung信号逆向-20261229.md`）——几乎只买
  NBA 总分 Under、赛前约 20 分钟、价 0.45–0.571、CLV≈0；假设 Polymarket
  NBA 总分 Under 系统性低估。H1 验证无条件 Under 本身是否有正期望，
  同时给跟单做对照组。只读记录，绝不下单。
- 文件：`under_h1/under_h1_log.jsonl`、`under_h1/state.json`
- 发现：每 10 分钟扫 Gamma `nba` tag，登记未来 48 小时内每场
  `nba-xxx-yyy-YYYY-MM-DD`（endDate=开赛时间）
- 主线：全场 `sportsMarketType=totals` 中 Under 价最接近 0.50 的一条
  （并列取成交量大者），与 alternate lines 区分
- 记录：赛前 35–25 分钟窗口首次成功记录 Under bid/ask/mid、总分线、
  slug、开赛时间、距开赛分钟数（一场一条，去重）；赛前 7–3 分钟再记
  t5 快照作收盘代理，CLV = t5 mid − t30 ask。窗口错过记 missing+reason，
  绝不补价
- 合格组：t30 ask ≤ 0.55；ask > 0.55 照记为不合格对照组
- 结算：开赛 +3 小时后查 Gamma 市场结算（Under 赢/输/void），平 10 股
  按 t30 ask 算理论盈亏/ROI；state.json 汇总全样本/合格/不合格三组
  胜率、均价、ROI、平均 CLV 与 missing 数
- 判定线：50 已结算初判、100 正式；合格组 ROI>0 且平均 CLV≥0 才谈
  实盘讨论；50 已结算时合格 ROI<-10% 或平均 CLV<-0.01 则 H1 否决
  （判定线同时写在 state.json `judgement_lines`）
