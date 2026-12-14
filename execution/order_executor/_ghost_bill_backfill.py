"""O3: 判 ghost_close 之前先用平仓账单回填真实 pnl。

实现已迁至 `_ghost_bill_accumulation.py`（r174 增加累计与 journal 收口，
为守住本文件的复杂度冻结基线），此处保留原导入路径。
"""
from ._ghost_bill_accumulation import GhostBillBackfillMixin

__all__ = ["GhostBillBackfillMixin"]
