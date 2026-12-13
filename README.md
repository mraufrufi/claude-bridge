# claude-bridge

A small local web application that answers Anthropic-style `/v1/messages` requests through Claude Code and your Claude subscription. Point an application you are building at it instead of the Anthropic API, and test it without an API key.

**For your own testing, on your own machine.** It listens only on `127.0.0.1`; in Docker it can also be reached by name from your own containers that you join to its network. It is not a service for other people and not a way to run a product: for that, use an API key.

## Start

```
python3 bridge.py                 # Python 3.10 or later; no packages needed
```

It prints the page address and the two settings an application needs:

```
claude-bridge on http://127.0.0.1:8787  (page: http://127.0.0.1:8787/#cbr-…)
  ANTHROPIC_BASE_URL=http://127.0.0.1:8787
  ANTHROPIC_API_KEY=cbr-…
```

The token is made on the first start and kept in `~/.config/claude-bridge/token`, unless you choose your own (see [Your own token](#your-own-token)). Options:

| Option | What it does |
| --- | --- |
| `--port` | The port, default 8787 |
| `--parallel` | Claude Code calls at once, default 2. They share your subscription's limits |
| `--timeout` | Seconds before a call is stopped, default 600 |
| `--new-token` | Print a new random token for `.env`, and exit |
| `--allow-host NAME` | Another host name API calls may be addressed to, such as `claude-bridge` for an application in another container (see below). Repeatable, or comma-separated in `CLAUDE_BRIDGE_ALLOW_HOSTS`. The start message then lists it |

### Your own token

To choose the token yourself, for example to keep the same key in your applications when the token file changes, put it in `.env` next to `bridge.py`:

```
python3 bridge.py --new-token          # prints CLAUDE_BRIDGE_TOKEN=cbr-…; copy that line into .env
```

You can also choose any value of 16 to 256 letters, digits and `- _ . ~`. When `CLAUDE_BRIDGE_TOKEN` is set, in `.env` or in the environment, the bridge uses it instead of the token file, and the start message says where its token came from. Restart the bridge after changing it (`docker compose up -d` in Docker), then give your applications the new key. Only `CLAUDE_BRIDGE_TOKEN` is read from `.env` when the bridge runs outside Docker; `.env` is never committed.

## Run it in Docker, starting automatically

The container starts with Docker, so after every reboot too, and restarts if it stops.

1. Make a login token for your subscription (once; it opens a browser sign-in):

   ```
   claude setup-token
   ```

2. Put it in `.env` (copy `.env.example`; `.env` is never committed):

   ```
   CLAUDE_CODE_OAUTH_TOKEN=<the token>
   ```

3. Start it:

   ```
   docker compose up -d --build
   ```

4. The bridge token is `CLAUDE_BRIDGE_TOKEN` in `.env` if you set one (see [Your own token](#your-own-token)); otherwise it is in `~/.config/claude-bridge/token`, the same file the bridge uses when run directly (made on the first start). Open the page with:

   ```
   echo "http://127.0.0.1:8787/#$(cat ~/.config/claude-bridge/token)"   # or the token from .env
   ```

The bridge is then at `http://127.0.0.1:8787`, on your machine only. Useful commands: `docker compose logs -f` (the calls), `docker compose restart`, `docker compose down` (stop; the token stays in its file or in `.env`). To use a new Claude Code version, change `CLAUDE_CODE_VERSION` in the `Dockerfile` and run `docker compose up -d --build`.

### An application in another container

Inside a container, `127.0.0.1` is that container itself, so an application running in Docker reaches the bridge by name on a shared Docker network:

```
cp compose.override.example.yaml compose.override.yaml   # set your application's network: docker network ls
docker compose up -d
```

This attaches the bridge to that network and sets `CLAUDE_BRIDGE_ALLOW_HOSTS=claude-bridge`. The application then uses `http://claude-bridge:8787` as its base URL (with `/v1` if it asks for the URL with the version). The bridge accepts API calls addressed to `claude-bridge` as well as `127.0.0.1`; the page stays on `127.0.0.1` only, and every call still needs the token. An application that checks endpoints against an allowlist needs `claude-bridge:8787` on it.

The container runs as a normal user, with a read-only file system, no Linux capabilities, and its port published on `127.0.0.1` only. Inside it the bridge listens on all interfaces (`--host 0.0.0.0`), which only the container's own network can reach.

## Use it from an application

Any application built on the Anthropic SDK works when its base URL and key point at the bridge:

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8787", api_key="cbr-…")
message = client.messages.create(
    model="claude-opus-5-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello"}],
)
print(message.content[-1].text)
```

Or set `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_KEY` in the application's environment, and change no code.

### Tools

Tools work as with the API: a reply that calls a tool has `stop_reason: "tool_use"` and `tool_use` blocks; your application runs the tool and sends the result back.

```python
tools = [{
    "name": "get_weather",
    "description": "Current weather for a city",
    "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
}]
messages = [{"role": "user", "content": "What is the weather in Oslo?"}]
while True:
    reply = client.messages.create(model="claude-opus-5-5", max_tokens=1024, tools=tools, messages=messages)
    if reply.stop_reason != "tool_use":
        break
    messages.append({"role": "assistant", "content": reply.content})
    messages.append({"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": b.id, "content": "4 °C, cloudy"}  # run your tool here
        for b in reply.content if b.type == "tool_use"
    ]})
print(reply.content[-1].text)
```

How the bridge does this, and what differs from the API, is under [How tools work](#how-tools-work).

### In an application's AI provider settings

Applications that let you choose a provider ask for a type, a base URL and a key:

| Setting | Value |
| --- | --- |
| Type | Anthropic, or "custom / Anthropic-compatible" if the Anthropic option is fixed to `api.anthropic.com`: both send the same requests |
| Base URL | `http://127.0.0.1:8787`, or `http://claude-bridge:8787` from another container. Add `/v1` if the application asks for the URL with the version |
| API key | The bridge token (`CLAUDE_BRIDGE_TOKEN` in `.env`, or `~/.config/claude-bridge/token`) |
| Model | `claude-opus-5-5`, `claude-sonnet-5-5` or `claude-haiku-5-5`, also listed by `GET /v1/models` |

Some applications refuse plain `http://` or local addresses unless you allow them, for example with an allowlist of `host:port` entries; add the bridge's.

## The page

`http://127.0.0.1:8787/#<token>` sends a prompt with any model, effort, and system prompt and shows the reply as it streams. It lists the last 200 calls, from the page and from your applications, with time and tokens; a reply that called tools shows `[tool_use: name]`. It also shows how many calls are running, your subscription's current limit status, and the settings and code for your application, including the base URL to use from another container when `--allow-host` is set. The token after `#` never reaches the server in the address; the page keeps it for the browser tab.

## What works, and what does not

| Feature | In the bridge |
| --- | --- |
| Text messages, `system`, `stream` | Yes. A stream is the model's own stream, passed on as it comes |
| Several turns | Yes, but sent to Claude as one transcript, not as separate turns |
| `stop_sequences` | Yes, applied by the bridge |
| `output_config.effort` | Yes. Without it, the API's default for the model (Opus 5.5 and Haiku 5.5 `medium`, Sonnet 5.5 `high`) |
| `output_config.format` (JSON schema) | Yes. The reply is the JSON as one text block |
| Tools (your own), `tool_choice` | Yes: `tool_use` blocks with `stop_reason: "tool_use"`, each input checked against the tool's `input_schema`. `tool_result` blocks go back in the next request as usual. See below for how |
| `GET /v1/models` | Yes: Opus 5.5, Sonnet 5.5, Haiku 5.5 (their dates are not known, shown as 1970) |
| Server tools (web search, code execution, …), images, documents, assistant prefill | **No**: a 400 error saying so |
| Tools together with `output_config.format` | **No**: a 400 error |
| `max_tokens` | Checked but **not enforced** |
| Sampling settings, caching, metadata, `thinking` | Ignored. The header `x-bridge-ignored` names what a request set and the bridge ignored |
| A usage limit of your subscription | A 429 `rate_limit_error`, as the API gives for a rate limit |
| A refusal by the model's safeguards | A normal reply with `stop_reason: "refusal"`, no content, and `stop_details` with the category, as the API gives it |

### How tools work

Claude Code cannot hand back the API's `tool_use` blocks, so the bridge asks for the reply as structured output, `{"text": …, "tool_calls": [{"name": …, "input": …}]}`, where each call's `input` must match that tool's `input_schema`. The tool names and descriptions are added to the end of the system prompt. The bridge turns that output into a `text` block and `tool_use` blocks with ids `toolu_bridge_…`. Earlier `tool_use` and `tool_result` blocks are given to Claude in the transcript as `<tool_use>` and `<tool_result>`. `tool_choice` `any`, `tool`, `none` and `disable_parallel_tool_use` are kept. The bridge never runs a tool: your application does.

What differs from the API:

- With tools, a stream is sent once the reply is complete, not piece by piece.
- A reply has at most one text block, before its tool calls.
- Earlier turns, tool calls and results included, reach Claude as one transcript, not as separate turns.
- `stop_sequences` apply to the text; a reply cut by one has no tool calls.
- A call to a tool that was not offered is a 500 error, not a reply.

Every reply also carries `x-bridge-notes` (what differs from the API for that request) and a `request-id`.

## When something fails

| What you see | Why, and what to do |
| --- | --- |
| 401 `authentication_error` | The key is not the bridge token: `CLAUDE_BRIDGE_TOKEN` in `.env` if set, otherwise `~/.config/claude-bridge/token`. After changing the token, restart the bridge and update your applications |
| 403 `permission_error`, "requests must be addressed to one of …" | The request used a host name the bridge does not accept. From another container, use `claude-bridge` with the override above; it lists the names it accepts |
| 404 `not_found_error`, "… is not served by claude-bridge" | The path is wrong, often `/v1` given twice or missing. The message names the path that arrived |
| 400 `invalid_request_error` | The request uses something the bridge does not support (see the table above); the message says what |
| 429 `rate_limit_error` | Your subscription's usage limit. The page shows when it resets |
| The application cannot connect from a container | `127.0.0.1` there is the container itself: see [An application in another container](#an-application-in-another-container) |
| The application gives up waiting | Each call starts Claude Code, so replies take seconds, and a long reply can take minutes. Give the application's request timeout room, or use a faster model |

`docker compose logs -f`, or the page's call list, shows every call with its status.

## How it calls Claude

Each request runs `claude -p` once, in an empty temporary folder, with none of Claude Code's own tools (no files, no shell, no web), no MCP servers, no saved session, and Claude Code's own system prompt replaced by the request's. A JSON schema, or the reply form for tools, is passed with `--json-schema`. Claude Code's side calls to a smaller model are turned off (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`), and a reply is refused with a 500 if any model other than the one asked for was called. `ANTHROPIC_API_KEY` is removed from the environment of that call, so it always uses your subscription.

## Safety on your machine

- It listens on `127.0.0.1` only. In Docker its port is published on the host's `127.0.0.1` only; other containers reach it only when you join them to its network.
- Every API call needs the token, as `x-api-key` or `Authorization: Bearer`.
- Requests addressed to any host name other than `127.0.0.1` or `localhost` (and the names given with `--allow-host`, for API calls only) are refused, so a web page you visit cannot reach it through a DNS trick.
- Cross-origin requests from other sites' pages are refused.
- Calls are kept in memory only; nothing is written to disk except the token file (not even that when you set `CLAUDE_BRIDGE_TOKEN`).

## Tests

```
python3 -m venv .venv && .venv/bin/pip install anthropic
.venv/bin/python -m unittest discover -s tests
```

The tests use a fake `claude` command (`tests/fake_claude.py`), so they spend nothing. The server tests use the official Anthropic SDK as the client.

## Author

Dr. Muhammad Rauf: [mrauf.me](https://mrauf.me/), [github.com/mraufrufi](https://github.com/mraufrufi).

## License

MIT: anyone may use, copy, change, and share it, keeping the copyright notice. See [LICENSE](LICENSE). Using it with a Claude subscription is subject to Anthropic's terms for that subscription.
