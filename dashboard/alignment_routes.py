"""账户口径只读出口（第 79 轮 台账#341/#342/#350-#353）。

单独成模块而不是塞进 `system_routes.register_routes`：后者 282 行已经是复杂度冻结基线，
「加长 god function」是门禁明令禁止的方向（#321 拆分债的正向做法——新逻辑进新模块，
而不是把存量函数再撑长 33 行）。

这里只有渲染，没有判据：判据全部住在 `utils/account_alignment.py`，与
`scripts/ops/account_align.py` 共用同一把尺（#308 同族病的防治条款——两个出口各写一份
`SELECT`，迟早一个说 7.31、另一个说 0）。
"""
from flask import jsonify
from loguru import logger


def register_routes(app):
    """注册账户口径的两条只读出口。"""

    @app.route('/api/system/account_alignment', methods=['GET'])
    def get_system_account_alignment():
        """只读出口：本地说法与交易所最后真读数并排（台账#342/#172/#344/#345/#346/#347/#350-#353）。

        读侧**不联网**（#326 常驻规则）：可达性只读 `exchange_reachability` 落过盘的那次判定，
        交易所接口一次也不打——看板每次刷新都不该变成一次对外请求。
        契约与 #272/#318/#330 同形：读不到也回 200，并把「读不到」写进各段自己的 `gaps`，
        绝不把缺测折算成 0（#352 的教训：满盘的占位 0 看起来比「不知道」更像结论）。
        """
        try:
            from utils.account_alignment import alignment_report

            try:
                from configs import settings as _cfg_settings

                cfg_path = _cfg_settings.config_yaml_path()
            except Exception:
                # 路径解析失败交给尺子记成 gap，不在这里编一个默认值（#264 同族病）
                cfg_path = None
            return jsonify(alignment_report(config_path=cfg_path))
        except Exception as e:
            logger.error("Error reading account alignment: {}", e)
            return jsonify({"state": "stat_error", "error": str(e),
                            "gaps": [f"reader_error:{type(e).__name__}"]})


    @app.route('/api/system/exchange_reachability', methods=['GET'])
    def get_system_exchange_reachability():
        """只读出口：上一次可达性判词（台账#341）。

        存在理由：`code 50110`（API key 的 IP 白名单拒绝）与传输死亡是两种不同的故障——
        前者只有操作者能解（去控制台改白名单），后者才轮到切节点。把它们塌成一句
        「网络不行」会让等待错人，11-25 上午就是这么绕了 40 分钟的。
        """
        try:
            from utils.exchange_reachability import read_reachability_status
            return jsonify(read_reachability_status())
        except Exception as e:
            logger.error("Error reading exchange reachability: {}", e)
            return jsonify({"state": "stat_error", "verdict": None,
                            "gaps": [f"reader_error:{type(e).__name__}"]})
