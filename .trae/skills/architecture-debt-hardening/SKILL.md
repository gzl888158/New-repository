---
name: architecture-debt-hardening
description: Harden the OKX quant trading repo against architecture-debt items while keeping the complexity-freeze gate green. Use when the user asks to 优化架构债务/还债/debt/清理技术债 or follow a debt list. Do not use for greenfield features or strategy logic changes.
---

# Architecture Debt Hardening

本仓库有 `scripts/complexity_freeze.py` 复杂度冻结门禁，**任何生产代码改动都必须保证门禁 PASS**。
本 skill 固化"还债"工作流：最小化改动、保持 fail-closed、从存量冗余中压缩 LOC 抵消增量、补单测、双门禁放行。

## 触发条件

用户请求包含以下语义时调用：
- "按架构债务清单优化"
- "还债" / "清理技术债" / "优化架构债务"
- "继续优化下一个债务"
- 给出 debt 清单 / TODO 列表，要求逐项落地

## 标准工作流

### 第 1 步：勘探 + 调用链梳理

```
Grep 定位目标符号（函数/常量/分支）的全部调用点
Read 每个调用点的上下文，确认是否有 symbol / 策略名 / 方向 等上下文可穿透
标注：哪些是全局聚合层（无 symbol），哪些是 per-symbol 执行层（有 symbol）
```

调研结论要落到 TODO，包括：调用点数量、每个调用点的 symbol 上下文、改动面预估。

### 第 2 步：fail-closed 优先设计

涉及资金/开仓/风控的路径，设计时遵循：
- 无数据 / 异常 → **阻断或返回保守值**，绝不放行激进敞口
- 新增参数一律 `= None` 或 `= default`，保证**向后兼容**（旧调用点不传参行为不变）
- 新增状态字段用空 dict/False 初值（fail-closed）
- 不改已有函数的返回结构，只增强

### 第 3 步：最小实施 + LOC 抵消（核心）

复杂度门禁三条规则：
- **A**：生产总 LOC 净增长 ≤ 0
- **B**：每个存量文件行数不净增
- **C**：超长函数（≥150 行）个数不净增，单个超长函数行数不净增

实施时同步抵消 LOC，**不要等门禁 FAIL 再回头补**：

| 抵消手段 | 适用场景 | 收益 |
|---|---|---|
| 多行 `logger.info(f"...\n  f"...")` 合并为单行 | 回退段/日志 | -3~4 行/处 |
| 超长 docstring 压缩为一行（保留语义） | 辅助方法 | -3~6 行/处 |
| 提取辅助方法替代内联逻辑 | 超长函数（规则 C） | 净行数不变但缩短函数 |
| `old = ...; weights = {}; for k: weights[k]=...` 压成 dict comprehension | 权重计算 | -2~3 行 |

**硬约束**：如果新增功能确实需要净增 LOC，先尝试上述手段抵消；实在无法抵消才执行
`.\.venv\Scripts\python.exe scripts\complexity_freeze.py --update` 并在汇报中说明净增行数与理由。

### 第 4 步：补单测

单测文件优先复用已有 `tests/unit/test_*.py`，不新建文件。测试维度：
1. **核心场景**：债务问题的反面验证（如 BTC trend=True 但 SOL per-symbol trend=False → 分配 0）
2. **边界**：None / 空 / 异常 → fail-closed
3. **向后兼容**：不传新参数时行为与改动前一致
4. **不改阻断**：如涉及平仓链路，显式断言 `action == "approve"`

### 第 5 步：双门禁放行

```powershell
# 复杂度冻结（必须 PASS）
.\.venv\Scripts\python.exe scripts\complexity_freeze.py

# 全量回归（必须 0 failed）
.\.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py
```

两个都 PASS 才汇报完成。任一 FAIL：先定位根因，禁止归为"已知问题"。

## 报告格式

每个债务项完成后用表格汇报：

| 项 | 内容 |
|---|---|
| 问题 | 债务描述 + 根因 |
| 改动 | 文件 + 行号 + 要点 |
| 设计要点 | fail-closed / 向后兼容 / 不阻断 等约束如何满足 |
| 门禁 | N passed, 0 failed；复杂度 PASS LOC=X（基线 Y, Δ） |

## 反模式（禁止）

1. 改完直接跑全量，跳过复杂度门禁 —— 必触发规则 A/B/C
2. 用 `--update` 刷新基线而不尝试抵消 —— 基线只在无法抵消时使用
3. 新增参数用必填位置参数 —— 破坏向后兼容
4. 在已有超长函数里继续堆逻辑 —— 触发规则 C，必须提取辅助方法
5. 异常时放行开仓信号 —— 违反 fail-closed
6. 新建 `*.md` 文档 —— 仅在用户明确要求时创建
