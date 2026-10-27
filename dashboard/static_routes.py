"""
Static file and page routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: / (root), /static/<path:filename>, /dashboard/v2,
/utilization-heatmap, /api/ab_tests/<filename>.
"""
import json
import os
import sys
from flask import jsonify
from loguru import logger


def register_routes(app):
    """Register static file and page routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # Static folder path (PyInstaller-compatible)
    def _get_static_folder():
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'static')

    def _get_resource_path(relative_path: str) -> str:
        """PyInstaller兼容：获取打包后资源文件的绝对路径"""
        if getattr(sys, 'frozen', False):
            base = sys._MEIPASS
        else:
            base = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(base, relative_path)

    _static_folder = _get_static_folder()

    # -------------------------------------------------------------------
    # /  GET  (root)
    # -------------------------------------------------------------------
    @app.route('/')
    def index():
        """返回主页 - 企业级交易终端（dashboard_v2）"""
        return app.send_static_file('dashboard_v2.html')

    # -------------------------------------------------------------------
    # /static/<path:filename>  GET
    # -------------------------------------------------------------------
    @app.route('/static/<path:filename>')
    def serve_static(filename):
        """提供静态文件（JS/CSS/字体等）"""
        try:
            file_path = os.path.join(_static_folder, filename)
            # 安全检查：防止目录穿越
            real_path = os.path.realpath(file_path)
            if not real_path.startswith(os.path.realpath(_static_folder)):
                return "Forbidden", 403
            if not os.path.exists(file_path):
                return "Not Found", 404
            # 根据文件类型设置 MIME
            ext = os.path.splitext(filename)[1].lower()
            mime_map = {
                '.js': 'application/javascript',
                '.css': 'text/css',
                '.woff2': 'font/woff2',
                '.woff': 'font/woff',
                '.ttf': 'font/ttf',
                '.svg': 'image/svg+xml',
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.json': 'application/json',
            }
            mimetype = mime_map.get(ext, 'application/octet-stream')
            from flask import send_file as _send_file
            return _send_file(file_path, mimetype=mimetype)
        except Exception as e:
            logger.error(f"Error serving static file '{filename}': {e}")
            return f"Error: {e}", 500

    # -------------------------------------------------------------------
    # /dashboard/v2  GET
    # -------------------------------------------------------------------
    @app.route('/dashboard/v2')
    def dashboard_v2_page():
        """生产级仪表板 V2 页面"""
        return app.send_static_file('dashboard_v2.html')

    # -------------------------------------------------------------------
    # /utilization-heatmap  GET
    # -------------------------------------------------------------------
    @app.route('/utilization-heatmap')
    def utilization_heatmap_report():
        """资金利用率热力图检查报告（时段×波动率 / 策略×时段）"""
        from flask import send_file as _send_file
        _report_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'docs', 'utilization_heatmap_report_2026-08-18.html')
        if not os.path.exists(_report_path):
            return "Utilization heatmap report not found", 404
        return _send_file(_report_path, mimetype='text/html')

    # -------------------------------------------------------------------
    # /api/ab_tests/<filename>  GET
    # -------------------------------------------------------------------
    @app.route('/api/ab_tests/<filename>', methods=['GET'])
    def get_ab_test_report(filename):
        """获取指定 A/B 测试报告详情"""
        try:
            if "/" in filename or "\\" in filename or ".." in filename:
                return jsonify({"error": "Invalid filename"}), 400

            fpath = os.path.join("./data/ab_tests", filename)
            if not os.path.exists(fpath):
                return jsonify({"error": "Report not found"}), 404

            with open(fpath, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return jsonify(data)
        except Exception as e:
            logger.error(f"Error getting A/B test report: {e}")
            return jsonify({"error": str(e)}), 500
