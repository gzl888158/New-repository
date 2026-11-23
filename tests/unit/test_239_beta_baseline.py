"""#239 β 基准剥离测试：验证随机置换检验与随机基准检验的实现。

本测试验证 _strategy_core_falsification.py 的 beta 阶段功能：
1. _permutation_test: 分层内随机置换检验
2. _random_baseline_test: 跨分层随机基准检验
3. stage_beta: 完整的 β 剥离分析流程
"""
import pytest
from collections import defaultdict


def test_permutation_test_preserves_mean():
    """测试 _permutation_test：置换检验应保持均值不变（零假设均值 ≈ 实际均值）。"""
    from scripts.ops._strategy_core_falsification import _permutation_test
    
    # 测试数据：一组有正有负的值
    vals = [0.1, -0.05, 0.2, -0.1, 0.15, -0.08, 0.12]
    actual_mean, null_mean, null_std = _permutation_test(vals, n_perm=500, seed=20261123)
    
    # 置换检验的零假设均值应该非常接近实际均值（因为置换保持总和不变）
    assert abs(actual_mean - null_mean) < 0.01, \
        f"置换检验均值偏差过大：actual={actual_mean}, null={null_mean}"
    
    # 标准差应该很小（因为置换不改变分布，只改变顺序）
    assert null_std < 0.05, f"置换检验标准差过大：{null_std}"


def test_random_baseline_test():
    """测试 _random_baseline_test：随机基准检验应能区分显著与不显著的情况。"""
    from scripts.ops._strategy_core_falsification import _random_baseline_test
    
    # 场景 1：所有分层的值都相同（无差异化）⇒ z-score 应该接近 0
    strata_vals_1 = {
        ("BTC", "long", "1-5m"): [0.1, 0.1, 0.1],
        ("ETH", "long", "1-5m"): [0.1, 0.1, 0.1],
    }
    actual_1, null_1, std_1 = _random_baseline_test(strata_vals_1, n_perm=500, seed=20261123)
    z_1 = (actual_1 - null_1) / std_1 if std_1 > 1e-9 else 0.0
    assert abs(z_1) < 0.5, f"无差异化场景 z-score 应接近 0，实际 z={z_1}"
    
    # 场景 2：分层有明显差异（但这里测试的是随机基准，不是分层差异）
    # 随机基准检验的核心是：实际均值 vs 从全局池随机抽样的期望
    strata_vals_2 = {
        ("BTC", "long", "1-5m"): [0.5, 0.6, 0.7],
        ("ETH", "long", "1-5m"): [-0.2, -0.1, 0.0],
    }
    actual_2, null_2, std_2 = _random_baseline_test(strata_vals_2, n_perm=500, seed=20261123)
    # 实际均值 = (0.5+0.6+0.7-0.2-0.1+0.0) / 6 = 0.25
    # 随机基准均值应该接近实际均值（因为是从同一个池子里抽样）
    assert abs(actual_2 - null_2) < 0.1, \
        f"随机基准偏差过大：actual={actual_2}, null={null_2}"


def test_random_baseline_test_empty():
    """测试 _random_baseline_test：空输入应返回 0。"""
    from scripts.ops._strategy_core_falsification import _random_baseline_test
    
    strata_vals = {}
    actual, null, std = _random_baseline_test(strata_vals, n_perm=100, seed=20261123)
    assert actual == 0.0
    assert null == 0.0
    assert std == 0.0


def test_beta_stage_interpretation():
    """测试 β 剥离的经济学解释：z-score 接近 0 表示策略无超额收益。"""
    from scripts.ops._strategy_core_falsification import _random_baseline_test
    
    # 模拟一个"无技能"的策略：各分层的结果随机分布
    import random
    rng = random.Random(20261123)
    
    strata_vals = {}
    for symbol in ["BTC", "ETH", "XRP"]:
        for direction in ["long", "short"]:
            for hold in ["1-5m", "5-30m"]:
                key = (symbol, direction, hold)
                # 随机生成 -0.1 到 +0.1 的收益
                strata_vals[key] = [rng.uniform(-0.1, 0.1) for _ in range(10)]
    
    actual, null, std = _random_baseline_test(strata_vals, n_perm=1000, seed=20261123)
    z = (actual - null) / std if std > 1e-9 else 0.0
    
    # 随机策略的 z-score 应该接近 0（在 2σ 内）
    assert abs(z) < 2.0, f"随机策略 z-score 应接近 0，实际 z={z}"
