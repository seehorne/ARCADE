"""Strip request params that Claude 5 models reject before forwarding to the Anthropic API.

The agent-server image pins openhands-sdk 1.11.0, which sends temperature/top_p for any
model it doesn't recognize; claude-opus-5-5 returns 400 for those.
"""

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

STRIP_KEYS = ("temperature", "top_p", "top_k")
HOP_BY_HOP = {
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
}


def has_cache_control(obj):
    """A real breakpoint: a `cache_control` key with a value. The 1.11.0 agent-server image sends
    `"cache_control": null` on every tool_result block, which is not a breakpoint."""
    if isinstance(obj, dict):
        return obj.get("cache_control") is not None or any(has_cache_control(v) for v in obj.values())
    if isinstance(obj, list):
        return any(has_cache_control(v) for v in obj)
    return False


def drop_null_cache_control(obj):
    """Remove `"cache_control": null` keys; returns how many were removed."""
    n = 0
    if isinstance(obj, dict):
        if "cache_control" in obj and obj["cache_control"] is None:
            del obj["cache_control"]
            n += 1
        n += sum(drop_null_cache_control(v) for v in obj.values())
    elif isinstance(obj, list):
        n += sum(drop_null_cache_control(v) for v in obj)
    return n


def rewrite(body, args):
    changes = []
    for key in STRIP_KEYS:
        if key in body:
            body.pop(key)
            changes.append(f"-{key}")
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") in ("enabled", "disabled"):
        body.pop("thinking")
        changes.append("-thinking")
    if drop_null_cache_control(body):
        changes.append("-null_cache_control")
    if not args.no_cache and not has_cache_control(body):
        body["cache_control"] = {"type": "ephemeral"}
        changes.append("+cache_control")
    if args.effort and "effort" not in body.get("output_config", {}):
        body.setdefault("output_config", {})["effort"] = args.effort
        changes.append(f"+effort={args.effort}")
    return changes


def make_handler(args, client):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _forward(self, method):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            changes = []
            if method == "POST" and self.path.startswith("/v1/messages") and raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                if isinstance(body, dict):
                    changes = rewrite(body, args)
                    raw = json.dumps(body).encode()

            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
            req = client.build_request(method, args.upstream + self.path, headers=headers, content=raw)
            try:
                resp = client.send(req, stream=True)
            except httpx.HTTPError as e:
                self.send_error(502, f"upstream error: {e}")
                print(f"[proxy] {method} {self.path} -> 502 ({e})", file=sys.stderr, flush=True)
                return

            try:
                self.send_response(resp.status_code)
                for k, v in resp.headers.items():
                    if k.lower() not in HOP_BY_HOP and k.lower() != "content-encoding":
                        self.send_header(k, v)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in resp.iter_bytes():
                    if chunk:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                        self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            finally:
                resp.close()
            print(f"[proxy] {method} {self.path} -> {resp.status_code} {' '.join(changes)}",
                  file=sys.stderr, flush=True)

        def do_POST(self):
            self._forward("POST")

        def do_GET(self):
            self._forward("GET")

        def log_message(self, *a):
            pass

    return Handler


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--upstream", default="https://api.anthropic.com")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()
    args.upstream = args.upstream.rstrip("/")

    client = httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0))
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args, client))
    print(f"[proxy] listening on {args.host}:{args.port} -> {args.upstream}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
