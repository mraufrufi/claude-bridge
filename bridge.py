#!/usr/bin/env python3
"""claude-bridge: Anthropic-style /v1/messages on your own machine, answered
by Claude Code with your Claude subscription. For testing your own
applications locally; not a service for other people and not a product.

    python3 bridge.py [--port 8787] [--parallel 2]

Point an application at it as if it were the Anthropic API:

    ANTHROPIC_BASE_URL=http://127.0.0.1:8787  ANTHROPIC_API_KEY=<the bridge token>

The token is created on first start in ~/.config/claude-bridge/token and
printed at start. The web page at http://127.0.0.1:8787/ sends prompts and
shows every call; open it with the token after `#`, as printed at start.

Supported: text messages (several turns are given to Claude as a transcript),
`system`, `stream`, `stop_sequences`, `output_config.effort`, and
`output_config.format` (JSON schema). Refused with a 400: tools, images,
documents, and assistant prefill. Not enforced: `max_tokens`. Ignored:
sampling settings, caching, metadata. Each response says what was ignored in
the header `x-bridge-ignored`.

Standard library only.
"""

import argparse
import collections
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLAUDE = os.environ.get("CLAUDE_BRIDGE_CLAUDE", "claude")
MODELS = [("claude-opus-5-5", "Claude Opus 5.5"), ("claude-sonnet-5-5", "Claude Sonnet 5.5"), ("claude-haiku-5-5", "Claude Haiku 5.5")]
# The API's default effort for each model, used when a request sets none
# (Claude Code's own default differs).
DEFAULT_EFFORT = {"claude-opus-5-5": "medium", "claude-haiku-5-5": "medium", "claude-sonnet-5-5": "high"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
IGNORED = ("temperature", "top_p", "top_k", "metadata", "cache_control", "service_tier", "thinking", "speed",
           "inference_geo", "container", "context_management", "mcp_servers", "fallbacks", "betas", "tool_choice")
KNOWN = {"model", "max_tokens", "messages", "system", "stream", "stop_sequences", "output_config", "tools", *IGNORED}


class Refused(Exception):
    """A request the bridge answers with an API-shaped error."""

    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message


def error_body(kind: str, message: str) -> dict:
    return {"type": "error", "error": {"type": kind, "message": message}}


# ---------------------------------------------------------------------------
# Turning a Messages request into one Claude Code call
# ---------------------------------------------------------------------------

def text_of(content, where: str) -> str:
    """The text of a message's content; other block types are refused."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise Refused(400, "invalid_request_error", f"{where}: content must be a string or a list of blocks")
    parts = []
    for block in content:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text":
            parts.append(block.get("text", ""))
        elif kind in ("thinking", "redacted_thinking"):
            continue  # opaque blocks sent back from an earlier reply: nothing to pass on
        else:
            raise Refused(400, "invalid_request_error", f"{where}: content blocks of type {kind!r} are not supported by claude-bridge (text only)")
    return "\n".join(parts)


def plan(body: dict) -> dict:
    """Check a request and turn it into the arguments of one Claude Code call."""
    if not isinstance(body, dict):
        raise Refused(400, "invalid_request_error", "the request body must be a JSON object")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise Refused(400, "invalid_request_error", "model: a model id is required")
    if not isinstance(body.get("max_tokens"), int) or body["max_tokens"] < 1:
        raise Refused(400, "invalid_request_error", "max_tokens: a positive integer is required")
    if body.get("tools"):
        raise Refused(400, "invalid_request_error", "tools are not supported by claude-bridge: Claude Code cannot return the API's tool_use blocks faithfully")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise Refused(400, "invalid_request_error", "messages: at least one message is required")
    turns = []
    for i, m in enumerate(messages):
        role = m.get("role") if isinstance(m, dict) else None
        if role not in ("user", "assistant", "system"):
            raise Refused(400, "invalid_request_error", f"messages.{i}.role: must be user, assistant, or system")
        turns.append((role, text_of(m.get("content", ""), f"messages.{i}")))
    if turns[0][0] != "user":
        raise Refused(400, "invalid_request_error", "messages.0: the first message must be from the user")
    if turns[-1][0] == "assistant":
        raise Refused(400, "invalid_request_error", "assistant prefill is not supported: the last message must be from the user")
    system = body.get("system", "")
    if isinstance(system, list):
        system = text_of(system, "system")
    elif not isinstance(system, str):
        raise Refused(400, "invalid_request_error", "system: must be a string or a list of text blocks")
    stops = body.get("stop_sequences") or []
    if not isinstance(stops, list) or not all(isinstance(s, str) and s for s in stops):
        raise Refused(400, "invalid_request_error", "stop_sequences: must be a list of non-empty strings")
    config = body.get("output_config") or {}
    effort = config.get("effort", DEFAULT_EFFORT.get(model))
    if effort is not None and effort not in EFFORTS:
        raise Refused(400, "invalid_request_error", f"output_config.effort: must be one of {', '.join(EFFORTS)}")
    schema = None
    fmt = config.get("format")
    if fmt:
        if fmt.get("type") != "json_schema" or not isinstance(fmt.get("schema"), dict):
            raise Refused(400, "invalid_request_error", "output_config.format: only {type: json_schema, schema: {...}} is supported")
        schema = fmt["schema"]
    ignored = sorted(k for k in body if k in IGNORED or k not in KNOWN)
    notes = ["max_tokens not enforced"]
    if len(turns) > 1:
        notes.append("earlier turns sent as a transcript")
    return {"model": model, "system": system, "prompt": prompt_of(turns), "stream": bool(body.get("stream")),
            "stops": stops, "effort": effort, "schema": schema, "ignored": ignored, "notes": notes,
            "max_tokens": body["max_tokens"]}


def prompt_of(turns: list[tuple[str, str]]) -> str:
    """One message is sent as it is; a conversation as a transcript."""
    if len(turns) == 1:
        return turns[0][1]
    lines = ["The conversation so far, oldest first:", ""]
    for role, text in turns:
        lines += [f"<{role}>", text, f"</{role}>", ""]
    lines.append("Reply as the assistant to the last user message. Write only the reply.")
    return "\n".join(lines)


def command(p: dict) -> list[str]:
    args = [CLAUDE, "-p", "--safe-mode", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--tools", "", "--strict-mcp-config", "--no-session-persistence", "--permission-mode", "dontAsk",
            "--model", p["model"], "--system-prompt", p["system"]]
    if p["effort"]:
        args += ["--effort", p["effort"]]
    if p["schema"]:
        args += ["--json-schema", json.dumps(p["schema"])]
    return args


def environment() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")}
    # Only the model asked for sees the prompt: no side calls to a smaller model.
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


# ---------------------------------------------------------------------------
# Stop sequences over a stream of text
# ---------------------------------------------------------------------------

class Stopper:
    """Passes text on, holding back what could be the start of a stop sequence."""

    def __init__(self, stops: list[str]):
        self.stops, self.hold = stops, max((len(s) for s in stops), default=1) - 1
        self.seen, self.sent, self.hit = "", 0, None

    def feed(self, text: str) -> str:
        if self.hit is not None:
            return ""
        self.seen += text
        cuts = [(self.seen.find(s), s) for s in self.stops if s in self.seen]
        if cuts:
            at, self.hit = min(cuts)
            out, self.sent = self.seen[self.sent:at], at
            return out
        safe = max(self.sent, len(self.seen) - self.hold)
        out, self.sent = self.seen[self.sent:safe], safe
        return out

    def flush(self) -> str:
        if self.hit is not None:
            return ""
        out, self.sent = self.seen[self.sent:], len(self.seen)
        return out


# ---------------------------------------------------------------------------
# Running Claude Code and building the reply
# ---------------------------------------------------------------------------

class Call:
    """One Claude Code process: yields API stream events, then knows the result."""

    def __init__(self, p: dict, timeout: float):
        self.p, self.timeout = p, timeout
        self.result: dict | None = None
        self.rate_limit: dict | None = None

    def events(self):
        with tempfile.TemporaryDirectory() as empty:
            proc = subprocess.Popen(command(self.p), cwd=empty, env=environment(), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            timer = threading.Timer(self.timeout, proc.kill)
            timer.start()
            try:
                proc.stdin.write(self.p["prompt"])
                proc.stdin.close()
                for line in proc.stdout:
                    try:
                        o = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if o.get("type") == "stream_event":
                        yield o["event"]
                    elif o.get("type") == "rate_limit_event":
                        self.rate_limit = o.get("rate_limit_info")
                    elif o.get("type") == "result":
                        self.result = o
                proc.wait()
                if self.result is None:
                    err = proc.stderr.read()[-400:].strip()
                    raise Refused(504 if not timer.is_alive() else 500, "api_error",
                                  f"Claude Code gave no result ({'timed out' if not timer.is_alive() else err or 'no output'})")
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for pipe in (proc.stdout, proc.stderr):
                    pipe.close()

    def refusal(self) -> dict | None:
        """The model's safeguards declined: the API answers 200 with stop_reason "refusal"."""
        r = self.result or {}
        if r.get("stop_reason") != "refusal":
            return None
        text = str(r.get("result") or "")
        m = re.search(r"Details: `\[(\w+)\]`", text)
        return {"type": "refusal", "category": m.group(1) if m else None, "explanation": text.split("\n")[0][:300] or None}

    def check(self):
        """Raise for a failed call, or one answered by another model. A refusal is not a failure."""
        r = self.result or {}
        if self.refusal():
            return
        if r.get("is_error") or r.get("subtype") != "success":
            text = str(r.get("result") or r.get("subtype") or "unknown error")
            limited = any(w in text.lower() for w in ("limit", "quota", "rate"))
            raise Refused(429 if limited else 500, "rate_limit_error" if limited else "api_error", f"Claude Code: {text[:300]}")
        used = set(r.get("modelUsage") or {})
        if used and used != {self.p["model"]}:
            raise Refused(500, "api_error", f"Claude Code called {sorted(used)}, not only {self.p['model']}")


def refused_message(call: Call, events: list) -> dict:
    """A refusal before any output: an empty assistant message, as the API returns it."""
    start = next((e["message"] for e in events if e.get("type") == "message_start"), None)
    msg = dict(start) if start else {"id": "msg_bridge_" + secrets.token_hex(12), "type": "message", "role": "assistant",
                                     "model": call.p["model"], "content": [], "usage": {"input_tokens": 0, "output_tokens": 0}}
    msg.update(content=[], stop_reason="refusal", stop_sequence=None, stop_details=call.refusal())
    return msg


def assemble(events, p: dict) -> dict:
    """A whole Message from stream events, as the API returns without `stream`."""
    msg, blocks, stopper = None, {}, Stopper(p["stops"])
    for e in events:
        t = e.get("type")
        if t == "message_start":
            msg = dict(e["message"])
        elif t == "content_block_start":
            blocks[e["index"]] = dict(e["content_block"])
        elif t == "content_block_delta":
            d, b = e["delta"], blocks.setdefault(e["index"], {"type": "text", "text": ""})
            if d.get("type") == "text_delta":
                b["text"] = b.get("text", "") + stopper.feed(d["text"])
            elif d.get("type") == "thinking_delta":
                b["thinking"] = b.get("thinking", "") + d["thinking"]
            elif d.get("type") == "signature_delta":
                b["signature"] = d["signature"]
        elif t == "content_block_stop" and blocks.get(e["index"], {}).get("type") == "text":
            blocks[e["index"]]["text"] += stopper.flush() if stopper.hit is None else ""
        elif t == "message_delta" and msg is not None:
            msg.update({k: v for k, v in e["delta"].items() if v is not None or k in ("stop_reason", "stop_sequence")})
            msg["usage"] = {**msg.get("usage", {}), **e.get("usage", {})}
    if msg is None:
        raise Refused(500, "api_error", "Claude Code returned no message")
    msg["content"] = [blocks[i] for i in sorted(blocks)]
    if stopper.hit is not None:
        msg["stop_reason"], msg["stop_sequence"] = "stop_sequence", stopper.hit
    return msg


def structured(call: Call, msg: dict) -> dict:
    """With a JSON schema, the reply is the structured output, as one text block."""
    value = (call.result or {}).get("structured_output")
    if value is None:
        raise Refused(500, "api_error", "Claude Code returned no structured output for the schema")
    msg["content"] = [b for b in msg["content"] if b.get("type") == "thinking"] + [{"type": "text", "text": json.dumps(value)}]
    msg["stop_reason"] = "end_turn"
    return msg


def synthesized(msg: dict):
    """Stream events for a reply already complete (structured output)."""
    start = {**msg, "content": [], "stop_reason": None, "stop_sequence": None}
    yield {"type": "message_start", "message": start}
    for i, b in enumerate(msg["content"]):
        if b["type"] == "text":
            yield {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}
            yield {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b["text"]}}
        else:
            yield {"type": "content_block_start", "index": i, "content_block": b}
        yield {"type": "content_block_stop", "index": i}
    yield {"type": "message_delta", "delta": {"stop_reason": msg["stop_reason"], "stop_sequence": msg.get("stop_sequence"),
                                              "stop_details": msg.get("stop_details")},
           "usage": {"output_tokens": msg.get("usage", {}).get("output_tokens", 0)}}
    yield {"type": "message_stop"}


def stop_filtered(events, p: dict):
    """Forward stream events, cutting the text at the first stop sequence."""
    stopper = Stopper(p["stops"])
    for e in events:
        t = e.get("type")
        if t == "content_block_delta" and e["delta"].get("type") == "text_delta":
            if stopper.hit is not None:
                continue
            text = stopper.feed(e["delta"]["text"])
            if text:
                yield {**e, "delta": {**e["delta"], "text": text}}
        elif t == "content_block_stop" and stopper.hit is None and stopper.hold:
            rest = stopper.flush()
            if rest:
                yield {"type": "content_block_delta", "index": e["index"], "delta": {"type": "text_delta", "text": rest}}
            yield e
        elif t == "message_delta" and stopper.hit is not None:
            yield {**e, "delta": {**e["delta"], "stop_reason": "stop_sequence", "stop_sequence": stopper.hit}}
        else:
            yield e


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------

class Bridge:
    def __init__(self, token: str, parallel: int, timeout: float):
        self.token, self.timeout = token, timeout
        self.slots = threading.BoundedSemaphore(parallel)
        self.parallel = parallel
        self.log = collections.deque(maxlen=200)
        self.lock = threading.Lock()
        self.rate_limit: dict | None = None
        self.waiting = 0
        self.running = 0
        self.started = time.time()

    def record(self, entry: dict):
        with self.lock:
            self.log.appendleft(entry)


class Handler(BaseHTTPRequestHandler):
    bridge: Bridge
    server_version = "claude-bridge/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # one short line per request
        sys.stderr.write(f"{time.strftime('%H:%M:%S')} {self.command} {self.path} {args[1] if len(args) > 1 else ''}\n")

    # --- helpers ---------------------------------------------------------
    def send_json(self, status: int, body: dict, headers: dict | None = None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, r: Refused, headers: dict | None = None):
        self.send_json(r.status, error_body(r.kind, r.message), headers)

    def local_host(self) -> bool:
        """Only requests addressed to this machine by name: no DNS rebinding."""
        host = (self.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost", "::1")

    def authorized(self) -> bool:
        key = self.headers.get("x-api-key") or (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        return bool(key) and secrets.compare_digest(key, self.bridge.token)

    def guard(self) -> bool:
        if not self.local_host():
            self.refuse(Refused(403, "permission_error", "requests must be addressed to 127.0.0.1 or localhost"))
            return False
        if not self.authorized():
            self.refuse(Refused(401, "authentication_error", "invalid x-api-key: use the bridge token (~/.config/claude-bridge/token)"))
            return False
        return True

    # --- routes ----------------------------------------------------------
    def do_OPTIONS(self):  # no cross-origin access
        self.send_json(405, error_body("invalid_request_error", "cross-origin requests are not allowed"))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            if not self.local_host():
                return self.refuse(Refused(403, "permission_error", "requests must be addressed to 127.0.0.1 or localhost"))
            # The page holds no secret: it takes the token from the address after `#`.
            data = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "no-store")
            self.send_header("x-frame-options", "DENY")
            self.end_headers()
            self.wfile.write(data)
            return
        if not self.guard():
            return
        if path == "/v1/models":
            data = [{"type": "model", "id": i, "display_name": n, "created_at": "1970-01-01T00:00:00Z"} for i, n in MODELS]
            return self.send_json(200, {"data": data, "has_more": False, "first_id": data[0]["id"], "last_id": data[-1]["id"]})
        if path.startswith("/v1/models/"):
            mid = path.rsplit("/", 1)[1]
            for i, n in MODELS:
                if i == mid:
                    return self.send_json(200, {"type": "model", "id": i, "display_name": n, "created_at": "1970-01-01T00:00:00Z"})
            return self.refuse(Refused(404, "not_found_error", f"model: {mid}"))
        if path == "/bridge/status":
            b = self.bridge
            return self.send_json(200, {"parallel": b.parallel, "running": b.running, "waiting": b.waiting,
                                        "rate_limit": b.rate_limit, "since": b.started, "calls": len(b.log)})
        if path == "/bridge/log":
            with self.bridge.lock:
                return self.send_json(200, {"calls": list(self.bridge.log)})
        self.refuse(Refused(404, "not_found_error", f"{path} is not served by claude-bridge"))

    def do_POST(self):
        path = self.path.split("?")[0]
        self.streaming = False  # one handler may serve several requests on a connection
        if not self.guard():
            return
        if path != "/v1/messages":
            return self.refuse(Refused(404, "not_found_error", f"{path} is not served by claude-bridge"))
        if not (self.headers.get("content-type") or "").startswith("application/json"):
            return self.refuse(Refused(400, "invalid_request_error", "content-type must be application/json"))
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"null")
            p = plan(body)
        except json.JSONDecodeError:
            return self.refuse(Refused(400, "invalid_request_error", "the request body is not valid JSON"))
        except Refused as r:
            return self.refuse(r)
        self.answer(p)

    def answer(self, p: dict):
        b = self.bridge
        rid = "req_bridge_" + secrets.token_hex(12)
        headers = {"request-id": rid, "x-bridge-ignored": ",".join(p["ignored"]) or "none", "x-bridge-notes": "; ".join(p["notes"])}
        entry = {"id": rid, "at": time.time(), "model": p["model"], "stream": p["stream"], "prompt": p["prompt"][:300],
                 "system": p["system"][:120], "status": "waiting", "seconds": None, "reply": "", "usage": None}
        b.record(entry)
        with b.lock:
            b.waiting += 1
        b.slots.acquire()
        with b.lock:
            b.waiting -= 1
            b.running += 1
        entry["status"] = "running"
        started = time.time()
        call = Call(p, b.timeout)
        try:
            if p["stream"] and not p["schema"]:
                self.stream(call, p, headers, entry)
            else:
                events = list(call.events())
                call.check()  # a usage limit is a 429, not a missing message
                has_text = any(e.get("type") == "content_block_delta" for e in events)
                msg = refused_message(call, events) if call.refusal() and not has_text else assemble(events, p)
                if call.refusal():
                    msg.update(stop_reason="refusal", stop_details=call.refusal())
                if p["schema"] and not call.refusal():
                    msg = structured(call, msg)
                if p["stream"]:
                    self.send_events(synthesized(msg), headers)
                else:
                    self.send_json(200, msg, headers)
                entry.update(status="refusal" if msg.get("stop_reason") == "refusal" else "ok",
                             reply=text(msg)[:300] or str(msg.get("stop_details") or ""), usage=msg.get("usage"))
        except Refused as r:
            entry.update(status=f"error {r.status}", reply=r.message)
            if not getattr(self, "streaming", False):
                self.refuse(r, headers)
            else:
                self.sse({"type": "error", "error": {"type": r.kind, "message": r.message}})
                self.end_stream()
        except (BrokenPipeError, ConnectionResetError):
            entry.update(status="client left")
        finally:
            entry["seconds"] = round(time.time() - started, 1)
            if call.rate_limit:
                b.rate_limit = call.rate_limit
            with b.lock:
                b.running -= 1
            b.slots.release()

    # --- server-sent events ----------------------------------------------
    def begin_stream(self, headers: dict):
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("transfer-encoding", "chunked")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.streaming = True

    def sse(self, event: dict):
        data = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def end_stream(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def send_events(self, events, headers: dict):
        self.begin_stream(headers)
        for e in events:
            self.sse(e)
        self.end_stream()

    def stream(self, call: Call, p: dict, headers: dict, entry: dict):
        """Forward the stream as it comes; the first event is held until it is known."""
        events = stop_filtered(call.events(), p)
        reply, usage = [], {}
        for e in events:
            if not getattr(self, "streaming", False):
                self.begin_stream(headers)
            if e.get("type") == "content_block_delta" and e["delta"].get("type") == "text_delta":
                reply.append(e["delta"]["text"])
            if e.get("type") == "message_start":
                usage = dict(e["message"].get("usage", {}))
            if e.get("type") == "message_delta":
                usage.update(e.get("usage", {}))
            self.sse(e)
        call.check()  # a failure before any event becomes a normal error response
        if not getattr(self, "streaming", False) and call.refusal():
            msg = refused_message(call, [])
            self.send_events(synthesized(msg), headers)
            entry.update(status="refusal", reply=str(msg["stop_details"]), usage=msg["usage"])
            return
        if not getattr(self, "streaming", False):
            raise Refused(500, "api_error", "Claude Code returned no events")
        self.end_stream()
        entry.update(status="ok", reply="".join(reply)[:300], usage=usage)


def text(msg: dict) -> str:
    return "".join(b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text")


def token_file() -> Path:
    return Path(os.environ.get("CLAUDE_BRIDGE_TOKEN_FILE", Path.home() / ".config" / "claude-bridge" / "token"))


def load_token() -> str:
    path = token_file()
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    token = "cbr-" + secrets.token_urlsafe(24)
    path.touch(mode=0o600)
    path.write_text(token + "\n")
    return token


def serve(port: int, parallel: int, timeout: float, token: str | None = None, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    bridge = Bridge(token or load_token(), parallel, timeout)
    handler = type("BoundHandler", (Handler,), {"bridge": bridge})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    server.bridge = bridge
    return server


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "0.0.0.0"],
                    help="0.0.0.0 only inside a container whose port is published on 127.0.0.1")
    ap.add_argument("--parallel", type=int, default=2, help="Claude Code calls at once (they share your subscription's limits)")
    ap.add_argument("--timeout", type=float, default=600, help="seconds before a call is stopped")
    args = ap.parse_args()
    server = serve(args.port, args.parallel, args.timeout, host=args.host)
    url = f"http://127.0.0.1:{args.port}"
    print(f"claude-bridge on {url}  (page: {url}/#{server.bridge.token})\n"
          f"  ANTHROPIC_BASE_URL={url}\n  ANTHROPIC_API_KEY={server.bridge.token}\n"
          f"  for your own testing on this machine only", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
