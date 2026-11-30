#!/usr/bin/env python3
"""Add a Streamable HTTP adapter for the existing stock-scanner SSE service.

Run as root on the Coolify VPS. No changes to port 8090 or cc-gateway.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import time
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
INSTALL = Path("/opt/stock-scanner-http")
UNIT = Path("/etc/systemd/system/stock-scanner-http.service")
ROUTE = Path("/data/coolify/proxy/dynamic/stock-scanner-http.yml")
VERSION = "4.3.1"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def atomic_write(path, content, mode=0o600):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(content)
    temporary.chmod(mode)
    temporary.replace(path)


def dotenv_value(path, key, default):
    if path.exists():
        for line in path.read_text().splitlines():
            match = re.match(r"\s*(?:export\s+)?" + key + r"\s*=\s*(.*)$", line)
            if match:
                parts = shlex.split(match[1], comments=True)
                if len(parts) == 1:
                    return parts[0]
                raise RuntimeError(f"Invalid {key} in {path}")
    return default


def main():
    if os.geteuid() != 0:
        raise RuntimeError("Run this script as root on the VPS")
    for executable in ("node", "npm", "systemctl"):
        if not shutil.which(executable):
            raise RuntimeError(f"Missing command: {executable}")
    major = int(subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"]))
    if major < 20:
        raise RuntimeError("This adapter requires Node.js >=20; existing SSE has not been changed")
    if not ROUTE.parent.is_dir():
        raise RuntimeError("Coolify dynamic config directory not found")
    run("systemctl", "is-active", "--quiet", "stock-scanner.service")
    bind = os.environ.get("STOCK_HTTP_BIND", "10.0.0.1")
    socket.inet_aton(bind)
    # Verify this private Docker gateway exists before installing anything.
    with socket.socket() as probe:
        probe.bind((bind, 0))
    base = os.environ.get("PUBLIC_BASE_URL", "https://erikssheep.uk").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise RuntimeError("PUBLIC_BASE_URL must be an HTTPS origin")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.netloc):
        raise RuntimeError("Invalid public host")
    secret = os.environ.get("PALACE_SECRET") or dotenv_value(HERE.parents[1] / ".env", "PALACE_SECRET", "Jeoi2026")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", secret):
        raise RuntimeError("PALACE_SECRET must be a URL-safe path segment")
    prefix = f"/stock/{secret}/http"

    INSTALL.mkdir(parents=True, exist_ok=True)
    # Separate dependency tree: do not upgrade /opt/stock-scanner's gateway.
    run("npm", "install", "--prefix", str(INSTALL), "--save-exact", "--no-audit",
        "--no-fund", "--ignore-scripts", f"supergateway@{VERSION}")
    binary = INSTALL / "node_modules/.bin/supergateway"
    help_text = subprocess.check_output([str(binary), "--help"], text=True)
    if "streamableHttp" not in help_text:
        raise RuntimeError("Installed gateway does not support Streamable HTTP")
    command = [str(binary), "--sse", "http://127.0.0.1:8090/sse",
               "--outputTransport", "streamableHttp", "--stateful",
               "--sessionTimeout", "900000", "--host", bind, "--port", "8091",
               "--streamableHttpPath", "/mcp", "--healthEndpoint", "/health",
               "--logLevel", "none"]
    # Fixed paths and validated bind keep ExecStart free of shell expansion.
    node_dir = str(Path(shutil.which("node")).resolve().parent)
    unit = f"""[Unit]
Description=Stock Scanner MCP (SSE to Streamable HTTP)
After=network-online.target stock-scanner.service
Wants=network-online.target stock-scanner.service

[Service]
Type=simple
WorkingDirectory={INSTALL}
Environment=PATH={node_dir}:/usr/local/bin:/usr/bin:/bin
ExecStart={' '.join(command)}
Restart=on-failure
RestartSec=3
KillMode=control-group
StandardInput=null

[Install]
WantedBy=multi-user.target
"""
    previous_unit = UNIT.read_text() if UNIT.exists() else None
    was_active = subprocess.run(["systemctl", "is-active", "--quiet", UNIT.name]).returncode == 0
    atomic_write(UNIT, unit, 0o644)
    run("systemctl", "daemon-reload")
    try:
        run("systemctl", "restart", UNIT.name)
        spec = importlib.util.spec_from_file_location("stock_check", HERE / "check-http.py")
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        for attempt in range(10):
            try:
                checker.check(f"http://{bind}:8091/mcp")
                break
            except (OSError, ValueError, KeyError, RuntimeError):
                if attempt == 9:
                    raise
                time.sleep(1)
    except Exception:
        run("systemctl", "stop", UNIT.name)
        if previous_unit is None:
            UNIT.unlink(missing_ok=True)
        else:
            atomic_write(UNIT, previous_unit, 0o644)
        run("systemctl", "daemon-reload")
        if was_active:
            run("systemctl", "start", UNIT.name)
        raise

    # JSON is valid YAML. Publish only after initialize and tools/list succeed.
    # A specific, higher-priority route wins over the existing /stock/... router.
    route = {"http": {
        "routers": {"stock-scanner-http": {
            "entryPoints": ["https"],
            "rule": f"Host(`{parsed.hostname}`) && (Path(`{prefix}`) || PathPrefix(`{prefix}/`))",
            "priority": 10000, "tls": {}, "service": "stock-scanner-http",
            "middlewares": ["stock-scanner-http-strip"],
        }},
        "middlewares": {"stock-scanner-http-strip": {"stripPrefix": {"prefixes": [prefix]}}},
        "services": {"stock-scanner-http": {"loadBalancer": {
            "servers": [{"url": f"http://{bind}:8091"}],
            "responseForwarding": {"flushInterval": "-1ms"},
        }}},
    }}
    if ROUTE.exists():
        shutil.copy2(ROUTE, ROUTE.with_suffix(".yml.bak"))
    atomic_write(ROUTE, json.dumps(route, indent=2) + "\n")
    run("systemctl", "enable", UNIT.name)
    public_url = f"{base}{prefix}/mcp"
    for attempt in range(5):
        try:
            checker.check(public_url)
            break
        except (OSError, ValueError, KeyError, RuntimeError):
            if attempt == 4:
                raise RuntimeError("Local MCP passed, but public MCP failed. Check Coolify proxy logs and stock-scanner-http.yml; existing SSE is unchanged.") from None
            time.sleep(2)
    print(f"\nGemini URL: {public_url}\nExisting SSE on 8090 is unchanged.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Stock HTTP deployment failed: {exc}")
