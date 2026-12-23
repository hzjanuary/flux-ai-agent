"""Explicit loopback-only adapter for the authenticated, read-only operator snapshot."""

import base64
import binascii
import html
import secrets
import sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socket import socket
from socketserver import TCPServer
from typing import cast

from flux.config import Settings
from flux.errors import Denied
from flux.operator import (
    OperatorAuthenticationError,
    Snapshot,
    authorize_local_operator,
    browser_snapshot,
)

_LOOPBACK = "127.0.0.1"
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}

_STYLE = """
:root{color-scheme:dark;--bg:#111827;--ink:#f3f7fc;--quiet:#b9c8de;--edge:#40526e}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:68rem;margin:0 auto;padding:2rem 1.25rem}
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:1rem;justify-content:space-between}
h1{font-size:clamp(1.6rem,5vw,2.6rem);line-height:1.1;margin:.6rem 0}
a{color:#95e9d5;font-weight:700} .label{color:var(--quiet)} .tag{color:#95e9d5;font-weight:700}
section{margin-top:1.65rem}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));gap:.7rem;margin:0}
dl div{background:#1b2940;border:1px solid var(--edge);border-radius:.65rem;padding:.8rem 1rem}
dd{font-size:1.35rem;font-weight:750;margin:0;overflow-wrap:anywhere}dt{color:var(--quiet)}
footer{color:var(--quiet);margin-top:1.5rem}
"""


def _cards(values: tuple[tuple[str, str | int], ...]) -> str:
    return (
        "<dl>"
        + "".join(
            f"<div><dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd></div>" for k, v in values
        )
        + "</dl>"
    )


def _render(report: Snapshot) -> bytes:
    config = _cards(
        (
            ("Telegram owner configured", "Yes" if report["telegram_owner_configured"] else "No"),
            ("Provider enabled", "Yes" if report["provider_enabled"] else "No"),
            ("Summaries enabled", "Yes" if report["summary_enabled"] else "No"),
            ("Web search enabled", "Yes" if report["web_enabled"] else "No"),
            ("Daily provider call limit", report["daily_call_limit"]),
        )
    )
    counts = report["counts"]
    stats = (
        _cards(
            (
                ("Stored messages", counts["stored_messages"]),
                ("Stored summaries", counts["stored_summaries"]),
                ("Updates processing", counts["claimed_updates"]),
                ("Updates marked done", counts["finished_updates"]),
                ("Unexpired pending approvals", counts["active_approvals"]),
                ("Completed tool receipts", counts["completed_receipts"]),
                (
                    f"Provider calls reserved ({report['utc_day']} UTC)",
                    counts["provider_calls_reserved_today"],
                ),
            )
        )
        if counts is not None
        else "<p>SQLite memory is not initialized. Activity counts are unavailable.</p>"
    )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>FluxClaw / Local operator</title>"
        f"<style>{_STYLE}</style><main>"
        '<header><h1>FluxClaw / Local operator</h1><a href="/">Refresh</a></header>'
        '<p class="tag">Loopback only · Read-only snapshot</p>'
        '<p class="label">No Telegram or model-provider traffic is generated here.</p>'
        f'<section aria-labelledby="cfg"><h2 id="cfg">Configuration</h2>{config}</section>'
        f'<section aria-labelledby="act"><h2 id="act">Stored activity</h2>{stats}</section>'
        "<footer>Counts do not verify delivery, live service readiness, or billed cost.</footer>"
        "</main></html>"
    ).encode()


class _OperatorServer(HTTPServer):
    def __init__(self, settings: Settings):
        self.settings = settings
        self.realm = "FluxClaw local operator " + secrets.token_hex(8)
        super().__init__((_LOOPBACK, 0), _Handler)

    def server_bind(self) -> None:
        # The standard HTTPServer hook performs getfqdn(); only the numeric
        # loopback socket is needed and there should be no DNS lookup.
        TCPServer.server_bind(self)
        self.server_name = _LOOPBACK
        self.server_port = self.server_address[1]

    @property
    def authority(self) -> str:
        return f"{_LOOPBACK}:{self.server_port}"

    def get_request(self) -> tuple[socket, tuple[str, int]]:
        connection, peer = super().get_request()
        connection.settimeout(3.0)
        return connection, peer

    def handle_error(self, request: object, client_address: object) -> None:
        # Client disconnects and malformed data must not produce tracebacks or raw values.
        return


class _Handler(BaseHTTPRequestHandler):
    server_version = "FluxClawOperator"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # no raw requests or credentials
        return

    @property
    def operator(self) -> _OperatorServer:
        return cast(_OperatorServer, self.server)

    def _respond(self, code: int, body: bytes, *, html_body: bool = False) -> None:
        self.send_response(code)
        for name, value in _SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html_body else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if code == 401:
            self.send_header("WWW-Authenticate", f'Basic realm="{self.operator.realm}"')
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._respond(code, b"Request refused.\n")

    def _trusted_request(self) -> bool:
        origin = self.headers.get_all("Origin", [])
        site = self.headers.get_all("Sec-Fetch-Site", [])
        return (
            self.headers.get_all("Host", []) == [self.operator.authority]
            and origin in ([], [f"http://{self.operator.authority}"])
            and site in ([], ["none"], ["same-origin"])
        )

    def _basic_token(self) -> bytes:
        credentials = self.headers.get_all("Authorization", [])
        if len(credentials) != 1 or len(credentials[0]) > 160:
            raise OperatorAuthenticationError("browser_operator_authentication_required")
        scheme, separator, value = credentials[0].partition(" ")
        if scheme.lower() != "basic" or not separator:
            raise OperatorAuthenticationError("browser_operator_authentication_required")
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise OperatorAuthenticationError("browser_operator_authentication_required") from exc
        username, split, token = decoded.partition(b":")
        if username != b"operator" or not split:
            raise OperatorAuthenticationError("browser_operator_authentication_required")
        return token + b"\n"

    def do_GET(self) -> None:
        if not self._trusted_request():
            self._respond(403, b"Local operator request refused.\n")
        elif self.path != "/":
            self._respond(404, b"Not found.\n")
        else:
            try:
                report = browser_snapshot(self.operator.settings, self._basic_token())
            except OperatorAuthenticationError:
                self._respond(401, b"Operator authentication is required.\n")
            except (Denied, OSError, sqlite3.Error):
                self._respond(503, b"Local snapshot unavailable.\n")
            else:
                self._respond(200, _render(report), html_body=True)

    def do_POST(self) -> None:
        self._respond(405, b"Only the read-only status page is available.\n")

    do_HEAD = do_POST
    do_OPTIONS = do_POST
    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def open_dashboard(settings: Settings, token_input_file: Path | None) -> _OperatorServer:
    authorize_local_operator(settings, token_input_file)
    return _OperatorServer(settings)


def serve_dashboard(settings: Settings, token_input_file: Path | None) -> None:
    with open_dashboard(settings, token_input_file) as server:
        print(f"Local operator dashboard: http://{server.authority}/", flush=True)
        print("Use username operator and the private token in the browser prompt.", flush=True)
        server.serve_forever()
