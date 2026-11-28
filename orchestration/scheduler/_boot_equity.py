"""boot 权益同步（#471）：取数与赋值分开，取数整段离开事件循环。

现场：`TradingScheduler.__init__` 跑在循环线程上（`main.py:413 asyncio.run` → `:395`），
里面用 `future.result(timeout=10)` 阻塞等 REST——超时只防永久挂死、不防占着循环等，
而且 `with ThreadPoolExecutor` 退出时还要等 worker ⇒ 那个 10 s 连挂死都防不住。
今日 3/3 次 boot 各命中一次（13:44:35／15:15:20／18:32:03，loop_lag dump 实证）。

口径冻结：权益来源、`_parse_account_info` 解析、`equity > 0` 才写、10 s 超时与失败回退
全部与改前一致；**赋值必须发生在构造依赖 total_capital 的组件之前**（延后赋值＝动资金基准）。
"""
import concurrent.futures
from typing import Any, Dict

from loguru import logger

from core.okx_client import OKXClient


def apply_boot_equity(config: Dict[str, Any], okx_client: Any, account_info: Any) -> None:
    """把 boot 取到的账户权益写进 config（纯赋值，不发 REST）。"""
    if not account_info:
        return
    parsed = okx_client._parse_account_info(account_info)
    equity = float(parsed.total_equity) if parsed else 0.0
    if equity > 0:
        config["trading"]["total_capital"] = equity
        logger.info(f"Updated trading.total_capital to actual USDT equity: {equity:.2f} USDT")


def resolve_boot_account_info(injected: Any, okx_client: Any, site: str = "") -> Any:
    """装配期权益取数的唯一入口（#477）：注入优先，未注入才就地取数。

    三态刻意分开：`None`＝该入口没预取（scripts/*、单测）⇒ 走原路径；
    `{}`＝预取过但失败 ⇒ **不就地重取**（重取就是把 REST 搬回循环，#471 同一纪律）；
    非空 dict ⇒ 直接用。
    """
    if injected is None:
        return okx_client.get_account_info()
    if not injected:
        logger.warning(
            f"[BOOT-EQUITY-NO-ACCOUNT] {site}: boot 权益预取无结果，"
            f"跳过本次权益同步（不就地重取 REST，#477）"
        )
        return None
    return injected


def fetch_boot_account_info_blocking(config: Dict[str, Any]) -> Any:
    """boot 权益取数（**阻塞**，只由 main() 经 asyncio.to_thread 调用）。

    取数与赋值分开后，超时迟到的线程不会再改 config。
    """
    client = OKXClient(config)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(client.get_account_info)
            return future.result(timeout=10)
    except concurrent.futures.TimeoutError:
        # #486：回落值不是账户读数而是 config 陈旧种子（实盘 52.0 vs 181.5）⇒ 必须言明 unverified，
        # 否则风控会拿它与磁盘峰值相减造出假回撤（11-28 18:15:20 真实平仓现场）。
        logger.warning("Timeout fetching account equity for capital config, using configured value "
                       "(#486: unverified seed, not an account reading)")
        return None
    except Exception as e:
        logger.warning(f"Could not fetch account equity for capital config: {e}")
        return None
    finally:
        client.close()