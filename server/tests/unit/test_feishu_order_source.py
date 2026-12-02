import logging
import time
from datetime import datetime
from typing import Any

import httpx
import pytest

import app.adapters.order_source as order_source_module
from app.adapters.errors import ExternalAdapterUnavailable
from app.adapters.order_source import (
    AppCredentialFeishuOrderSource,
    FeishuOrderSourceConfig,
)

FIELD_TYPES = {
    "下单明细ID": 1005,
    "订单编号": 1,
    "商品名称": 3,
    "产品颜色&规格": 1,
    "工厂": 4,
    "下单数": 2,
    "跟单人员": 4,
    "下单时间": 5,
    "合同出货时间": 20,
    "采购子订单号-映射": 20,
    "采购子订单号-人工确认": 1,
    "采购单号": 20,
    "产品编码": 2,
    "一级分类": 20,
}
FIELD_IDS = {name: f"fld-{index}" for index, name in enumerate(FIELD_TYPES)}


def _http_source(monkeypatch: Any, handler: Any) -> AppCredentialFeishuOrderSource:
    client_type = httpx.Client
    monkeypatch.setattr(
        order_source_module.httpx, "Client",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    return AppCredentialFeishuOrderSource(FeishuOrderSourceConfig(
        app_id="test-app", app_secret="test-secret", app_token="test-base",
        table_id="test-table", view_id="test-view", field_ids=FIELD_IDS,
    ))


def test_middle_page_timeout_recovers_without_restarting_or_duplicating_rows(
    monkeypatch: Any,
) -> None:
    tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if request.url.path.endswith("/fields"):
            return httpx.Response(200, json=_Client().get("/fields").json())
        token = request.url.params.get("page_token")
        tokens.append(token)
        if tokens == [None, "next-page"]:
            raise httpx.ReadTimeout("temporary upstream delay", request=request)
        return httpx.Response(200, json={"code": 0, "data": {
            "items": [{"record_id": "rec-second" if token else "rec-first", "fields": {},
                       "last_modified_time": 1788486123000}],
            "has_more": token is None, "page_token": "next-page" if token is None else None,
        }})

    source = _http_source(monkeypatch, handler)
    rows = [row for page in source.read_pages(include_purchase=False) for row in page]

    assert [row.record_id for row in rows] == ["rec-first", "rec-second"]
    assert tokens == [None, "next-page", "next-page"]


@pytest.mark.parametrize("status,code", [
    (429, None), (500, None), (502, None), (503, None), (504, None),
    (200, 1254290), (200, 1255040), (200, 1255001), (200, 99991400), (400, 99991400),
    (200, 1254607), (400, 1254607),
])
def test_temporary_upstream_rejection_recovers(monkeypatch: Any, status: int, code: int | None
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if request.url.path.endswith("/fields"):
            return httpx.Response(200, json=_Client().get("/fields").json())
        attempts += 1
        if attempts == 1:
            return httpx.Response(status, json={"code": code, "msg": "temporary"})
        return httpx.Response(200, json=_Client().get("/records").json())

    rows = [row for page in _http_source(monkeypatch, handler).read_pages() for row in page]

    assert [row.order_no for row in rows] == ["E100"]


def test_authentication_and_known_record_reads_recover_temporary_failures(monkeypatch: Any
) -> None:
    counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        stage = "auth" if request.method == "POST" else request.url.path.rsplit("/", 1)[-1]
        counts[stage] = counts.get(stage, 0) + 1
        if counts[stage] == 1:
            return httpx.Response(503, text="temporary")
        if stage == "auth":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if stage == "fields":
            return httpx.Response(200, json=_Client().get("/fields").json())
        return httpx.Response(200, json={"code": 0, "data": {"record": {
            "record_id": stage, "last_modified_time": 1788486123000, "fields": {},
        }}})

    rows = _http_source(monkeypatch, handler).read_records(["rec-test"])

    assert [row.record_id for row in rows] == ["rec-test"]


def test_rate_limit_waits_for_retry_after(monkeypatch: Any) -> None:
    attempts = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if request.url.path.endswith("/fields"):
            return httpx.Response(200, json=_Client().get("/fields").json())
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json=_Client().get("/records").json())

    source = _http_source(monkeypatch, handler)
    monkeypatch.setattr(time, "sleep", delays.append)
    assert list(source.read_pages())[0][0].order_no == "E100"
    assert delays == [7]


@pytest.mark.parametrize("status,code", [
    (403, 1254302), (400, 1254009), (200, 1254043), (403, 1254607),
])
def test_permanent_failures_stop_without_retry(monkeypatch: Any, status: int, code: int
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if request.url.path.endswith("/fields"):
            return httpx.Response(200, json=_Client().get("/fields").json())
        attempts += 1
        return httpx.Response(status, json={"code": code})

    with pytest.raises(ExternalAdapterUnavailable):
        list(_http_source(monkeypatch, handler).read_pages())
    assert attempts == 1


def test_exhausted_page_failure_is_bounded_and_logged_without_secrets(
    monkeypatch: Any, caplog: Any,
) -> None:
    # Alembic fileConfig in preceding integration tests disables existing loggers.
    # Own this logging seam explicitly, and let monkeypatch restore its prior state.
    logger = logging.getLogger("app.adapters.feishu_read")
    monkeypatch.setattr(logger, "disabled", False)
    caplog.set_level(logging.WARNING, logger=logger.name)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if request.url.path.endswith("/fields"):
            return httpx.Response(200, json=_Client().get("/fields").json())
        attempts += 1
        return httpx.Response(200, json={"code": 1254290, "msg": "test-secret test-token"})

    with pytest.raises(ExternalAdapterUnavailable):
        list(_http_source(monkeypatch, handler).read_pages())

    assert attempts == 3
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "app.adapters.feishu_read"
    )
    assert "records" in logs and "1254290" in logs and "3" in logs
    assert all(
        value not in logs for value in ("test-secret", "test-token", "test-base", "test-table")
    )


@pytest.mark.parametrize("retry_after", ["120", "Wed, 01 Jan 2031 00:00:00 GMT"])
def test_retry_after_beyond_bounded_wait_stops_instead_of_retrying_early(
    monkeypatch: Any, retry_after: str,
) -> None:
    attempts = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-token"})
        if request.url.path.endswith("/fields"):
            return httpx.Response(200, json=_Client().get("/fields").json())
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": retry_after})

    source = _http_source(monkeypatch, handler)
    monkeypatch.setattr(time, "sleep", delays.append)
    with pytest.raises(ExternalAdapterUnavailable):
        list(source.read_pages())
    assert attempts == 1
    assert delays == []


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _Client:
    requests: list[tuple[str, dict[str, object]]]

    def __init__(self) -> None:
        self.requests = []

    def __enter__(self) -> "_Client":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def post(self, _path: str, **_kwargs: object) -> _Response:
        return _Response({"code": 0, "tenant_access_token": "test-token"})

    def get(self, path: str, **_kwargs: object) -> _Response:
        self.requests.append((path, _kwargs))
        if path.endswith("/fields"):
            return _Response(
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "field_id": FIELD_IDS[name],
                                "field_name": name,
                                "type": field_type,
                            }
                            for name, field_type in FIELD_TYPES.items()
                        ]
                        + [
                            {
                                "field_id": "fld-modified",
                                "field_name": "更新时间",
                                "type": 1002,
                            }
                        ]
                    },
                }
            )
        return _Response(
            {
                "code": 0,
                "data": {
                    "items": [
                        {
                            "record_id": "rec-test",
                            "last_modified_time": 1788486123000,
                            "fields": {
                                "订单编号": "E100",
                                "商品名称": "儿童防晒帽",
                            },
                        }
                    ],
                    "has_more": False,
                },
            }
        )


def test_feishu_order_source_accepts_single_select_product_name(monkeypatch: Any) -> None:
    client = _Client()
    monkeypatch.setattr(order_source_module.httpx, "Client", lambda **_kwargs: client)
    source = AppCredentialFeishuOrderSource(
        FeishuOrderSourceConfig(
            app_id="test-app",
            app_secret="test-secret",
            app_token="test-base",
            table_id="test-table",
            view_id="test-view",
            field_ids=FIELD_IDS,
            incremental_table_scope_confirmed=True,
        )
    )

    pages = list(source.read_pages())

    assert pages[0][0].order_no == "E100"
    assert pages[0][0].product_name == "儿童防晒帽"
    assert pages[0][0].source_modified_at == datetime(2026, 9, 4, 1, 42, 3)
    record_request = next(item for item in client.requests if item[0].endswith("/records"))
    assert record_request[1]["params"] == {
        "view_id": "test-view",
        "page_size": 500,
        "automatic_fields": "true",
    }


def test_feishu_order_source_rejects_incremental_table_read_without_scope_confirmation(
    monkeypatch: Any,
) -> None:
    client = _Client()
    monkeypatch.setattr(order_source_module.httpx, "Client", lambda **_kwargs: client)
    source = AppCredentialFeishuOrderSource(
        FeishuOrderSourceConfig(
            app_id="test-app",
            app_secret="test-secret",
            app_token="test-base",
            table_id="test-table",
            view_id="test-view",
            field_ids=FIELD_IDS,
        )
    )

    try:
        list(source.read_pages(modified_since=datetime(2026, 9, 4, 1, 0)))
    except Exception as error:
        assert str(error) == "feishu_order_incremental_scope_not_confirmed"
    else:
        raise AssertionError("incremental table reads require an explicit scope confirmation")


def test_feishu_order_source_uses_safe_modified_day_overlap(monkeypatch: Any) -> None:
    client = _Client()
    monkeypatch.setattr(order_source_module.httpx, "Client", lambda **_kwargs: client)
    source = AppCredentialFeishuOrderSource(
        FeishuOrderSourceConfig(
            app_id="test-app",
            app_secret="test-secret",
            app_token="test-base",
            table_id="test-table",
            view_id="test-view",
            field_ids=FIELD_IDS,
            incremental_table_scope_confirmed=True,
        )
    )

    list(source.read_pages(modified_since=datetime(2026, 9, 4, 1, 30)))

    record_request = next(item for item in client.requests if item[0].endswith("/records"))
    assert record_request[1]["params"] == {
        "filter": 'CurrentValue.[更新时间] >= TODATE("2026-09-04")',
        "page_size": 500,
        "automatic_fields": "true",
    }


@pytest.mark.parametrize(
    "value, expected",
    [
        ({"type": 5, "value": [1798646400000]}, "2026-12-31"),
        ([{"text": "2026-12-31 00:00"}], "2026-12-31"),
        ("2026-12-30T16:00:00Z", "2026-12-31"),
        ({"value": ["2026-09-01", "2026-09-04"]}, None),
        ("2026-09-01、2026-09-04", None),
        ("2026-09-01,2026-09-04", None),
        (None, None),
        (True, None),
        ("invalid", None),
    ],
)
def test_source_reads_contract_formula_without_plan_date(
    monkeypatch: Any, value: Any, expected: str | None
) -> None:
    from datetime import date

    client = _Client()
    original_get = client.get

    def get(path: str, **kwargs: object) -> _Response:
        response = original_get(path, **kwargs)
        if path.endswith("/records"):
            response.json()["data"]["items"][0]["fields"].update(
                {
                    "合同出货时间": value,
                    "生产计划出货时间（提前或者推迟 的时间）": None,
                }
            )
        return response

    client.get = get
    monkeypatch.setattr(order_source_module.httpx, "Client", lambda **_kwargs: client)
    source = AppCredentialFeishuOrderSource(
        FeishuOrderSourceConfig(
            app_id="test",
            app_secret="test",
            app_token="test",
            table_id="test",
            view_id="test",
            field_ids=FIELD_IDS,
        )
    )
    row = list(source.read_pages())[0][0]
    assert row.contract_ship_date == (date.fromisoformat(expected) if expected else None)
    assert "合同出货时间" in row.raw_fields


@pytest.mark.parametrize(
    "raw", [None, "", "错误", "1.5", True, "Infinity", "NaN", "2147483648", ["1", "2"]]
)
def test_old_feishu_shipment_quantities_are_ignored(raw: object) -> None:
    row = AppCredentialFeishuOrderSource._parse_record(
        {
            "record_id": "raw-quantity",
            "last_modified_time": 1788486123000,
            "fields": {"订单编号": "RAW", "下单数": raw, "出货总数": raw, "未出数量": raw},
        }
    )
    assert row.order_quantity is None
    assert row.shipped_quantity is None
    assert row.pending_quantity is None
    assert "出货总数" not in row.raw_fields


@pytest.mark.parametrize("raw", [True, "invalid", "Infinity", 10**30])
def test_invalid_order_date_does_not_abort_source_read(raw: object) -> None:
    row = AppCredentialFeishuOrderSource._parse_record(
        {
            "record_id": "raw-date",
            "last_modified_time": 1788486123000,
            "fields": {"订单编号": "RAW", "下单时间": raw},
        }
    )
    assert row.order_date is None
    assert row.raw_fields["下单时间"] == raw


def test_known_record_read_uses_only_requested_ids(monkeypatch: Any) -> None:
    client = _Client()
    original_get = client.get

    def get(path: str, **kwargs: object) -> _Response:
        if path.endswith("/fields"):
            return original_get(path, **kwargs)
        client.requests.append((path, kwargs))
        return _Response(
            {
                "code": 0,
                "data": {
                    "record": {
                        "record_id": path.rsplit("/", 1)[-1],
                        "last_modified_time": 1788486123000,
                        "fields": {"订单编号": "89#", "合同出货时间": "2026-12-31"},
                    }
                },
            }
        )

    client.get = get
    monkeypatch.setattr(order_source_module.httpx, "Client", lambda **_kwargs: client)
    source = AppCredentialFeishuOrderSource(
        FeishuOrderSourceConfig(
            app_id="app",
            app_secret="fake",
            app_token="base",
            table_id="table",
            view_id="view",
            field_ids=FIELD_IDS,
        )
    )
    rows = source.read_records(["rec89", "rec90"])
    assert [r.record_id for r in rows] == ["rec89", "rec90"]
    assert all(path.endswith(("/fields", "/rec89", "/rec90")) for path, _ in client.requests)
    assert client.requests[-1][1]["params"] == {"automatic_fields": "true"}
