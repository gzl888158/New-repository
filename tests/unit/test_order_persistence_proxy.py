from unittest.mock import MagicMock

import pytest
import requests

from core.okx_client import OKXClient
from execution.order_persistence import fetch_open_orders


def test_fetch_open_orders_requires_proxy_enforced_client_request():
    client = MagicMock()
    client._make_request.return_value = {"code": "0", "data": [{"ordId": "123"}]}

    orders = fetch_open_orders(client)

    assert orders == [{"ordId": "123"}]
    client._make_request.assert_called_once_with(
        "GET",
        "/api/v5/trade/orders-pending?instType=SWAP",
        require_proxy=True,
    )
    client.get_orders.assert_not_called()


def test_fetch_open_orders_rejects_clients_without_proxy_enforced_request():
    client = MagicMock(spec=["get_orders"])

    with pytest.raises(RuntimeError, match="proxy-enforced"):
        fetch_open_orders(client)

    client.get_orders.assert_not_called()


def test_proxy_required_request_never_falls_back_to_direct():
    client = object.__new__(OKXClient)
    client._rest_request_times = []
    client._rest_max_requests_per_window = 10
    client._rest_rate_limit_window = 1.0
    import threading
    client._rest_rate_limit_lock = threading.Lock()
    client._api_pool = None
    client._network_healthy = True
    client._is_rate_limited = MagicMock(return_value=False)
    client._get_active_proxy = MagicMock(return_value="http://127.0.0.1:7897")
    client._get_headers = MagicMock(return_value={})
    client.rest_url = "https://www.okx.com"
    client._connect_timeout = 1
    client._timeout = 1
    client._session = MagicMock()
    client._session.get.side_effect = requests.exceptions.ProxyError("proxy unavailable")
    client._session_direct = MagicMock()
    client.allow_direct_fallback = True
    client._on_network_failure = MagicMock()
    client._mark_proxy_failed = MagicMock()
    client._is_connection_refused = MagicMock(return_value=False)

    with pytest.raises(requests.exceptions.ProxyError):
        client._make_request(
            "GET",
            "/api/v5/trade/orders-pending?instType=SWAP",
            require_proxy=True,
        )

    client._session.get.assert_called_once()
    client._session_direct.get.assert_not_called()


def test_proxy_required_request_fails_before_direct_when_unconfigured():
    client = object.__new__(OKXClient)
    client._rest_request_times = []
    client._rest_max_requests_per_window = 10
    client._rest_rate_limit_window = 1.0
    import threading
    client._rest_rate_limit_lock = threading.Lock()
    client._api_pool = None
    client._network_healthy = True
    client._is_rate_limited = MagicMock(return_value=False)
    client._get_active_proxy = MagicMock(return_value=None)
    client._session_direct = MagicMock()

    with pytest.raises(RuntimeError, match="Proxy is required"):
        client._make_request(
            "GET",
            "/api/v5/trade/orders-pending?instType=SWAP",
            require_proxy=True,
        )

    client._session_direct.get.assert_not_called()
