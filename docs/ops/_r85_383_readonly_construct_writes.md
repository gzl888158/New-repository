#383 取证 —— 「只读意图」构造 KillSwitch 会重写实盘状态文件（第 85 轮）

## 命题
`KillSwitch.__init__ → _load()` 的 fail-closed 回武装分支带 `self._save()`
（`core/kill_switch.py:70-78`，由 `_load` 在 `:85/:114` 调用），因此**任何进程只要构造一个
默认路径的 KillSwitch 实例**（看板、引擎、对齐工具、一次性 `python -c` 探针），
都会立刻重写 `data/kill_switch_state.json`：mtime 被覆盖、history +1、`enabled` 被改写。

## 红证（对实盘零影响：全程只碰 %TEMP% 下的副本）
```
$ python -X utf8   # 复制 00:05:06 那次手写解除的键集合到临时文件，然后仅构造
constructor wrote the file: True
enabled now: True rows added: 1
last row: {"action": "enable", "reason": "磁盘状态声明已解除但凭证不可验证（#367/#375 verdict=key_set）：reason=r83: ...
in-memory enabled: True
CRITICAL | core.kill_switch:_arm_fail_closed:77 - ⛔ KillSwitch 回武装（fail-closed）: ...
```
对照组（同一实盘文件的副本，`enabled=true`）：**仅告警、不写盘**
`constructor wrote the file: False`（走 `_load:121-124` 的 restored 分支）
⇒ 写盘只发生在「回武装」分支，即 **#367/#375 的拒绝路径本身是写路径**。

## 已发生的实例（本会话）
`data/kill_switch_state.json` 的 mtime = **2026-11-26 01:31:51**，其内新增行 reason 为
`…（#375 verdict=key_set）…` —— 与本会话中间版本（`--` 前尚未加 `#367/` 前缀）逐字对应，
即我 01:3x 的一次只读探测触发。实盘原文件在 01:38:07 已抓为
`docs/ops/_r85_killswitch_state_0138_orig.json`（sha256 前缀 `1b796c5bd0e15e91`，8,340 字节，
history 41 行），伪造行的内容因被写进新 reason 而**侥幸留存**；mtime 证据已不可恢复。

## 影响
1. 介入即毁证：读一次就把「谁在何时解除」的时间戳换成「我读的时刻」；
2. 多进程共写同一文件：看板 pid 91360、引擎 pid 69984、任何工具都能重写安全状态；
3. 「保持暂停」依旧只是动作而非状态（#286 同族）——只不过这次是往安全侧偏。

## 建议（须运营者签字，本轮不改判据）
- `_arm_fail_closed` 改成「内存立即武装 ＋ 落盘走带身份的审计通道」：
  保留原文件（`rename` 成 `kill_switch_state.json.rearm-<ts>.<pid>.json`）再写新态，
  使 mtime 与原内容事后可查；或只追加 `data/control_audit.jsonl` 而不动状态文件。
- 只读构造应显式：`KillSwitch(state_file=..., read_only=True)`（默认 False），
  探针/看板一律用 read_only，杜绝「查看」等于「改写」。
