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
