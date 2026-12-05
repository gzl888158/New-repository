"""Qbot 实盘执行入口：默认要求有效签字件；--dry-run 全程零 POST。

用法：
    # 只读预检（arm 有效才跑；本机主引擎若持有 BTC/ETH 仓位会明确拒绝）
    .venv/Scripts/python.exe scripts/qbot_live.py --preflight-only
    # 试运行（零 POST，只读跑通 行情→策略→执行器 接线）
    .venv/Scripts/python.exe scripts/qbot_live.py --dry-run --duration 60 --tag dry1
    # 正式（必须已 arm；预检拒绝则退出码 3）
    .venv/Scripts/python.exe scripts/qbot_live.py --duration 0

退出码：0=正常结束；2=ArmError（无签字/过期/令牌不符）；3=预检拒绝；4=运行器异常。
密钥只从环境（.env）读取，绝不打印；签字件路径默认 runtime/qbot/live_arm.json。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qbot.config import DEFAULT_CONFIG, load_config  # noqa: E402
from qbot.exchange import OkxPrivateClient  # noqa: E402
from qbot.feed import OkxPublicFeed  # noqa: E402
from qbot.live_arm import ArmError, load_arm  # noqa: E402
from qbot.live_exec import LiveExecError, LiveExecutor  # noqa: E402
from qbot.live_runner import LiveRunner  # noqa: E402

DEFAULT_ARM = ROOT / "runtime" / "qbot" / "live_arm.json"


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except Exception:
        pass


def _client(cfg) -> OkxPrivateClient:
    key = os.environ.get("OKX_API_KEY") or ""
    secret = os.environ.get("OKX_SECRET_KEY") or ""
    passphrase = os.environ.get("OKX_PASSPHRASE") or ""
    if not (key and secret and passphrase):
        raise SystemExit("[live] OKX_API_KEY/OKX_SECRET_KEY/OKX_PASSPHRASE 未配置")
    base_url = os.environ.get("OKX_BASE_URL") or "https://www.okx.com"
    proxy = os.environ.get("OKX_PROXY") or cfg.feed.proxy
    return OkxPrivateClient(key, secret, passphrase, base_url=base_url,
                            proxy=proxy, timeout_s=10.0, simulated=False)


def _preflight_only(cfg, arm_path: Path) -> int:
    arm = load_arm(arm_path, dict(os.environ), time.time())
    feed = OkxPublicFeed(cfg.feed)
    instruments = feed.load_instruments(list(cfg.feed.symbols))
    executor = LiveExecutor(client=_client(cfg), instruments=instruments,
                            caps=arm, data_dir=Path(cfg.supervisor.live.data_dir),
                            dry_run=True, now_fn=time.time)
    try:
        observed = executor.preflight()
    except LiveExecError as exc:
        print(json.dumps({"preflight": "REFUSED", "reason": str(exc)},
                         ensure_ascii=False))
        return 3
    print(json.dumps({"preflight": "OK", **observed}, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Qbot live execution runner")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--arm", default=str(DEFAULT_ARM))
    parser.add_argument("--dry-run", action="store_true",
                        help="零 POST：下单/撤单/全平全部跳过")
    parser.add_argument("--preflight-only", action="store_true",
                        help="只做签字校验 + 只读预检，不跑行情循环")
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--max-ticks", type=int, default=0)
    parser.add_argument("--tag", default=None)
    parser.add_argument("--state-dir", default=None,
                        help="覆盖 qbot 状态根目录（不影响 live 数据目录）")
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    _load_dotenv()
    cfg = load_config(args.config)
    if args.state_dir:
        cfg = replace(cfg, paper=replace(cfg.paper, state_dir=args.state_dir))
    arm_path = Path(args.arm)

    try:
        if args.preflight_only:
            return _preflight_only(cfg, arm_path)
        runner = LiveRunner(cfg, client=_client(cfg), arm_path=arm_path,
                            dry_run=args.dry_run, tag=args.tag)
        report = runner.run(duration_s=args.duration,
                            max_ticks=(args.max_ticks or None))
    except ArmError as exc:
        print(json.dumps({"error": "arm_invalid", "detail": str(exc)},
                         ensure_ascii=False))
        return 2
    except Exception:
        traceback.print_exc()
        return 4

    summary = {
        "tag": report.get("tag"),
        "dry_run": report.get("dry_run"),
        "halted": report.get("halted"),
        "breaches": report.get("breaches"),
        "fills": report.get("fills"),
        "round_trips": report.get("round_trips"),
        "net_total": report.get("net_total"),
        "report": str(runner.run_dir / "report.md"),
    }
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
