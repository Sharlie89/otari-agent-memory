"""Serves the protocol's reference provider over HTTP, so the gateway can connect it as another company's memory.

It is the in-memory provider the tests use (tests/unit/_memory_provider_reference.py), behind a plain HTTP
server. Each call it receives is printed, so the walk-through can show what reached the provider and what Otari
kept from it. Two extra routes, outside the protocol, let the walk-through look inside: GET /debug/items lists
what the provider stores, and POST /debug/reset empties it.

    uv run --project ../../.. python reference_server.py --port 8040
"""

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests" / "unit"))
from _memory_provider_reference import ReferenceProvider  # noqa: E402

PROVIDER = ReferenceProvider()
LOCK = Lock()


def _describe(path: str, body: dict) -> str:
    ctx = body.get("context") or {}
    who = f"ws={str(ctx.get('workspace_id', '-'))[:8]} member={str(ctx.get('member_id') or '-')[:8]}"
    detail = ""
    if "item" in body:
        item = body["item"]
        detail = f" [{item.get('scope')}/{item.get('kind')}] {item.get('text')!r}"
    elif "query" in body:
        detail = f" query={body['query']!r}"
    elif "turn" in body:
        detail = f" turn={str(body['turn'])[:80]!r}"
    elif "id" in body:
        detail = f" id={body['id']}"
    return f"{path:<20} {who}{detail}"


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: object | None, headers: dict[str, str] | None = None) -> None:
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve(self, method: str) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/debug/items" and method == "GET":
            with LOCK:
                items = [{k: v for k, v in item.items() if k in ("id", "text", "kind", "scope")} for item in PROVIDER.items.values()]
            return self._send(200, {"items": items})
        if self.path == "/debug/reset" and method == "POST":
            with LOCK:
                PROVIDER.items.clear()
                PROVIDER.keys.clear()
            print("-- reset", flush=True)
            return self._send(204, None)
        request = httpx.Request(method, f"http://provider{self.path}", headers=dict(self.headers), content=raw)
        with LOCK:
            response = PROVIDER(request)
        body = json.loads(raw) if raw else {}
        print(f"<- {method} {_describe(self.path, body)}  -> {response.status_code}", flush=True)
        content = response.content
        self.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in ("content-length", "transfer-encoding"):
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:  # noqa: N802
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def log_message(self, format: str, *args: object) -> None:  # the calls are printed above
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8040)
    args = parser.parse_args()
    print(f"reference memory provider on http://127.0.0.1:{args.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
