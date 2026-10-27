"""因子定期巡检（P1-⑤ 闭环）：对因子样本批量跑衰减告警，输出建议下线清单。"""
from typing import Dict, List

from analysis.multi_factor.factor_decay_alert import should_pull


def patrol(samples: Dict[str, Dict], min_half_life: float = 5.0,
           min_abs_ic: float = 0.0) -> Dict:
    """samples: {factor_name: {"factor": [...], "forward_return": [...], "ic_series": [...]}}。
    逐因子调用 should_pull，返回 {"ok", "pull_list", "details"}（JSON 安全）。"""
    details: Dict[str, Dict] = {}
    pull: List[str] = []
    for name, s in samples.items():
        r = should_pull(s.get("factor", []), s.get("forward_return", []),
                        s.get("ic_series", []),
                        min_half_life=min_half_life, min_abs_ic=min_abs_ic)
        details[name] = r
        if not r["ok"]:
            pull.append(name)
    return {"ok": not pull, "pull_list": pull, "details": details}
