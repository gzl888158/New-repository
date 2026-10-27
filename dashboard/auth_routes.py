"""
Authentication routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: send-code, login, password-login, logout, validate.
"""
import re as _re
import time
from flask import jsonify, request
from loguru import logger

_PHONE_RE = _re.compile(r'^1[3-9]\d{9}$')


def register_routes(app):
    """Register authentication routes"""

    def _mask_phone(phone: str) -> str:
        """脱敏手机号，仅保留前 3 后 4。"""
        if len(phone) >= 7:
            return phone[:3] + "****" + phone[-4:]
        return phone

    # Lazy accessors for shared state defined in dashboard_api.py
    def _get_check_rate_limit():
        from dashboard_api import check_rate_limit
        return check_rate_limit

    def _get_verification_store():
        from dashboard_api import verification_store
        return verification_store

    def _get_sms_sender():
        from dashboard_api import sms_sender
        return sms_sender

    def _get_session_manager():
        from dashboard_api import session_manager
        return session_manager

    def _get_account_hashes():
        from dashboard_api import _account_hashes
        return _account_hashes

    # ═══════════════════════════════════════════════════════════════
    # 手机验证码登录 API
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/auth/send-code', methods=['POST'])
    def auth_send_code():
        """发送登录验证码。"""
        check_rate_limit = _get_check_rate_limit()
        verification_store = _get_verification_store()
        sms_sender = _get_sms_sender()

        client_ip = request.remote_addr or "unknown"
        if not check_rate_limit(f"send_code:{client_ip}", per_minute=5, window=60):
            return jsonify({"error": "请求过于频繁，请稍后再试"}), 429
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "")).strip()
        if not _PHONE_RE.match(phone):
            return jsonify({"error": "请输入有效的中国大陆手机号"}), 400
        ok, reason = verification_store.can_send(phone)
        if not ok:
            return jsonify({"error": reason}), 429
        code = verification_store.generate(phone)
        sent, msg = sms_sender.send_verification_code(phone, code)
        if not sent:
            return jsonify({"error": msg}), 502
        resp = {"message": "验证码已发送", "expire_seconds": verification_store.expire_seconds}
        # console 模式回显验证码便于本地联调；生产（aliyun/tencent）不回显
        if sms_sender.provider == "console":
            resp["debug_code"] = code
        return jsonify(resp), 200


    @app.route('/api/auth/login', methods=['POST'])
    def auth_login():
        """校验验证码并签发长期会话 Token。"""
        check_rate_limit = _get_check_rate_limit()
        verification_store = _get_verification_store()
        session_manager = _get_session_manager()

        client_ip = request.remote_addr or "unknown"
        if not check_rate_limit(f"login:{client_ip}", per_minute=10, window=60):
            return jsonify({"error": "请求过于频繁，请稍后再试"}), 429
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "")).strip()
        code = str(data.get("code", "")).strip()
        if not _PHONE_RE.match(phone):
            return jsonify({"error": "请输入有效的中国大陆手机号"}), 400
        if not code:
            return jsonify({"error": "请输入验证码"}), 400
        ok, reason = verification_store.verify(phone, code)
        if not ok:
            return jsonify({"error": reason}), 401
        token = session_manager.create(phone)
        return jsonify({
            "token": token,
            "phone": _mask_phone(phone),
            "expires_at": time.time() + session_manager.ttl_seconds,
        }), 200


    @app.route('/api/auth/password-login', methods=['POST'])
    def auth_password_login():
        """账号密码登录，签发长期会话 Token。"""
        check_rate_limit = _get_check_rate_limit()
        session_manager = _get_session_manager()
        _account_hashes = _get_account_hashes()

        client_ip = request.remote_addr or "unknown"
        if not check_rate_limit(f"pw_login:{client_ip}", per_minute=10, window=60):
            return jsonify({"error": "请求过于频繁，请稍后再试"}), 429
        data = request.get_json(silent=True) or {}
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        if not username or not password:
            return jsonify({"error": "请输入账号和密码"}), 400
        from werkzeug.security import check_password_hash
        pw_hash = _account_hashes.get(username)
        # 统一错误提示，避免泄露账号是否存在
        if not pw_hash or not check_password_hash(pw_hash, password):
            return jsonify({"error": "账号或密码错误"}), 401
        token = session_manager.create(f"user:{username}")
        return jsonify({
            "token": token,
            "username": username,
            "expires_at": time.time() + session_manager.ttl_seconds,
        }), 200


    @app.route('/api/auth/logout', methods=['POST'])
    def auth_logout():
        """注销当前会话 Token。"""
        session_manager = _get_session_manager()

        auth_header = request.headers.get('Authorization', '')
        token = auth_header[7:] if auth_header.startswith('Bearer ') else ''
        if token:
            session_manager.revoke(token)
        return jsonify({"message": "已退出登录"}), 200


    @app.route('/api/auth/validate', methods=['GET'])
    def auth_validate():
        """校验当前会话 Token 是否有效，返回绑定手机号（脱敏）。"""
        session_manager = _get_session_manager()

        auth_header = request.headers.get('Authorization', '')
        token = auth_header[7:] if auth_header.startswith('Bearer ') else ''
        if token and session_manager.validate(token):
            phone = session_manager.get_phone(token) or ""
            return jsonify({"valid": True, "phone": _mask_phone(phone)}), 200
        return jsonify({"valid": False}), 401
