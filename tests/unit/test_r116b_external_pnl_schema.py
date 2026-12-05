"""r116b（#499）：`risk.external_pnl_exclusion` 必须在 pydantic schema 里显式声明。

实盘现场（2026-12-05 15:30 重启装载 r116 后）：
- config.yaml 里 `risk.external_pnl_exclusion.enabled: true`（键在盘上）；
- `configs.settings.load_config()` 走 `AppConfig(**config).model_dump()`，
  RiskConfig 未声明该键 ⇒ 被静默丢弃；
- `risk/global_risk.py` 端读到空配置 ⇒ `risk_status.json` 里
  `external_pnl_exclusion.enabled=false`、tracker 不轮询。

与 #158（`system.data_dir` 被吞）同族：schema 白名单式吞键。
改前红：本文件前三个用例在未声明字段时失败。
"""
import yaml

from configs.settings import RiskConfig

_BLOCK = {"enabled": True, "poll_interval": 20.0, "retention_days": 8}


def _risk_section_from_disk():
    raw = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    section = dict(raw["risk"])
    # 盘上的块原样带上（不复用 yaml 里那份，保证本测试自包含）
    section["external_pnl_exclusion"] = dict(_BLOCK)
    return section


def test_risk_config_declares_external_pnl_exclusion():
    """schema 门：字段必须显式声明（否则 model_dump() 丢弃）。"""
    assert "external_pnl_exclusion" in RiskConfig.model_fields


def test_risk_config_preserves_block_through_model_dump():
    """行为门：传入的块必须在 model_dump(exclude_none=True) 后原样可见。"""
    dumped = RiskConfig(**_risk_section_from_disk()).model_dump(exclude_none=True)
    assert dumped.get("external_pnl_exclusion") == _BLOCK


def test_disk_config_carries_enabled_true():
    """盘上配置门：运营者已在 config.yaml 启用（r116 激活前提）。"""
    raw = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    block = raw["risk"].get("external_pnl_exclusion") or {}
    assert block.get("enabled") is True
