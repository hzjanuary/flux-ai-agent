import base64
import os
import secrets
import sqlite3
from collections.abc import Iterator
from http.client import HTTPResponse
from http.server import HTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from flux.config import Settings
from flux.errors import Denied
from flux.memory import Store
from flux.operator import OPERATOR_FILENAME, init_operator
from flux.operator_web import _Handler, _OperatorServer, open_dashboard


def _auth(token: bytes) -> str:
    return "Basic " + base64.b64encode(b"operator:" + token.rstrip(b"\n")).decode("ascii")


class _MemoryConnection:
    def __init__(self, request: bytes):
        self.request = BytesIO(request)
        self.response = bytearray()

    def makefile(self, mode: str, buffering: int = -1) -> BytesIO:
        return self.request

    def sendall(self, data: bytes) -> None:
        self.response.extend(data)


def _request(
    server: _OperatorServer,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    path: str = "/",
) -> tuple[int, str, dict[str, str]]:
    # Feed the actual HTTP handler byte stream while retaining the suite's
    # prohibition on network sockets.
    request_headers = {"Host": server.authority, **(headers or {})}
    request = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{name}: {value}\r\n" for name, value in request_headers.items()
    )
    transport = _MemoryConnection((request + "\r\n").encode("ascii"))
    _Handler(transport, ("127.0.0.1", 0), server)
    response = HTTPResponse(_MemoryConnection(bytes(transport.response)))
    response.begin()
    return response.status, response.read().decode("utf-8"), dict(response.getheaders())


@pytest.fixture
def browser_server(tmp_path: Path) -> Iterator[tuple[_OperatorServer, Path]]:
    root = tmp_path / "private"
    settings = Settings(data_dir=str(root), owner_id=523_457_123)
    init_operator(settings)
    token = root / OPERATOR_FILENAME
    db = Store(root / "memory.sqlite3")
    db.append(523_457_123, "user", "disallowed private test content")
    db.close()
    server = object.__new__(_OperatorServer)
    server.settings = settings
    server.server_address = ("127.0.0.1", 48019)
    server.server_port = 48019
    server.realm = "FluxClaw local operator fixture"
    yield server, token


def test_listener_is_hard_bound_to_numeric_loopback_and_ephemeral_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(data_dir=str(tmp_path / "private"))
    init_operator(settings)
    binding = []

    def record_bind(self: HTTPServer, address: tuple[str, int], handler: object) -> None:
        binding.append(address)

    monkeypatch.setattr(HTTPServer, "__init__", record_bind)
    open_dashboard(settings, Path(settings.data_dir) / OPERATOR_FILENAME)
    assert binding == [("127.0.0.1", 0)]


def test_authenticated_loopback_dashboard_exposes_only_sanitized_counts(
    browser_server: tuple[_OperatorServer, Path],
) -> None:
    server, token = browser_server
    assert server.server_address[0] == "127.0.0.1"
    assert server.server_port > 0
    unauthorized, body, headers = _request(server)
    assert unauthorized == 401
    assert "Stored messages" not in body
    assert headers["WWW-Authenticate"].startswith("Basic ")
    auth = _auth(token.read_bytes())
    ready, body, headers = _request(server, {"Authorization": auth})
    assert ready == 200
    assert "<dt>Stored messages</dt><dd>1</dd>" in body
    assert "no-store" in headers["Cache-Control"]
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "Set-Cookie" not in headers and "Access-Control-Allow-Origin" not in headers
    for secret in (
        "disallowed private test content",
        "523457123",
        auth,
        token.read_text().strip(),
        str(token.parent),
    ):
        assert secret not in body
    assert "<script" not in body and "<form" not in body


def test_foreign_host_origin_and_cross_site_browser_requests_refused(
    browser_server: tuple[_OperatorServer, Path],
) -> None:
    server, token = browser_server
    auth = _auth(token.read_bytes())
    for extra in (
        {"Host": "localhost"},
        {"Host": f"127.0.0.1:{server.server_port + 1}"},
        {"Origin": "null"},
        {"Origin": "https://outside.invalid"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ):
        code, body, headers = _request(server, {"Authorization": auth, **extra})
        assert code == 403 and "Stored messages" not in body
        assert "WWW-Authenticate" not in headers
    code, _, _ = _request(
        server,
        {
            "Authorization": auth,
            "Origin": f"http://{server.authority}",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert code == 200


def test_no_mutation_route_and_local_token_removal_revokes_access(
    browser_server: tuple[_OperatorServer, Path],
) -> None:
    server, token = browser_server
    auth = _auth(token.read_bytes())
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        code, body, _ = _request(server, {"Authorization": auth}, method=method)
        assert code == 405 and "Stored messages" not in body
    assert _request(server, {"Authorization": auth}, path="/?token=example")[0] == 404
    token.unlink()
    code, body, _ = _request(server, {"Authorization": auth})
    assert code in (401, 503) and "Stored messages" not in body


def test_wrong_or_missing_local_credential_does_not_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(data_dir=str(tmp_path / "root"))
    init_operator(settings)
    bad = tmp_path / "wrong"
    bad.write_text(f"flux_operator_v1_{secrets.token_hex(32)}\n")
    os.chmod(bad, 0o600)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("HTTP server instantiated before local operator authenticated")

    monkeypatch.setattr(_OperatorServer, "__init__", unexpected)
    with pytest.raises(Denied, match="operator_authentication_failed"):
        open_dashboard(settings, bad)


def test_web_uses_a_safe_error_if_snapshot_sqlite_fails(
    browser_server: tuple[_OperatorServer, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, token = browser_server

    def failed(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("undisclosed database internal diagnostic")

    monkeypatch.setattr(sqlite3, "connect", failed)
    code, body, _ = _request(server, {"Authorization": _auth(token.read_bytes())})
    assert code == 503
    assert "internal diagnostic" not in body
