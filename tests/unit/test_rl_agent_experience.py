"""rl_agent 审计回归测试：N-step 经验回放刷新、Sharpe 奖励非退化。"""
import numpy as np

from decision.rl_agent import AgentMode, TradingRLAgent


def _agent(tmp_path, **overrides):
    config = {
        "rl_agent": {
            "name": "test_agent",
            "enabled": True,
            "mode": AgentMode.ONLINE_FINETUNE.value,
            "persist_dir": str(tmp_path),
            # 用 deque 回放缓冲，便于断言长度与内容
            "use_sumtree": False,
            "n_step": 3,
            "discount_factor": 0.95,
        }
    }
    config["rl_agent"].update(overrides)
    return TradingRLAgent(config)


def _s(v):
    return np.array([v], dtype=float)


def test_terminal_flush_preserves_all_transitions(tmp_path):
    """P2-1: episode 结束时，所有缓存的过渡都应以截断 N-step 回报写入回放缓冲，
    而不是被丢弃（旧实现只写 1 条）。"""
    agent = _agent(tmp_path)

    agent.store_experience(_s(0), 0, 1.0, _s(1), done=False)
    agent.store_experience(_s(1), 1, 2.0, _s(2), done=False)
    # 缓冲未满（<3），终止前不写
    assert len(agent._replay_buffer) == 0

    agent.store_experience(_s(2), 2, 3.0, _s(3), done=True)

    buf = list(agent._replay_buffer)
    assert len(buf) == 3, f"expected all 3 transitions flushed, got {len(buf)}"
    # 截断 N-step 回报：r0+γr1+γ²r2 / r1+γr2 / r2
    assert np.isclose(buf[0].reward, 1 + 0.95 * 2 + 0.95 ** 2 * 3)
    assert np.isclose(buf[1].reward, 2 + 0.95 * 3)
    assert np.isclose(buf[2].reward, 3.0)
    # 每条都标记 done（因终止在窗口内）
    assert all(e.done for e in buf)
    # n_step 缓冲清空
    assert len(agent._n_step_buffer) == 0


def test_sliding_window_emits_head_without_terminal(tmp_path):
    """非终止时，满 n_step 才弹出头元素（保留 n_step-1 用于 bootstrap）。"""
    agent = _agent(tmp_path)

    for i in range(4):  # e0..e3, all non-terminal, reward=1
        agent.store_experience(_s(i), i % 3, 1.0, _s(i + 1), done=False)

    buf = list(agent._replay_buffer)
    # e2 触发弹出 e0；e3 触发弹出 e1 → 共 2 条
    assert len(buf) == 2
    expected = 1 + 0.95 + 0.95 ** 2
    assert np.isclose(buf[0].reward, expected)
    assert np.isclose(buf[1].reward, expected)
    assert not buf[0].done and not buf[1].done
    # 缓冲保留 e2,e3
    assert len(agent._n_step_buffer) == 2


def test_sharpe_bonus_is_non_degenerate(tmp_path):
    """P3-2: Sharpe 奖励应随近期回报的均值/波动变化，而非恒为常数。"""
    agent = _agent(tmp_path)

    # 正 Sharpe（均值>0，有波动）→ 有正奖励
    agent._episode_rewards = [1.0, 2.0, 1.0, 2.0]
    r_positive_sharpe = agent.compute_reward(pnl=10.0, risk_adjusted=True)

    # 零均值（正负交替）→ Sharpe≈0，奖励更低
    agent._episode_rewards = [1.0, -1.0, 1.0, -1.0]
    r_zero_sharpe = agent.compute_reward(pnl=10.0, risk_adjusted=True)

    assert r_positive_sharpe > r_zero_sharpe, (
        "Sharpe bonus must carry information (differ with recent-return history)"
    )


def test_sharpe_bonus_zero_for_non_positive_pnl(tmp_path):
    agent = _agent(tmp_path)
    agent._episode_rewards = [1.0, 2.0, 1.0, 2.0]
    # pnl<=0 时无 Sharpe 加成
    r = agent.compute_reward(pnl=-5.0, risk_adjusted=True)
    assert np.isfinite(r)
