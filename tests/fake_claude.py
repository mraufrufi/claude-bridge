#!/usr/bin/env python3
"""A stand-in for `claude -p --output-format stream-json`, for the tests.

It replies "echo:<prompt>" in two pieces. A prompt containing LIMIT fails
like a usage limit; OTHER reports a second model; with --json-schema it
returns {"answer": 42} as structured output, or, for a tools schema, a call
to the first tool offered when the prompt contains CALL and no tool result yet.
"""
import json
import sys

args = sys.argv[1:]
model = args[args.index("--model") + 1]
prompt = sys.stdin.read()
out = lambda o: print(json.dumps(o), flush=True)

out({"type": "system", "subtype": "init"})
if "REFUSE" in prompt:
    out({"type": "result", "subtype": "success", "is_error": True, "stop_reason": "refusal",
         "result": "API Error: Opus 5's safeguards flagged this message.\n\nDetails: `[cyber]`\n\nRequest ID: req_x"})
    sys.exit(1)
if "LIMIT" in prompt:
    out({"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your usage limit · resets 5pm"})
    sys.exit(1)
out({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1796964600, "rateLimitType": "five_hour"}})
text = "echo:" + prompt
half = len(text) // 2
events = [
    {"type": "message_start", "message": {"model": model, "id": "msg_fake", "type": "message", "role": "assistant", "content": [],
                                          "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": text[:half]}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": text[half:]}},
    {"type": "content_block_stop", "index": 1},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 7}},
    {"type": "message_stop"},
]
for e in events:
    out({"type": "stream_event", "event": e})
usage = {model: {"inputTokens": 10, "outputTokens": 7}}
if "OTHER" in prompt:
    usage["claude-haiku-5-5"] = {"inputTokens": 5, "outputTokens": 1}
result = {"type": "result", "subtype": "success", "is_error": False, "result": text, "modelUsage": usage}
if "--json-schema" in args:
    schema = json.loads(args[args.index("--json-schema") + 1])
    if "tool_calls" in schema["properties"]:
        items = schema["properties"]["tool_calls"]["items"]
        first = (items.get("anyOf") or [items])[0]["properties"]["name"]["enum"][0]
        calls = [{"name": first, "input": {"city": "Paris"}}] if "CALL" in prompt and "<tool_result" not in prompt else []
        result["structured_output"] = {"text": "Checking." if calls else "echo:" + prompt.split("\n")[-1], "tool_calls": calls}
    else:
        result["structured_output"] = {"answer": 42}
out(result)
