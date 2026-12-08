"""Probe Antigravity account quota via the official `agy usage --json` CLI."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any


class AntigravityUsageProbeError(RuntimeError):
    """Raised when `agy usage --json` cannot be read or parsed."""


def _model_group_name(model: str) -> str:
    low = (model or "").strip().casefold()
    if low.startswith("claude-") or low.startswith("gpt-"):
        return "Claude and GPT models"
    return "Gemini Models"


def _normalize_reset_time(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text or text.startswith("1970-01-01"):
        return None
    return text


def parse_antigravity_usage(
    payload: dict[str, Any], *, model: str = "gemini-4-neon"
) -> dict[str, Any]:
    """Convert `agy usage --json` output into Dashboard Usage card windows."""
    if not isinstance(payload, dict):
        raise AntigravityUsageProbeError("unexpected agy usage payload type")
    if payload.get("status") not in (None, "SUCCESS"):
        raise AntigravityUsageProbeError(
            str(payload.get("error") or payload.get("status") or "agy usage failed")
        )
    data = (payload.get("command") or {}).get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise AntigravityUsageProbeError("agy usage returned no quota groups")

    preferred = _model_group_name(model)
    chosen = next(
        (g for g in groups if isinstance(g, dict) and g.get("name") == preferred),
        None,
    )
    if chosen is None:
        chosen = next((g for g in groups if isinstance(g, dict)), None)
    if not chosen:
        raise AntigravityUsageProbeError("agy usage group missing")

    window_map = {"5h": "five_hour", "weekly": "weekly"}
    by_key: dict[str, dict[str, Any]] = {}
    for bucket in chosen.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        key = window_map.get(str(bucket.get("window") or "").strip().casefold())
        if not key:
            continue
        try:
            remaining = float(bucket["remaining_fraction"])
        except (KeyError, TypeError, ValueError):
            continue
        remaining = max(0.0, min(1.0, remaining))
        utilization = round((1.0 - remaining) * 100.0, 1)
        by_key[key] = {
            "key": key,
            "utilization": utilization,
            "remaining_pct": round(remaining * 100.0, 1),
            "resets_at": _normalize_reset_time(bucket.get("reset_time")),
            "bucket_id": str(bucket.get("id") or ""),
        }

    windows = [by_key[k] for k in ("five_hour", "weekly") if k in by_key]
    if not windows:
        raise AntigravityUsageProbeError("agy usage returned no 5h/weekly buckets")

    return {
        "ok": True,
        "source": "agy-usage-json",
        "plan": "Antigravity",
        "group": str(chosen.get("name") or preferred),
        "windows": windows,
    }


class AntigravityUsageProbe:
    """Run `agy usage --json` without spawning a TUI."""

    def __init__(
        self,
        *,
        binary: str = "/root/.local/bin/agy",
        cwd: str = "/opt/G-memory-mcp",
        home: str = "/root",
        timeout: float = 20.0,
    ) -> None:
        self.binary = binary
        self.cwd = cwd
        self.home = home
        self.timeout = timeout

    def query(self, *, model: str = "gemini-4-neon") -> dict[str, Any]:
        env = os.environ.copy()
        if self.home:
            env["HOME"] = self.home
            env["PATH"] = f"{self.home}/.local/bin:" + env.get("PATH", "")
        try:
            proc = subprocess.run(
                [self.binary, "usage", "--json"],
                cwd=self.cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AntigravityUsageProbeError("agy usage timed out") from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[:240]
            raise AntigravityUsageProbeError(
                f"agy usage exited {proc.returncode}: {err}"
            )
        raw = (proc.stdout or "").strip()
        if not raw:
            raise AntigravityUsageProbeError("agy usage returned empty stdout")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AntigravityUsageProbeError(
                f"agy usage returned invalid JSON: {raw[:160]}"
            ) from exc
        return parse_antigravity_usage(payload, model=model)
