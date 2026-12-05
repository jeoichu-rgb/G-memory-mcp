"""Thunder instance lifecycle and per-conversation llama.cpp slot persistence."""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shlex
from uuid import uuid4

import httpx

MODEL_ROUTE = "openrouter:OmniDimen-e"
MODEL_ID = "OmniDimen-e"
CONTEXT_TOKENS = 131072
API = "https://api.thundercompute.com:8443/v1"
PORT = 18081
log = logging.getLogger(__name__)

PREPARE_VISION = r"""
set -eu
cd "$HOME/omnidimen-test"
file=mmproj-F16.gguf
sha=1ce568c5d15874782025f5d1e9a55e41abd55c902fa2e31b180bc03aadbb0d6d
exec 9>.palace-vision.lock
flock 9
verify() { printf '%s  %s\n' "$sha" "$1" | sha256sum -c --status; }
if test -f "$file" && verify "$file"; then
    exit
fi
trap 'rm -f -- "$file.part"' EXIT
curl -fsSL --retry 2 --retry-max-time 260 --connect-timeout 12 --max-time 260 \
    https://huggingface.co/OmniDimen/OmniDimen-e-GGUF/resolve/main/mmproj-F16.gguf \
    -o "$file.part"
verify "$file.part"
mv -f -- "$file.part" "$file"
"""

# Older Q8 snapshots need the vision file before switching their server.
START_SERVER = r"""
set -eu
root=$HOME/omnidimen-test
mkdir -p "$root/palace-slots"
chmod 700 "$root/palace-slots"
cd "$root"
test -s OmniDimen-e-Q8_0.gguf
test -s mmproj-F16.gguf
exec 9>.palace-server.lock
flock 9
pid=$(cat palace-server.pid 2>/dev/null || true)
is_palace_server() {
    grep -azFxq -- "$root/OmniDimen-e-Q8_0.gguf" "/proc/$pid/cmdline" 2>/dev/null &&
        grep -azFxq -- "$root/palace-slots" "/proc/$pid/cmdline" 2>/dev/null
}
if is_palace_server; then
    if grep -azFxq -- "$root/mmproj-F16.gguf" "/proc/$pid/cmdline"; then
        exit
    fi
    kill -TERM "$pid"
    for attempt in $(seq 1 40); do
        is_palace_server || break
        sleep 0.25
    done
    if is_palace_server; then
        exit 1
    fi
elif curl -fsS --max-time 2 http://127.0.0.1:18081/health >/dev/null 2>&1; then
    exit 1
fi
run=$root/runtime
lib=$run/noble/usr/lib/x86_64-linux-gnu
bin=$run/llama-b13004
cuda=$run/cudart-llama-b13004-bin-ubuntu-cuda-12.8-x64
cd "$bin"
nohup "$lib/ld-linux-x86-64.so.2" --library-path "$lib:$bin:$cuda" ./llama-server \
    -m "$root/OmniDimen-e-Q8_0.gguf" --alias OmniDimen-e -c 131072 -np 1 -ngl all \
    --mmproj "$root/mmproj-F16.gguf" \
    -fa on -ctk q8_0 -ctv q8_0 --jinja --slot-save-path "$root/palace-slots" \
    --host 127.0.0.1 --port 18081 > "$root/palace-server.log" 2>&1 < /dev/null 9>&- &
echo "$!" > "$root/palace-server.pid"
"""


class ThunderGPU:
    def __init__(self, state_dir):
        self.directory = Path(state_dir)
        self.path = self.directory / "state.json"
        self.key = self.directory / "ssh_key"
        self.socket = self.directory / "llama.sock"
        self.lock = asyncio.Lock()
        self.status = "off"
        self.active_session = None
        self.tunnel = None
        self.target = None
        self.state = None

    @property
    def configured(self):
        return bool(os.getenv("PALACE_THUNDER_API_TOKEN", "").strip())

    @property
    def allocated(self):
        return bool(self.state and self.state.get("uuid"))

    async def refresh_status(self):
        if not self.configured or self.lock.locked():
            return
        async with self.lock:
            state = self._load()
            if state.get("pending_snapshot"):
                self.status = "error"
            elif state.get("uuid"):
                instance = self._find_instance(await self._instances(), state["uuid"])
                self.status = ("on" if instance and instance.get("status", "").upper() == "RUNNING"
                               else "error" if instance else "off")

    def _load(self):
        if not self.configured:
            raise RuntimeError("尚未绑定 Thunder API")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state is None:
            try:
                self.state = json.loads(self.path.read_text())
            except FileNotFoundError:
                self.state = {
                    "snapshot": os.getenv(
                        "PALACE_THUNDER_SNAPSHOT", "palace-27b-q8-128k"),
                    "slots": {},
                }
        return self.state

    def _save(self):
        temp = self.path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(self.state, file)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(self.path)

    async def _api(self, method, path, body=None):
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.request(
                method, API + path, json=body, headers={
                    "Authorization": "Bearer " + os.environ["PALACE_THUNDER_API_TOKEN"].strip(),
                })
        response.raise_for_status()
        return response.json() if response.content else None

    async def _instances(self, refresh_ips=False):
        query = "?update_ips=true" if refresh_ips else ""
        entries = await self._api("GET", "/instances/list" + query)
        if isinstance(entries, dict):
            return [{**row, "id": identifier} for identifier, row in entries.items()]
        return entries

    async def _snapshots(self):
        return await self._api("GET", "/snapshots/list")

    @staticmethod
    def _find_instance(instances, uuid):
        if not uuid:
            return None
        rows = instances.values() if isinstance(instances, dict) else instances
        return next((row for row in rows if row.get("uuid") == uuid), None)

    async def _run(self, *command, input_text=None, timeout=40):
        proc = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, _ = await asyncio.wait_for(
                proc.communicate(input_text.encode() if input_text is not None else None), timeout)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode:
            raise RuntimeError(f"{command[0]} exited {proc.returncode}")
        return out

    def _ssh(self, instance):
        address = str(ipaddress.ip_address(instance["ip"]))
        port = str(int(instance["port"]))
        return [
            "ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10",
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=20",
            "-o", f"HostKeyAlias=thunder-{instance['uuid']}",
            "-o", f"UserKnownHostsFile={self.directory / 'known_hosts'}",
            "-i", str(self.key), "-p", port, "ubuntu@" + address,
        ]

    async def _connect(self, instance):
        if not self.key.exists():
            await self._run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key))
        pub = (await self._run("ssh-keygen", "-y", "-f", str(self.key))).decode().strip()
        ssh = self._ssh(instance)
        try:
            await self._run(*ssh, "true", timeout=15)
        except RuntimeError:
            await self._api("POST", f"/instances/{instance['id']}/add_key", {"public_key": pub})
            for retry in range(12):
                try:
                    await self._run(*ssh, "true", timeout=15)
                    break
                except RuntimeError:
                    if retry == 11:
                        raise
                    await asyncio.sleep(3)
        try:
            await self._run(*ssh, "bash -s", input_text=PREPARE_VISION, timeout=310)
        except (RuntimeError, asyncio.TimeoutError) as exc:
            raise RuntimeError("Thunder 上的 OmniDimen 视觉文件下载或校验失败") from exc
        await self._run(*ssh, "bash -s", input_text=START_SERVER, timeout=20)
        await self._disconnect()
        self.socket.unlink(missing_ok=True)
        # OpenSSH local options must precede the destination.
        self.tunnel = await asyncio.create_subprocess_exec(
            *ssh[:-1], "-NT", "-L", f"{self.socket}:127.0.0.1:{PORT}", ssh[-1],
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.target = instance
        for _ in range(75):
            if self.tunnel.returncode is not None:
                break
            try:
                result = await self._llama("GET", "/health")
                if result.get("status") == "ok":
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(2)
        raise RuntimeError("Thunder 上的 Q8 模型未能启动")

    async def _disconnect(self):
        if self.tunnel and self.tunnel.returncode is None:
            self.tunnel.terminate()
            await self.tunnel.wait()
        self.tunnel = None
        self.target = None

    def client(self):
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.socket)),
            base_url="http://llama", timeout=httpx.Timeout(420, connect=10),
        )

    async def _llama(self, method, path, body=None):
        async with self.client() as client:
            response = await client.request(method, path, json=body)
        response.raise_for_status()
        return response.json()

    async def start(self):
        """Called under lock. One paid instance is owned by this controller."""
        state = self._load()
        if state.get("pending_snapshot"):
            raise RuntimeError("待完成关机快照，请先再次执行关机")
        if self.tunnel and self.tunnel.returncode is None:
            try:
                if (await self._llama("GET", "/health")).get("status") == "ok":
                    self.status = "on"
                    return
            except httpx.HTTPError:
                pass
        self.status = "starting"
        try:
            instance = self._find_instance(await self._instances(), state.get("uuid"))
            if instance is None:
                if state.get("instance_creation_pending"):
                    raise RuntimeError("Thunder 上次创建结果不明，请先核对控制台以免重复租机")
                snapshots = await self._snapshots()
                snapshot = next((row for row in snapshots if
                                 row["name"] == state["snapshot"] and row["status"].upper() == "READY"), None)
                if not snapshot:
                    raise RuntimeError("Thunder 快照尚未就绪")
                state["instance_creation_pending"] = True
                self._save()
                try:
                    created = await self._api("POST", "/instances/create", {
                        "template": snapshot["name"], "gpu_type": "a6000",
                        "num_gpus": 1, "cpu_cores": 6,
                        "disk_size_gb": max(100, snapshot["minimumDiskSizeGb"]),
                    })
                except httpx.HTTPStatusError as error:
                    if 400 <= error.response.status_code < 500:
                        state.pop("instance_creation_pending", None)
                        self._save()
                    raise
                state["uuid"] = created["uuid"]
                state.pop("instance_creation_pending", None)
                self._save()
                self.active_session = None
            for _ in range(110):
                if instance and instance.get("status", "").upper() == "RUNNING" and instance.get("ip"):
                    break
                await asyncio.sleep(5)
                instance = self._find_instance(await self._instances(True), state["uuid"])
            else:
                raise RuntimeError("Thunder 实例未就绪，请检查控制台")
            await self._connect(instance)
            self.active_session = None
            self.status = "on"
        except BaseException:
            self.status = "error"
            raise

    async def select_session(self, session_id):
        if self.active_session == session_id:
            return
        await self.save_slot()
        filename = self.state["slots"].get(session_id)
        if filename:
            try:
                await self._llama("POST", "/slots/0?action=restore", {"filename": filename})
            except httpx.HTTPError:
                log.warning("Thunder KV cache restore failed; rebuilding from transcript")
                self.state["slots"].pop(session_id, None)
                self._save()
                filename = None
        if not filename:
            await self._llama("POST", "/slots/0?action=erase")
        self.active_session = session_id

    async def save_slot(self):
        if not self.active_session:
            return
        slots = self.state["slots"]
        name = hashlib.sha256(self.active_session.encode()).hexdigest()[:16]
        name += "-" + uuid4().hex + ".bin"
        result = await self._llama("POST", "/slots/0?action=save", {"filename": name})
        if not result.get("n_saved"):
            return
        old = slots.pop(self.active_session, None)
        slots[self.active_session] = name
        evicted = [old] if old else []
        if len(slots) > 5:
            evicted.append(slots.pop(next(iter(slots))))
        self._save()
        for filename in evicted:
            if re.fullmatch(r"[a-f0-9]{16}-[a-f0-9]{32}\.bin", filename):
                await self._run(*self._ssh(self.target),
                                "cd ~/omnidimen-test/palace-slots && rm -f -- " + shlex.quote(filename))

    async def stop(self):
        state = self._load()
        instance = self._find_instance(await self._instances(), state.get("uuid"))
        if instance is None:
            if state.get("instance_creation_pending"):
                raise RuntimeError("有未确认的 Thunder 创建请求，请检查控制台")
            self.status = "off"
            return
        if instance.get("status", "").upper() != "RUNNING":
            raise RuntimeError("实例还未就绪，暂不能保存快照")
        self.status = "saving"
        try:
            pending = state.get("pending_snapshot")
            if not pending:
                if self.active_session:
                    if not self.target:
                        await self._connect(instance)
                    await self.save_slot()
                pending = "palace-q8-" + uuid4().hex[:12]
                state["pending_snapshot"] = pending
                self._save()
                try:
                    await self._api("POST", "/snapshots/create", {
                        "instanceId": str(instance["id"]), "name": pending,
                    })
                except httpx.HTTPStatusError as error:
                    if 400 <= error.response.status_code < 500:
                        state.pop("pending_snapshot", None)
                        self._save()
                    raise
            for _ in range(150):
                snapshots = await self._snapshots()
                snapshot = next((s for s in snapshots if s["name"] == pending), None)
                if snapshot and snapshot["status"].upper() == "READY":
                    break
                if snapshot and snapshot["status"].upper() == "FAILED":
                    state.pop("pending_snapshot", None)
                    self._save()
                    raise RuntimeError("Thunder 快照失败，实例已保留")
                await asyncio.sleep(4)
            else:
                raise RuntimeError("Thunder 快照尚未就绪，实例已保留")
            previous = state.get("previous_snapshot", state["snapshot"])
            state["previous_snapshot"] = previous
            state["snapshot"] = pending
            self._save()
            await self._api("POST", f"/instances/{instance['id']}/delete")
            for _ in range(24):
                if self._find_instance(await self._instances(), state["uuid"]) is None:
                    break
                await asyncio.sleep(5)
            else:
                raise RuntimeError("Thunder 尚未确认实例已释放")
            await self._disconnect()
            self.active_session = None
            state.pop("uuid", None)
            state.pop("pending_snapshot", None)
            state.pop("previous_snapshot", None)
            self._save()
            self.status = "off"
            if previous != pending and re.fullmatch(r"palace-q8-[a-f0-9]{12}", previous):
                old = next((row for row in snapshots if row["name"] == previous), None)
                if old:
                    try:
                        await self._api("DELETE", f"/snapshots/{old['id']}")
                    except httpx.HTTPError:
                        log.warning("Could not delete previous Palace snapshot")
        except BaseException:
            self.status = "error"
            raise
