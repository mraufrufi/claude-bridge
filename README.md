# claude-bridge

A small local web application that answers Anthropic-style `/v1/messages` requests through Claude Code and your Claude subscription. Point an application you are building at it instead of the Anthropic API, and test it without an API key.

**For your own testing, on your own machine.** It listens only on `127.0.0.1`. It is not a service for other people and not a way to run a product: for that, use an API key.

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

The token is made on the first start and kept in `~/.config/claude-bridge/token`. Options: `--port`, `--parallel` (Claude Code calls at once, default 2), `--timeout` (seconds per call, default 600), `--allow-host` (another name API calls may use; see below).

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

4. The bridge token is in `~/.config/claude-bridge/token`, the same file the bridge uses when run directly (made on the first start). Open the page with:

   ```
   echo "http://127.0.0.1:8787/#$(cat ~/.config/claude-bridge/token)"
   ```

The bridge is then at `http://127.0.0.1:8787`, on your machine only. Useful commands: `docker compose logs -f` (the calls), `docker compose restart`, `docker compose down` (stop; the token stays in its file). To use a new Claude Code version, change `CLAUDE_CODE_VERSION` in the `Dockerfile` and run `docker compose up -d --build`.

### An application in another container

Inside a container, `127.0.0.1` is that container itself, so an application running in Docker reaches the bridge by name on a shared Docker network:

```
cp compose.override.example.yaml compose.override.yaml   # set your application's network: docker network ls
docker compose up -d
```

The application then uses `http://claude-bridge:8787` as its base URL (with `/v1` if it asks for the URL with the version). The bridge accepts API calls addressed to `claude-bridge` as well as `127.0.0.1`; the page stays on `127.0.0.1` only, and every call still needs the token. An application that checks endpoints against an allowlist needs `claude-bridge:8787` on it.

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

## The page

`http://127.0.0.1:8787/#<token>` sends a prompt with any model, effort, and system prompt and shows the reply as it streams. It lists the last 200 calls, from the page and from your applications, with time and tokens. It also shows how many calls are running and your subscription's current limit status. The token after `#` never reaches the server in the address; the page keeps it for the browser tab.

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

Claude Code cannot hand back the API's `tool_use` blocks, so the bridge asks for the reply as structured output, `{"text": …, "tool_calls": [{"name": …, "input": …}]}`, where each call's `input` must match that tool's `input_schema`. The tool names and descriptions are added to the end of the system prompt. The bridge turns that output into a `text` block and `tool_use` blocks with ids `toolu_bridge_…`. Earlier `tool_use` and `tool_result` blocks are given to Claude in the transcript as `<tool_use>` and `<tool_result>`. `tool_choice` `any`, `tool`, `none` and `disable_parallel_tool_use` are kept. With tools, a stream is sent once the reply is complete, not piece by piece.

Every reply also carries `x-bridge-notes` (what differs from the API for that request) and a `request-id`.

## How it calls Claude

Each request runs `claude -p` once, in an empty temporary folder, with no tools, no MCP servers, no saved session, and Claude Code's own system prompt replaced by the request's. Claude Code's side calls to a smaller model are turned off (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`), and a reply is refused with a 500 if any model other than the one asked for was called. `ANTHROPIC_API_KEY` is removed from the environment of that call, so it always uses your subscription.

## Safety on your machine

- It listens on `127.0.0.1` only.
- Every API call needs the token, as `x-api-key` or `Authorization: Bearer`.
- Requests addressed to any host name other than `127.0.0.1` or `localhost` (and the names given with `--allow-host`, for API calls only) are refused, so a web page you visit cannot reach it through a DNS trick.
- Cross-origin requests from other sites' pages are refused.
- Calls are kept in memory only; nothing is written to disk except the token.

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
