# 第 96 轮 #420 取证件：OKX 提交错误码的官方语义

= 这份文件回答一个问题 =
`execution/order_executor` 收到交易所返回的 `sCode` 后，**哪些码可以原参数重投、哪些码重投必然再拒**。
判据只认官方原文，不认注释里的猜测——`_executor.py:323-325` 三条注释（"OKX 请求频率限制／请求次数超限／接口限频"）
与官方语义无关，正是 #420 的根因。

## 出处

- 页面：https://www.okx.com/docs-v5/en/#error-code-rest-api-public-data （OKX API v5 指南 → Error Code → REST API）
- 抓取时间：2026-11-26T17:06:18Z（本机 2026-11-27 01:06）
- 抓取存证：`C:\Users\A\.qoder-cn\tmp\E-------\tool-outputs\session-ec9677b7-c4aa-85b2-bc88-38d904e8dfa8\webfetch-29d35635-47de-45cc-8b01-9e3796c9e221.md`
  （114,044 行；下表行号即该文件行号。页面表格在纯文本里被拆成「码 / HTTP 状态 / 原文」三行一组）
- 页面结构确认：码行号 107278、107781、107787、107895、108825、109023；50011 在文档里出现**两次**
  （107278 与 107284，第二组 HTTP 429、原文 "Too Many Requests"）⇒ 两个读法都按限频处理，见下表。

## 判据表（原文逐字照抄）

| sCode | HTTP | 官方原文（sMsg 模板） | 语义 | 修前 | 修后 |
|---|---|---|---|---|---|
| 50011 | 200 / 429 | `Rate limit reached. Please refer to API documentation and throttle requests accordingly.` ／ `Too Many Requests` | 真限频，退避后换一次就好 | 不在表 ⇒ `_classify_error` 返回 None＝硬失败，**一次都不重试** | `RATE_LIMIT` |
| 50013 | 429 | `Systems are busy. Please try again later.` | 服务端繁忙，官方明说"稍后再试" | 同上＝不重试 | `RATE_LIMIT` |
| 51000 | 400 | `Parameter {param0} error` | **参数错**：同参数重投必同果 | 注释写成"请求频率限制"⇒ `RATE_LIMIT`＝白烧配额 | 确定性拒绝（不重投） |
| 51001 | 200 | `Instrument ID, Instrument ID code or Spread ID doesn't exist.` | **标的都不存在**：重投不可能变出来 | 注释写成"请求次数超限"⇒ `RATE_LIMIT` | 确定性拒绝 |
| 51006 | 200 | `Order price is not within the price limit (max buy price: {param0} , min sell price: {param1} )` | 报价出价格带；**sMsg 自带当次价格带** | 注释写成"接口限频"⇒ `RATE_LIMIT` | 确定性拒绝＋价格带取证 |
| 51121 | 200 | `Order quantity must be a multiple of the lot size.` | 数量不是 lotSz 整数倍 | 已在内联 `non_retryable_codes` | 并入同一把尺（集合不变） |
| 51169 | 200 | `Order failed because you don't have any positions in this direction for this contract to reduce or close.` | 该方向无仓可平 | 已在内联集合；平仓侧另有 `_handle_close_failure` 清理链 | 集合不变；**平仓清理链顺序一字未动** |

对照官方"参数类"码族（51008 余额/保证金不足、51100–51106 撤改单参数、51279 post_only）与本轮无涉，
只保证原 `non_retryable_codes` 十个码一个不少——少一个＝凭空给它加上重投＝资金风险。

## 实盘现场（本轮危害的直接证据）

`logs/trading_2026-11-27.log`，同一 trace `evt-mwxqtsyq-00041`，pid 55404：

```
1779: 00:05:28.409 | core.okx_client:place_order:2255 - Failed to place order:
      {'code':'1','data':[{'clOrdId':'okxqtgridARBSWA1795709111740grid','sCode':'51006',
       'sMsg':'Order price is not within the price limit (max buy price: 0.11397, min sell price: 0.11058) '}]}
1780: 00:05:28.412 | _executor:_submit_and_finalize - Order execution failed: short ARB-USDT-SWAP (sCode=51006, ...)
1781: 00:05:28.414 | _reconciliation:_retry_order - Retrying order in 1.8s (attempt 1/3, symbol=ARB-USDT-SWAP, error_type=rate_limit)
1786: 00:05:30.273 | order_persistence:create_order - [order_persistence] create INIT: evt-mwxqtsyq-00041 ARB-USDT-SWAP
2126: 00:06:08.292 | 同上，sCode=51006，价格带已变成 (max buy 0.11395, min sell 0.11057)
2128: 00:06:08.294 | Retrying order in 2.0s (attempt 1/3, ..., error_type=rate_limit)
```

要害在两处：① `error_type=rate_limit` 出现在一个**业务拒绝**上——分类尺用错了地方；
② 重投用的还是**同一个 `clOrdId`、同一个 `order_data`**（`_retry_order` 直接 `await self._execute_order(order_data)`，
`_reconciliation.py:42`，不重新取价）⇒ 交易所侧看到的是一模一样的报价，第二次照样出带。
所以这条链的全部产出是：多烧一次 REST 配额＋把 `execute_order` 拖长约 38 s（#423 的分母）。

今日 sCode 普查（同一份日志，截至取证时）：`51006`×2、`51169`×1；`Non-retryable error` 分支 0 次命中。

## 刻意不动的边界

1. **未知错误码仍走"默认退避重投"**（`_handle_submit_failure` 末段）。把兜底从"重投"改成"落败"是收紧保障，须另行签字。
2. **51006 的价格带只做取证**：`_price_band_cache` 除 `_idempotency.py`/`_executor.py` 外不得有任何读者，
   更不得进定价、下单、撤改单路径（有源码门禁钉住）。将来若要用它校报价，那是**资金面改动**，另案另签。
3. 重投次数、退避底数、`_max_retry_attempts` 等参数一字未动；本轮只换"哪一类码该重投"的判据。
4. 平仓 51169 的 `_handle_close_failure`（`_executor.py:1382-1394`）清理链顺序不变。
