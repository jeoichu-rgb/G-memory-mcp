# Stock Scanner transports

The existing `stock-scanner.service` serves SSE on port 8090. Its command,
credentials, workspace and gateway clients remain unchanged.

For Gemini, add a separate **SSE → Streamable HTTP** adapter on the private
Docker gateway `10.0.0.1:8091`. It uses its own pinned Supergateway 4.3.1
installation under `/opt/stock-scanner-http`; Node.js 20 or newer is required.
It connects to the existing `http://127.0.0.1:8090/sse`, so no scanner API keys
need to be copied and no second scanner installation is needed.

On the current Coolify/Traefik VPS, run as root:

```bash
cd /opt/G-memory-mcp
git pull --ff-only origin main
python3 deploy/stock-scanner/deploy-http.py
```

The installer reads `PALACE_SECRET` from the environment or the project's
`.env` (literal value, without executing it), falling back to the application's
default. `PUBLIC_BASE_URL` defaults to `https://erikssheep.uk`.
`STOCK_HTTP_BIND` can override the private Docker gateway address.
The Coolify proxy must expose the `https` entry point and watch
`/data/coolify/proxy/dynamic`, as on the existing VPS.

The script installs/enables `stock-scanner-http.service`, validates a complete
MCP initialization and nonempty tool list locally, then atomically adds
`stock-scanner-http.yml` with a higher-priority route for `/stock/<secret>/http/`.
Finally it repeats the MCP checks through the public HTTPS URL. It prints the
Gemini URL only after both checks pass:

```text
https://erikssheep.uk/stock/<secret>/http/mcp
```

`/health` alone does not prove that the upstream scanner works. To recheck:

```bash
python3 deploy/stock-scanner/check-http.py 'https://erikssheep.uk/stock/<secret>/http/mcp'
journalctl -u stock-scanner-http -n 40 --no-pager
```

The checker handles JSON and SSE response bodies, session IDs, initialization
notifications, tool-list pagination and session cleanup. `--call-tool NAME`
optionally verifies a tool that accepts empty arguments.

A failed local check restores the previous HTTP unit and does not publish a
route. A failed public check leaves the new route/service available for
diagnosis, reports failure, and never changes the existing SSE service. A
previous HTTP route is saved as `stock-scanner-http.yml.bak` before replacement.

To remove only this adapter:

```bash
rm /data/coolify/proxy/dynamic/stock-scanner-http.yml
systemctl disable --now stock-scanner-http.service
```

The existing Stock SSE endpoint and chat gateway do not require a restart.
