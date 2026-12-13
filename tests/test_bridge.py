"""Tests of claude-bridge with a fake `claude` command; no subscription used.

    .venv/bin/python -m unittest discover -s tests

The server tests use the official Anthropic Python SDK as the client, so they
show that an application built on it works against the bridge unchanged.
"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["CLAUDE_BRIDGE_CLAUDE"] = str(HERE / "fake_claude.py")
sys.path.insert(0, str(HERE.parent))

import anthropic  # noqa: E402

import bridge  # noqa: E402

TOKEN = "cbr-test-token"


def user(text):
    return [{"role": "user", "content": text}]


class Plan(unittest.TestCase):
    def body(self, **kw):
        return {"model": "claude-opus-5-5", "max_tokens": 100, "messages": user("hi"), **kw}

    def refused(self, body, words):
        with self.assertRaises(bridge.Refused) as c:
            bridge.plan(body)
        self.assertEqual(c.exception.status, 400)
        self.assertIn(words, c.exception.message)

    def test_one_message_is_sent_as_it_is(self):
        p = bridge.plan(self.body())
        self.assertEqual(p["prompt"], "hi")
        self.assertEqual(p["effort"], "medium")  # the API's default for Opus 5.5
        self.assertIn("max_tokens not enforced", p["notes"])

    def test_a_conversation_becomes_a_transcript(self):
        msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "b"}]},
                {"role": "user", "content": [{"type": "text", "text": "c"}]}]
        p = bridge.plan(self.body(messages=msgs))
        self.assertIn("<user>\na\n</user>", p["prompt"])
        self.assertIn("<assistant>\nb\n</assistant>", p["prompt"])
        self.assertTrue(p["prompt"].endswith("Write only the reply."))

    def test_what_cannot_be_faithful_is_refused(self):
        self.refused(self.body(tools=[{"type": "web_search_20250305", "name": "web_search"}]), "server tools")
        self.refused(self.body(messages=[{"role": "user", "content": [{"type": "image", "source": {}}]}]), "'image'")
        self.refused(self.body(messages=user("a") + [{"role": "assistant", "content": "pre"}]), "prefill")
        self.refused(self.body(max_tokens=0), "max_tokens")
        self.refused(self.body(output_config={"effort": "huge"}), "effort")

    def test_ignored_settings_are_named(self):
        p = bridge.plan(self.body(temperature=0.5, metadata={}, cache_control={"type": "ephemeral"}))
        self.assertEqual(p["ignored"], ["cache_control", "metadata", "temperature"])

    def test_the_command_uses_only_the_named_model_and_no_tools(self):
        args = bridge.command(bridge.plan(self.body(system="be brief", output_config={"effort": "low"})))
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--effort") + 1], "low")
        self.assertEqual(args[args.index("--system-prompt") + 1], "be brief")
        env = bridge.environment()
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertNotIn("ANTHROPIC_API_KEY", env)


class Tools(unittest.TestCase):
    WEATHER = {"name": "weather", "description": "Weather for a city",
               "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}
    TIME = {"name": "time", "input_schema": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
                                             "properties": {"zone": {"$ref": "#/$defs/zone"}}, "$defs": {"zone": {"type": "string"}}}}

    def body(self, **kw):
        return {"model": "claude-opus-5-5", "max_tokens": 100, "messages": user("hi"), "tools": [self.WEATHER, self.TIME], **kw}

    def refused(self, body, words):
        with self.assertRaises(bridge.Refused) as c:
            bridge.plan(body)
        self.assertEqual(c.exception.status, 400)
        self.assertIn(words, c.exception.message)

    def test_tools_become_a_reply_schema_and_a_system_prompt(self):
        p = bridge.plan(self.body(system="be brief"))
        self.assertEqual(p["tools"], ["weather", "time"])
        calls = p["schema"]["properties"]["tool_calls"]
        self.assertEqual([c["properties"]["name"]["enum"] for c in calls["items"]["anyOf"]], [["weather"], ["time"]])
        self.assertEqual(calls["items"]["anyOf"][0]["properties"]["input"], self.WEATHER["input_schema"])
        self.assertNotIn("minItems", calls)
        # definitions move to the root, where "#/$defs/zone" points; $schema is dropped
        self.assertEqual(p["schema"]["$defs"], {"zone": {"type": "string"}})
        self.assertNotIn("$schema", calls["items"]["anyOf"][1]["properties"]["input"])
        self.assertTrue(p["system"].startswith("be brief\n\n# Tools"))
        self.assertIn("- weather: Weather for a city", p["system"])
        self.assertIn("tools answered through structured output", p["notes"])

    def test_tool_choice(self):
        p = bridge.plan(self.body(tool_choice={"type": "any", "disable_parallel_tool_use": True}))
        calls = p["schema"]["properties"]["tool_calls"]
        self.assertEqual((calls["minItems"], calls["maxItems"]), (1, 1))
        p = bridge.plan(self.body(tool_choice={"type": "tool", "name": "time"}))
        self.assertEqual(p["tools"], ["time"])
        self.assertEqual(p["schema"]["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"], ["time"])
        p = bridge.plan(self.body(tool_choice={"type": "none"}))
        self.assertIsNone(p["tools"])
        self.assertIsNone(p["schema"])
        self.assertEqual(bridge.plan({**self.body(), "tools": [], "tool_choice": {"type": "auto"}})["ignored"], ["tool_choice"])

    def test_bad_tools_are_refused(self):
        self.refused(self.body(tool_choice={"type": "tool", "name": "nope"}), "not among the tools")
        self.refused(self.body(tool_choice={"type": "sometimes"}), "tool_choice.type")
        self.refused(self.body(tools=[self.WEATHER, self.WEATHER]), "given twice")
        self.refused(self.body(tools=[{"name": "bad name"}]), "tools.0.name")
        self.refused(self.body(tools=[{"name": "x", "input_schema": {"type": "string"}}]), "type object")
        self.refused(self.body(output_config={"format": {"type": "json_schema", "schema": {"type": "object"}}}), "output_config.format")

    def test_tool_use_and_results_in_the_history(self):
        msgs = [{"role": "user", "content": "weather?"},
                {"role": "assistant", "content": [{"type": "text", "text": "Checking."},
                                                  {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Oslo"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "4C"}]},
                                             {"type": "tool_result", "tool_use_id": "toolu_2", "content": "down", "is_error": True}]}]
        prompt = bridge.plan(self.body(messages=msgs))["prompt"]
        self.assertIn('<tool_use id="toolu_1" name="weather">\n{"city": "Oslo"}\n</tool_use>', prompt)
        self.assertIn('<tool_result tool_use_id="toolu_1">\n4C\n</tool_result>', prompt)
        self.assertIn('<tool_result tool_use_id="toolu_2" is_error="true">\ndown\n</tool_result>', prompt)


class Token(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.saved = {k: os.environ.pop(k, None) for k in ("CLAUDE_BRIDGE_TOKEN", "CLAUDE_BRIDGE_TOKEN_FILE")}
        os.environ["CLAUDE_BRIDGE_TOKEN_FILE"] = str(self.dir / "token")
        self.env_file = self.dir / ".env"
        self.real = bridge.env_file_value
        bridge.env_file_value = lambda name: self.real(name, self.env_file)

    def tearDown(self):
        bridge.env_file_value = self.real
        for k, v in self.saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_without_a_setting_the_token_file_is_made_once(self):
        token, source = bridge.load_token()
        self.assertTrue(token.startswith("cbr-"))
        self.assertEqual(source, str(self.dir / "token"))
        self.assertEqual(bridge.load_token()[0], token)

    def test_the_env_file_wins_over_the_token_file(self):
        bridge.load_token()
        self.env_file.write_text('CLAUDE_CODE_OAUTH_TOKEN=x\nexport CLAUDE_BRIDGE_TOKEN="my-own-key-1234567"\n')
        self.assertEqual(bridge.load_token(), ("my-own-key-1234567", "CLAUDE_BRIDGE_TOKEN in .env"))

    def test_the_environment_wins_over_the_env_file(self):
        self.env_file.write_text("CLAUDE_BRIDGE_TOKEN=from-the-file-123456\n")
        os.environ["CLAUDE_BRIDGE_TOKEN"] = "from-the-environment-1"
        self.assertEqual(bridge.load_token()[0], "from-the-environment-1")
        self.assertFalse((self.dir / "token").exists())

    def test_an_empty_setting_falls_back_to_the_token_file(self):
        self.env_file.write_text("# CLAUDE_BRIDGE_TOKEN=commented-out-12345\nCLAUDE_BRIDGE_TOKEN=\n")
        self.assertEqual(bridge.load_token()[1], str(self.dir / "token"))

    def test_a_weak_or_odd_token_is_refused(self):
        for bad in ("short", "has spaces in it 12345", "dollar$sign-123456789", "x" * 257):
            os.environ["CLAUDE_BRIDGE_TOKEN"] = bad
            with self.assertRaises(SystemExit):
                bridge.load_token()

    def test_new_tokens_are_valid_and_differ(self):
        a, b = bridge.new_token(), bridge.new_token()
        self.assertNotEqual(a, b)
        self.assertEqual(bridge.check_token(a, "test"), a)


class Stops(unittest.TestCase):
    def test_a_stop_sequence_split_across_pieces_is_found(self):
        s = bridge.Stopper(["END"])
        out = s.feed("abcE") + s.feed("NDxyz") + s.flush()
        self.assertEqual(out, "abc")
        self.assertEqual(s.hit, "END")

    def test_text_without_stops_passes_whole(self):
        s = bridge.Stopper([])
        self.assertEqual(s.feed("ab") + s.feed("cd") + s.flush(), "abcd")


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = bridge.serve(0, 2, 30, token=TOKEN)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = anthropic.Anthropic(base_url=cls.url, api_key=TOKEN, max_retries=0)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def post(self, body, headers=None, host=None):
        h = {"x-api-key": TOKEN, "content-type": "application/json", **(headers or {})}
        if host:
            h["host"] = host
        req = urllib.request.Request(self.url + "/v1/messages", json.dumps(body).encode(), h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read()), dict(r.headers)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read()), dict(e.headers)

    def test_a_message_through_the_sdk(self):
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("hello"))
        self.assertEqual(m.content[-1].text, "echo:hello")
        self.assertEqual(m.content[0].type, "thinking")
        self.assertEqual(m.stop_reason, "end_turn")
        self.assertEqual(m.usage.output_tokens, 7)
        self.assertEqual(m.model, "claude-opus-5-5")

    def test_a_stream_through_the_sdk(self):
        with self.client.messages.stream(model="claude-sonnet-5-5", max_tokens=100, messages=user("streamed")) as s:
            pieces = list(s.text_stream)
            final = s.get_final_message()
        self.assertEqual("".join(pieces), "echo:streamed")
        self.assertGreater(len(pieces), 1)
        self.assertEqual(final.stop_reason, "end_turn")

    def test_stop_sequences_in_both_modes(self):
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("one STOP two"), stop_sequences=["STOP"])
        self.assertEqual(m.content[-1].text, "echo:one ")
        self.assertEqual((m.stop_reason, m.stop_sequence), ("stop_sequence", "STOP"))
        with self.client.messages.stream(model="claude-opus-5-5", max_tokens=100, messages=user("one STOP two"), stop_sequences=["STOP"]) as s:
            text = "".join(s.text_stream)
            final = s.get_final_message()
        self.assertEqual(text, "echo:one ")
        self.assertEqual(final.stop_reason, "stop_sequence")

    def test_json_schema_output(self):
        schema = {"type": "object", "properties": {"answer": {"type": "integer"}}, "required": ["answer"], "additionalProperties": False}
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("x"),
                                        output_config={"format": {"type": "json_schema", "schema": schema}})
        self.assertEqual(json.loads(m.content[-1].text), {"answer": 42})

    def test_a_usage_limit_is_a_rate_limit_error(self):
        with self.assertRaises(anthropic.RateLimitError) as c:
            self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("LIMIT"))
        self.assertIn("usage limit", str(c.exception))
        with self.assertRaises(anthropic.RateLimitError):
            with self.client.messages.stream(model="claude-opus-5-5", max_tokens=100, messages=user("LIMIT")) as s:
                list(s.text_stream)

    def test_a_refusal_is_a_reply_with_stop_reason_refusal(self):
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("REFUSE"))
        self.assertEqual((m.stop_reason, m.content), ("refusal", []))
        self.assertEqual(m.stop_details.category, "cyber")
        with self.client.messages.stream(model="claude-opus-5-5", max_tokens=100, messages=user("REFUSE")) as s:
            self.assertEqual("".join(s.text_stream), "")
            final = s.get_final_message()
        self.assertEqual(final.stop_reason, "refusal")

    def test_a_reply_that_called_another_model_is_refused(self):
        with self.assertRaises(anthropic.InternalServerError) as c:
            self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("OTHER"))
        self.assertIn("not only claude-opus-5-5", str(c.exception))

    TOOL = {"name": "weather", "description": "d", "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}

    def test_a_tool_call_through_the_sdk(self):
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("CALL weather"), tools=[self.TOOL])
        self.assertEqual(m.stop_reason, "tool_use")
        self.assertEqual([b.type for b in m.content], ["thinking", "text", "tool_use"])
        call = m.content[-1]
        self.assertEqual((call.name, call.input), ("weather", {"city": "Paris"}))
        self.assertTrue(call.id.startswith("toolu_bridge_"))
        # the result goes back, and the reply is text
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, tools=[self.TOOL], messages=[
            {"role": "user", "content": "CALL weather"}, {"role": "assistant", "content": m.content},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call.id, "content": "sunny"}]}])
        self.assertEqual(m.stop_reason, "end_turn")
        self.assertEqual(m.content[-1].type, "text")

    def test_a_tool_call_streamed_through_the_sdk(self):
        with self.client.messages.stream(model="claude-opus-5-5", max_tokens=100, messages=user("CALL weather"), tools=[self.TOOL]) as s:
            final = s.get_final_message()
        self.assertEqual(final.stop_reason, "tool_use")
        self.assertEqual(final.content[-1].input, {"city": "Paris"})

    def test_no_tool_needed_is_a_text_reply(self):
        m = self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("hello"), tools=[self.TOOL])
        self.assertEqual((m.stop_reason, m.content[-1].text), ("end_turn", "echo:hello"))

    def test_server_tools_are_a_bad_request(self):
        with self.assertRaises(anthropic.BadRequestError):
            self.client.messages.create(model="claude-opus-5-5", max_tokens=100, messages=user("x"),
                                        tools=[{"type": "web_search_20250305", "name": "web_search"}])

    def test_models_list(self):
        ids = [m.id for m in self.client.models.list()]
        self.assertEqual(ids, ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"])

    def test_a_wrong_token_or_a_foreign_host_is_refused(self):
        status, body, _ = self.post({"model": "m", "max_tokens": 1, "messages": user("x")}, {"x-api-key": "wrong"})
        self.assertEqual((status, body["error"]["type"]), (401, "authentication_error"))
        status, body, _ = self.post({"model": "m", "max_tokens": 1, "messages": user("x")}, host="evil.example:80")
        self.assertEqual((status, body["error"]["type"]), (403, "permission_error"))

    def test_an_allowed_host_name_reaches_the_api_but_not_the_page(self):
        self.server.bridge.hosts = ("claude-bridge",)
        try:
            status, _, _ = self.post({"model": "claude-opus-5-5", "max_tokens": 5, "messages": user("x")}, host="claude-bridge:8787")
            self.assertEqual(status, 200)
            req = urllib.request.Request(self.url + "/bridge/status", headers={"x-api-key": TOKEN})
            self.assertEqual(json.loads(urllib.request.urlopen(req).read())["hosts"], ["claude-bridge"])
            req = urllib.request.Request(self.url + "/", headers={"host": "claude-bridge:8787"})
            with self.assertRaises(urllib.error.HTTPError) as c:
                urllib.request.urlopen(req)
            self.assertEqual(c.exception.code, 403)
            c.exception.close()
        finally:
            self.server.bridge.hosts = ()

    def test_allowed_host_names_are_plain_names(self):
        self.assertEqual(bridge.allowed_hosts(["", "Claude-Bridge, other.local"]), ("claude-bridge", "other.local"))
        with self.assertRaises(SystemExit):
            bridge.allowed_hosts(["*.example"])

    def test_headers_say_what_was_ignored(self):
        status, body, headers = self.post({"model": "claude-opus-5-5", "max_tokens": 5, "messages": user("x"), "temperature": 1})
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-bridge-ignored"], "temperature")
        self.assertIn("max_tokens not enforced", headers["x-bridge-notes"])
        self.assertTrue(headers["request-id"].startswith("req_bridge_"))

    def test_the_page_holds_no_token_and_the_log_records_calls(self):
        with urllib.request.urlopen(self.url + "/") as r:
            self.assertNotIn(TOKEN, r.read().decode())
        self.client.messages.create(model="claude-haiku-5-5", max_tokens=10, messages=user("logged"))
        req = urllib.request.Request(self.url + "/bridge/log", headers={"x-api-key": TOKEN})
        calls = json.loads(urllib.request.urlopen(req).read())["calls"]
        self.assertTrue(any(c["prompt"] == "logged" and c["status"] == "ok" for c in calls))


if __name__ == "__main__":
    unittest.main()
