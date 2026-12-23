# 2026-12-23 运维日报

## 08:15 隔夜运行审计（r219/r220已上线、r218自然全生命周期已对账）
- 08:13:55运行：health200/pid15164/uptime27209s；risk raw=engine221.64486229U、daily−0.09457467U、peak221.74088546U、pausedfalse、ext0/0；position_state count1 SUI long qty6coins avg.5777 mark.5768 unrealized−.0054U/margin1.73275U；OKX positions1/algo4/PROBE_OK。系统健康但隔夜实际回撤约0.043%，主要有一笔ARB趋势空单pnl_usdt−.1938816U，部分其他recovered_close路径仍有模型成本非零/与records不完全一致，待按退出路径专项。继续运行未人工干预。
- r219真实shadow已积累787行（00:41–08:13）；拒绝类型主要为ema_trend symbol焦点拒、grid单仓、ema capacity、trend焦点等。原始重复行不能当独立样本；r223实现episode链式去重与信号价偏离<=50bp过滤（离线报告工具，不改运行时）。真实离线结果见`_r223_shadow_robust_review.out`和`_r223_shadow_robust_h*.json`。
- 稳健79 episodes：trend symbol焦点拒（多ETH）跨5/15/30/60m净均+9.51/+27.06/+48.70/+109.10bp，胜率50/85.7/78.6/92.3%，为最值得继续验证的候选；ema symbol焦点拒短期负/混合不足以放宽；grid过滤后全为负，原报告高收益为陈旧格价伪影。仅单夜研究，不能直接调实盘参数。
- r221隔离修复closed records quantity待授权装载；历史r218 closed quantity11仍待离线迁移。
