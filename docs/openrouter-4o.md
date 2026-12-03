# GPT-4o (2024-11-20) through OpenRouter

Select **4o（1120）OR** in `chat.html`. Its saved route is
`openrouter:openai/gpt-4o-2024-11-20`; the upstream model is pinned to
`openai/gpt-4o-2024-11-20`, with OpenAI as the only provider.

The existing `OPENROUTER_API_KEY` is reused. Deploy the branch containing
`openrouter_4o.py`, `cc_ws_gateway.py` and `chat.html`, restart the gateway,
reload the frontend, and create a new session with this model selected.
No additional key or Azure account is required.

Claude Code still constructs history, executes the existing MCP tools, saves
transcripts, and runs the existing diary/Forge, Desire and KAL flows. The local
proxy converts Messages requests to Chat Completions and translates streaming
text, function calls and usage back to Messages events. 4o loads ordinary MCP
function schemas eagerly; Claude's deferred tool search and thinking parameters
are disabled for this route. Images are converted; unsupported Claude-specific
content blocks fail explicitly rather than silently dropping attachments.

Local cache markers remain available for the existing KAL prefix selection.
They are stripped on the wire: 4o uses automatic caching, not Claude's explicit
one-hour TTL. **The existing KAL schedule is unchanged**, including the default
`API_SCHEDULER_INTERVAL=3000` (50 minutes). This does not guarantee a warm 4o
cache across that interval. The existing cache-miss breaker also remains in use.

The frontend and usage events show a 128,000-token context window. Estimated
costs use $2.50/M uncached input, $1.25/M cached input and $10/M output. Output
requests are capped at 16,384 tokens. Existing turn-based diary and rotation
thresholds are unchanged; particularly long turns can still reach 128k before
the normal rotation boundary.

Verification covers mocked upstream requests, fragmented parallel function
calls, tool results and images, usage accounting, truncated/error streams,
KAL payload translation, existing diary/KAL regression tests, and frontend
model routing. Real OR/Claude Code/MCP integration requires a VPS smoke test;
passing unit tests does not establish live provider availability.

## MCP transport configuration

The OR profile still uses `OPENROUTER_MCP_SERVERS` to select servers (default:
`claude_ai_Erik_tools,claude_ai_coreading`). URL-only legacy entries are copied
into the generated profile with an explicit transport: paths ending in `/sse`
(including a trailing slash or query string) use `sse`; other paths use `http`.
Explicit `type` values, headers and stdio commands are preserved. A custom SSE
endpoint without an `/sse` suffix needs an explicit `"type": "sse"` in its source
configuration. A configuration file listing a server is not proof of a live
connection; verify with `/mcp` in the running Claude Code process.

After deploying this fix, restart the gateway and start a new OR session so the
CLI loads the corrected `--mcp-config` file. Restarting the gateway alone keeps
an existing tmux process alive and does not reload that process's MCP servers.
Loading tools changes the prompt prefix, so the first request may miss cache.

## Diagnosing a zero cache rate

The 4o wire adapter removes only `x-anthropic-billing-header:` lines from
system content. Some Claude Code versions rotate a nonce there on each request,
which can invalidate third-party prefix caches. Persona text, tools, messages,
local KAL snapshots and the native Opus route remain unchanged.

`logs/api_scheduler.jsonl` includes two markers for normal 4o calls:

- `OR_4O_CACHE_REQUEST`: original/normalized system hashes, tools hash, first
  message hash and number of removed billing-header lines. No prompt text.
- `OR_4O_CACHE_USAGE`: generation ID, raw upstream prompt/cached token counts,
  whether usage/cache fields were present, and the cache-read count forwarded
  to Claude Code. No credentials or conversation text.

After deployment, send two messages in the same 4o session within a minute,
wait for each reply to finish, then run:

```bash
grep 'OR_4O_CACHE_' /opt/G-memory-mcp/logs/api_scheduler.jsonl | tail -n 12
```

An upstream `cached_tokens > 0` with a frontend zero points to downstream usage
parsing. An upstream zero with stable system/tools/first-message hashes requires
further provider/routing investigation. Hash changes identify which prefix
component changed; the hashes alone don't prove cache eligibility. Removing a
billing header is a targeted mitigation, not proof it caused a particular miss.

Version 2 request diagnostics compare consecutive calls in each gateway session
and job. `history_relation` reports `first_request`, `append_only`, `identical`,
`changed`, or `truncated`. Changes include the first changed message (one-based,
including system messages), its role, the unchanged leading content blocks,
tool wire changes and changed parameter names. Wire fingerprints preserve JSON
key order, unlike the original canonical hashes. Per-message/block hashes and
serialized byte counts cover the complete history without logging text. Byte
counts are JSON sizes, not tokenizer counts. At most 64 hash-only baselines are
held in memory; restarting the gateway starts a new baseline. Normal requests
and background jobs have separate baselines. These diagnostics do not alter
the provider request or initiate additional model calls.
