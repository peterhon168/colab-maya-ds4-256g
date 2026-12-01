"""Colab OAuth bridge, G4-safe runtime allocator, read-only attach probe, deploy & cmd runner."""

from __future__ import annotations

import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config_store import (
    CONFIG_DIR,
    REPO_ROOT,
    ConfigStore,
    LogBroker,
    MODES_BY_ID,
    mask_url,
    resolve_mode_env,
)
from .engine_proxy import EngineProxyServer, fetch_engine_telemetry

SINGLE_SHAPE_GPUS = frozenset({"g4", "h100", "l4"})
HIGH_MEM_GPUS = frozenset({"a100"})
SUPPORTED_GPUS = frozenset({"g4", "a100", "h100", "l4", "t4"})

PROBE_MARKER = "STUDIO_PROBE_JSON:"
BRIDGE_MARKER = "STUDIO_BRIDGE_JSON:"
TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")

_BRIDGE_HELPER_SCRIPT = r'''
import json, os, sys, time, urllib.request, uuid
from importlib import resources

def _sync_proxies():
    try:
        proxies = urllib.request.getproxies()
        for k in ("http", "https"):
            if proxies.get(k):
                os.environ.setdefault(f"{k}_proxy", proxies[k])
                os.environ.setdefault(f"{k.upper()}_PROXY", proxies[k])
    except Exception:
        pass
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

_sync_proxies()

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from colab_cli.auth import PUBLIC_SCOPES, TOKEN_CONFIG_PATH, REMOTE_REDIRECT_URI
from colab_cli.common import state
from colab_cli.client import Accelerator, Variant, Shape, resolve_assign_shape, PostAssignmentResponse, ColabRequestError
from colab_cli.state import SessionState

PKCE_VERIFIER_PATH = os.path.expanduser("~/.config/colab-cli/pkce_verifier.txt")
ACCOUNT_PROFILE_CACHE_PATH = os.path.expanduser("~/.config/colab-cli/account_profile.json")
SINGLE_SHAPE_VALUES = frozenset({"G4", "H100", "L4"})

def emit(obj):
    print("STUDIO_BRIDGE_JSON:" + json.dumps(obj, ensure_ascii=False), flush=True)

def load_client_config():
    cfg_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            return json.load(f)
    res = resources.files("colab_cli").joinpath("oauth_config.json")
    return json.loads(res.read_text(encoding="utf-8"))

def has_valid_token():
    if not os.path.exists(TOKEN_CONFIG_PATH):
        return False
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_CONFIG_PATH, PUBLIC_SCOPES)
        if creds and creds.valid:
            return True
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(TOKEN_CONFIG_PATH, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
            return True
    except Exception:
        return False
    return False

def clear_local_session_store():
    try:
        existing = state.store.list()
        if isinstance(existing, list):
            for s in existing:
                state.store.remove(s.name)
        elif isinstance(existing, dict):
            for name in list(existing.keys()):
                state.store.remove(name)
    except Exception:
        pass
    state._client = None
    state._sessions = None

def get_account_email():
    if not os.path.exists(TOKEN_CONFIG_PATH):
        return ""
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_CONFIG_PATH, PUBLIC_SCOPES)
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(TOKEN_CONFIG_PATH, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        tok_fp = (creds.refresh_token or creds.token or "")[-20:]
        if tok_fp and os.path.exists(ACCOUNT_PROFILE_CACHE_PATH):
            try:
                with open(ACCOUNT_PROFILE_CACHE_PATH, "r", encoding="utf-8") as cf:
                    cached = json.load(cf)
                if cached.get("fp") == tok_fp and cached.get("email"):
                    return str(cached["email"])
            except Exception:
                pass
        if creds and creds.token:
            r = requests.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {creds.token}"},
                timeout=6,
            )
            if r.status_code == 200:
                email = str(r.json().get("email") or "").strip()
                if email and tok_fp:
                    os.makedirs(os.path.dirname(ACCOUNT_PROFILE_CACHE_PATH), exist_ok=True)
                    with open(ACCOUNT_PROFILE_CACHE_PATH, "w", encoding="utf-8") as cf:
                        json.dump({"fp": tok_fp, "email": email}, cf)
                return email
    except Exception:
        pass
    return ""

def safe_sync_sessions():
    for attempt in range(3):
        try:
            return state.sync_sessions()
        except Exception:
            if attempt == 2:
                cached = {s.name: s for s in state.store.list()}
                return cached, []
            time.sleep(1.0)

def cmd_auth_status():
    if not has_valid_token():
        emit({"ok": True, "logged_in": False, "email": "", "paid_balance": None, "burn_rate_hourly": None, "active_assignments": 0, "sessions": []})
        return
    try:
        info = state.client.get_consumption_user_info()
        local_sessions, assignments = safe_sync_sessions()
        name_by_ep = {s.endpoint: s.name for s in local_sessions.values()}
        sess_list = []
        for a in assignments:
            sess_list.append({
                "name": name_by_ep.get(a.endpoint, "colab-vm"),
                "endpoint": a.endpoint,
                "accelerator": a.accelerator.value,
                "variant": a.variant.name,
                "shape": a.machine_shape.name,
            })
        emit({
            "ok": True,
            "logged_in": True,
            "email": get_account_email(),
            "paid_balance": round(float(info.paid_compute_units_balance), 2),
            "burn_rate_hourly": round(float(info.consumption_rate_hourly), 2),
            "active_assignments": int(info.assignments_count),
            "sessions": sess_list,
        })
    except Exception as e:
        emit({"ok": False, "logged_in": True, "email": get_account_email(), "error": str(e), "sessions": []})

def cmd_auth_url():
    cfg = load_client_config()
    flow = InstalledAppFlow.from_client_config(cfg, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    auth_url, _ = flow.authorization_url(prompt="select_account consent", token_usage="remote")
    os.makedirs(os.path.dirname(PKCE_VERIFIER_PATH), mode=0o700, exist_ok=True)
    if getattr(flow, "code_verifier", None):
        with open(PKCE_VERIFIER_PATH, "w", encoding="utf-8") as f:
            f.write(flow.code_verifier)
        os.chmod(PKCE_VERIFIER_PATH, 0o600)
    emit({"ok": True, "auth_url": auth_url})

def cmd_auth_code(code_raw):
    try:
        cfg = load_client_config()
        flow = InstalledAppFlow.from_client_config(cfg, PUBLIC_SCOPES)
        flow.redirect_uri = REMOTE_REDIRECT_URI
        if os.path.exists(PKCE_VERIFIER_PATH):
            with open(PKCE_VERIFIER_PATH, "r", encoding="utf-8") as f:
                flow.code_verifier = f.read().strip()
        flow.fetch_token(code=code_raw.strip())
        creds = flow.credentials
        clear_local_session_store()
        for p in (ACCOUNT_PROFILE_CACHE_PATH, PKCE_VERIFIER_PATH):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        os.makedirs(os.path.dirname(TOKEN_CONFIG_PATH), mode=0o700, exist_ok=True)
        with open(TOKEN_CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        os.chmod(TOKEN_CONFIG_PATH, 0o600)
        cmd_auth_status()
    except Exception as e:
        emit({"ok": False, "logged_in": False, "error": str(e)})

def cmd_auth_logout():
    clear_local_session_store()
    for p in (TOKEN_CONFIG_PATH, PKCE_VERIFIER_PATH, ACCOUNT_PROFILE_CACHE_PATH):
        if os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass
    emit({"ok": True, "logged_in": False, "email": ""})

def cmd_ensure_session(session_name, gpu_type):
    if not has_valid_token():
        emit({"ok": False, "error": "尚未登录 Google Colab CLI"})
        return
    gpu_norm = (gpu_type or "G4").strip().upper()
    accel_map = {
        "G4": Accelerator.G4,
        "A100": Accelerator.A100,
        "H100": Accelerator.H100,
        "L4": Accelerator.L4,
        "T4": Accelerator.T4,
    }
    accel = accel_map.get(gpu_norm, Accelerator.G4)
    local_sessions, assignments = safe_sync_sessions()
    target = local_sessions.get(session_name)
    if target is None and assignments:
        for a in assignments:
            if a.accelerator.value.upper() == accel.value.upper():
                target = SessionState(
                    name=session_name,
                    token=a.runtime_proxy_info.token,
                    url=a.runtime_proxy_info.url,
                    endpoint=a.endpoint,
                    token_expires_at=a.runtime_proxy_info.expires_at(),
                    variant=Variant.GPU.value,
                    accelerator=a.accelerator.value,
                    machine_shape=Shape.HIGH_RAM.name if a.machine_shape == Shape.HIGH_RAM else Shape.STANDARD.name,
                )
                state.store.add(target)
                break
    if target is not None and (target.accelerator or "").strip().upper() == accel.value.upper():
        base = target.url.rstrip("/")
        hdrs = {
            "Accept": "application/json",
            "X-Colab-Client-Agent": "colab-cli",
            "X-Colab-Runtime-Proxy-Token": target.token,
            "Authorization": f"Bearer {target.token}",
        }
        try:
            r = requests.get(f"{base}/api/kernels", headers=hdrs, params={"authuser": "0", "colab-runtime-proxy-token": target.token}, timeout=8)
            if r.status_code == 200:
                emit({"ok": True, "reused": True, "session": session_name, "accelerator": target.accelerator})
                return
        except Exception:
            pass

    if target is not None:
        try:
            state.client.unassign(target.endpoint)
        except Exception:
            pass
        try:
            state.prune_session(target.name)
        except Exception:
            pass

    # Hard guard: SINGLE_SHAPE_GPUS (G4, H100, L4) must NEVER send Shape.HIGH_RAM
    if accel.value.upper() in SINGLE_SHAPE_VALUES:
        shape = None
    elif accel == Accelerator.A100:
        shape = resolve_assign_shape(accel, high_mem=True)
    else:
        shape = None

    try:
        res = state.client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=accel, shape=shape)
    except ColabRequestError as req_err:
        if shape is not None and getattr(getattr(req_err, "response", None), "status_code", None) == 400:
            shape = None
            res = state.client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=accel, shape=None)
        else:
            emit({"ok": False, "error": str(req_err)})
            return

    if isinstance(res, PostAssignmentResponse):
        token = res.runtime_proxy_info.token
        url = res.runtime_proxy_info.url
        endpoint = res.endpoint
        exp = res.runtime_proxy_info.expires_at()
    else:
        token = res.runtime_proxy_info.token if hasattr(res, "runtime_proxy_info") else getattr(res, "runtime_proxy_token", "")
        url = res.runtime_proxy_info.url if hasattr(res, "runtime_proxy_info") else ""
        endpoint = res.endpoint
        exp = res.runtime_proxy_info.expires_at() if hasattr(res, "runtime_proxy_info") else None

    s = SessionState(
        name=session_name,
        token=token,
        url=url,
        endpoint=endpoint,
        token_expires_at=exp,
        variant=Variant.GPU.value,
        accelerator=accel.value,
        machine_shape=Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name,
    )
    state.store.add(s)

    base = s.url.rstrip("/")
    hdrs = {
        "Accept": "application/json",
        "X-Colab-Client-Agent": "colab-cli",
        "X-Colab-Runtime-Proxy-Token": s.token,
        "Authorization": f"Bearer {s.token}",
    }
    deadline = time.time() + 50
    while time.time() < deadline:
        try:
            r = requests.get(f"{base}/api/kernels", headers=hdrs, params={"authuser": "0", "colab-runtime-proxy-token": s.token}, timeout=6)
            if r.status_code == 200:
                break
        except Exception:
            pass
        time.sleep(2.0)
    emit({"ok": True, "reused": False, "session": session_name, "accelerator": accel.value})

def cmd_stop_session(session_name):
    if not has_valid_token():
        emit({"ok": False, "error": "尚未登录 Google Colab CLI"})
        return
    try:
        local_sessions, assignments = safe_sync_sessions()
        stopped = 0
        s = local_sessions.get(session_name)
        if s is not None:
            try:
                state.client.unassign(s.endpoint)
                stopped += 1
            except Exception:
                pass
            try:
                state.store.remove(s.name)
            except Exception:
                pass
        elif assignments:
            for a in assignments:
                try:
                    state.client.unassign(a.endpoint)
                    stopped += 1
                except Exception:
                    pass
        emit({"ok": True, "stopped_count": stopped, "session": session_name})
    except Exception as e:
        emit({"ok": False, "error": str(e)})

cmd = sys.argv[1]
if cmd == "auth_status":
    cmd_auth_status()
elif cmd == "auth_url":
    cmd_auth_url()
elif cmd == "auth_code":
    cmd_auth_code(sys.argv[2])
elif cmd == "auth_logout":
    cmd_auth_logout()
elif cmd == "ensure_session":
    cmd_ensure_session(sys.argv[2], sys.argv[3])
elif cmd == "stop_session":
    cmd_stop_session(sys.argv[2])
'''

_REMOTE_ATTACH_PROBE_PY = r'''
import glob, json, os, re, shutil, subprocess, urllib.request

result = {
    "gpu_name": "",
    "processes": {
        "maya_alive": False,
        "strata_alive": False,
        "cloudflared_alive": False,
        "hf_ro_fuse_alive": False,
        "gcsfuse_alive": False,
        "engine_alive": False,
    },
    "mounts": {
        "hf_fuse": False,
        "gcsfuse": False,
        "local_scratch": False,
    },
    "tunnel_url": "",
    "local_health": None,
    "maya_log_tail": [],
    "vm_region": {},
}

try:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=8,
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if lines:
        result["gpu_name"] = lines[0]
except Exception:
    pass

try:
    for ent in os.listdir("/proc"):
        if not ent.isdigit():
            continue
        try:
            raw = open(f"/proc/{ent}/cmdline", "rb").read()
        except Exception:
            continue
        if not raw:
            continue
        cmd = " ".join(a.decode("utf-8", "ignore") for a in raw.split(b"\x00") if a)
        if not cmd:
            continue
        if ("maya.py" in cmd or "maya-ds4" in cmd or "serve/server.py" in cmd) and "--engine strata" not in cmd:
            result["processes"]["maya_alive"] = True
        if "--engine strata" in cmd or re.search(r"(^|/|\s)strata(\s|$)", cmd):
            result["processes"]["strata_alive"] = True
        if "cloudflared" in cmd:
            result["processes"]["cloudflared_alive"] = True
        if "hf_ro_fuse" in cmd:
            result["processes"]["hf_ro_fuse_alive"] = True
        if "gcsfuse" in cmd:
            result["processes"]["gcsfuse_alive"] = True
except Exception:
    pass

result["processes"]["engine_alive"] = bool(
    result["processes"]["maya_alive"] or result["processes"]["strata_alive"]
)

mount_points = set()
try:
    with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as mf:
        for ln in mf:
            parts = ln.split()
            if len(parts) >= 2:
                mount_points.add(parts[1])
except Exception:
    pass

result["mounts"]["hf_fuse"] = ("/mnt/hf" in mount_points) or os.path.ismount("/mnt/hf")
result["mounts"]["gcsfuse"] = ("/mnt/gcs" in mount_points) or os.path.ismount("/mnt/gcs")
scratch_ok = ("/mnt/local-scratch" in mount_points) or os.path.isdir("/mnt/local-scratch")
result["mounts"]["local_scratch"] = scratch_ok
if scratch_ok:
    try:
        result["mounts"]["scratch_free"] = f"{round(shutil.disk_usage('/mnt/local-scratch').free / (1024**3), 1)} GB"
    except Exception:
        pass
try:
    result["mounts"]["shm"] = f"{round(shutil.disk_usage('/dev/shm').total / (1024**3), 1)} GB"
except Exception:
    pass
try:
    result["mounts"]["root_free"] = f"{round(shutil.disk_usage('/').free / (1024**3), 1)} GB"
except Exception:
    pass

rx = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
candidates = [
    "/content/project-maya/cloudflared.log",
    "/tmp/cloudflared.log",
    "/content/cloudflared.log",
]
for extra in sorted(glob.glob("/content/**/cloudflared*.log", recursive=True)):
    if extra not in candidates:
        candidates.append(extra)
found_urls = []
for log_file in candidates:
    if os.path.isfile(log_file):
        try:
            txt = open(log_file, "r", encoding="utf-8", errors="replace").read()
            found_urls.extend(rx.findall(txt))
        except Exception:
            pass
if found_urls:
    result["tunnel_url"] = found_urls[-1]

for port in (8000, 18181):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.5) as resp:
            if resp.status == 200:
                result["local_health"] = json.loads(resp.read().decode("utf-8", "replace"))
                break
    except Exception:
        pass

if os.path.isfile("/content/project-maya/maya-ds4.log"):
    try:
        with open("/content/project-maya/maya-ds4.log", "r", encoding="utf-8", errors="replace") as mf:
            result["maya_log_tail"] = [ln.rstrip() for ln in mf.readlines()[-30:]]
    except Exception:
        pass

try:
    with urllib.request.urlopen("https://ipinfo.io/json", timeout=3) as _r:
        _loc = json.loads(_r.read().decode("utf-8", "replace"))
    if isinstance(_loc, dict) and _loc.get("country"):
        result["vm_region"] = {k: str(_loc.get(k) or "").strip() for k in ("city", "region", "country")}
except Exception:
    pass

print("STUDIO_PROBE_JSON:" + json.dumps(result, ensure_ascii=False))
'''


def _sync_macos_system_proxies_to_env() -> None:
    """Sync macOS/OS proxy configuration into process env for Colab & HTTPS requests."""
    try:
        proxies = urllib.request.getproxies()
        for k in ("http", "https"):
            val = proxies.get(k)
            if val:
                os.environ.setdefault(f"{k}_proxy", val)
                os.environ.setdefault(f"{k.upper()}_PROXY", val)
    except Exception:
        pass
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")


def _extract_marked_json(stdout: str, marker: str) -> dict[str, Any] | None:
    """Extract JSON payload emitted after a line marker, falling back to last JSON object line."""
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        if marker in s:
            raw = s.split(marker, 1)[1].strip()
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return None


def _python_has_colab_cli(py_bin: str) -> bool:
    if not py_bin or not os.path.isfile(py_bin):
        return False
    try:
        r = subprocess.run(
            [py_bin, "-c", "import colab_cli"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.returncode == 0
    except Exception:
        return False


def _discover_colab_toolchain() -> tuple[str | None, str | None]:
    """Locate `colab` CLI binary and a Python interpreter capable of importing `colab_cli`."""
    candidates = [
        shutil.which("colab"),
        str(Path.home() / ".local" / "bin" / "colab"),
        "/opt/homebrew/bin/colab",
        "/usr/local/bin/colab",
    ]
    colab_bin: str | None = None
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            colab_bin = cand
            break

    colab_python: str | None = None
    if _python_has_colab_cli(sys.executable):
        colab_python = sys.executable

    if colab_python is None and colab_bin is not None:
        try:
            with open(colab_bin, "r", encoding="utf-8", errors="ignore") as fh:
                first_line = fh.readline().strip()
            if first_line.startswith("#!"):
                shebang = first_line[2:].strip().split()
                if shebang:
                    py_cand = shebang[1] if shebang[0].endswith("/env") and len(shebang) > 1 else shebang[0]
                    if _python_has_colab_cli(py_cand):
                        colab_python = py_cand
        except OSError:
            pass

    if colab_python is None:
        uv_py = Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "bin" / "python"
        if _python_has_colab_cli(str(uv_py)):
            colab_python = str(uv_py)

    return colab_bin, colab_python


def _fmt_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{max(1, sec)}s"
    if sec < 3600:
        m, s = divmod(sec, 60)
        return f"{m}m {s:02d}s"
    h, rem = divmod(sec, 3600)
    return f"{h}h {rem // 60:02d}m"


def _parse_maya_warmup_lines(lines: list[str], ram_track: dict[str, float]) -> dict[str, Any] | None:
    """Parse latest VRAM/RAM expert loading or initialization progress from maya-ds4.log."""
    last_ram: re.Match[str] | None = None
    last_vram: re.Match[str] | None = None
    last_start_sec: int | None = None
    for ln in lines:
        s = (ln or "").strip()
        if not s:
            continue
        m_ram = re.search(r"ds4:\s*copying experts\s*(\d+)\s*/\s*(\d+)\s*\(([^)]+)\)", s)
        if m_ram:
            last_ram = m_ram
        m_vram = re.search(r"ds4:\s*experts\s*(\d+)\s*/\s*(\d+)\s*\(([^)]+)\)", s)
        if m_vram:
            last_vram = m_vram
        m_start = re.search(r"\[maya\]\s*still starting\s*\((\d+)\s*s\)", s)
        if m_start:
            last_start_sec = int(m_start.group(1))

    wait_suffix = f" · 已等待 {last_start_sec}s" if last_start_sec is not None else ""

    # 严格按阶段优先级返回：RAM 拷贝 > VRAM 装载 > 初始化心跳，避免每 20s 一次的 still starting 心跳倒退覆盖真实专家进度
    # sub_percent 统一映射为第 6 步整体完成度 (0..100%，由总进度 56%..100% 单调线性映射)，避免切到 RAM 阶段时进度条先满再倒退归零
    if last_ram is not None:
        x = int(last_ram.group(1))
        y = max(1, int(last_ram.group(2)))
        info = last_ram.group(3)
        frac = min(1.0, x / y)
        pct = round(74.0 + 25.0 * frac, 1)
        ram_pct = round(100.0 * frac, 1)
        step_sub = round(max(0.0, min(99.0, ((pct - 56.0) / 44.0) * 100.0)), 1)
        now = time.monotonic()
        if "x0" not in ram_track:
            ram_track["x0"] = float(x)
            ram_track["t0"] = now
        dt = now - ram_track.get("t0", now)
        dx = x - ram_track.get("x0", float(x))
        if dx > 0 and dt > 3.0:
            rate = dx / dt
            rem_s = max(5.0, (y - x) / rate + 15.0)
        else:
            rem_s = max(10.0, (1.0 - frac) * 620.0 + 15.0)
        return {
            "percent": pct,
            "sub_percent": step_sub,
            "label": f"正在装入 RAM 专家权重 ({ram_pct:.0f}%)",
            "detail": f"RAM 专家: {x:,} / {y:,} ({info}){wait_suffix}",
            "eta_text": f"预计剩余 ~{_fmt_duration(rem_s)}",
        }

    if last_vram is not None:
        x = int(last_vram.group(1))
        y = max(1, int(last_vram.group(2)))
        info = last_vram.group(3)
        frac = min(1.0, x / y)
        pct = round(59.0 + 15.0 * frac, 1)
        vram_pct = round(100.0 * frac, 1)
        step_sub = round(max(0.0, min(99.0, ((pct - 56.0) / 44.0) * 100.0)), 1)
        rem_s = max(15.0, (1.0 - frac) * 260.0 + 580.0)
        return {
            "percent": pct,
            "sub_percent": step_sub,
            "label": f"正在装入 VRAM 专家权重 ({vram_pct:.0f}%)",
            "detail": f"VRAM 专家: {x:,} / {y:,} ({info}){wait_suffix}",
            "eta_text": f"VRAM 装入中 · 预计总剩余 ~{_fmt_duration(rem_s)}",
        }

    if last_start_sec is not None:
        pct = round(min(58.8, 56.0 + last_start_sec / 65.0), 1)
        step_sub = round(max(2.0, min(10.0, ((pct - 56.0) / 44.0) * 100.0)), 1)
        return {
            "percent": pct,
            "sub_percent": step_sub,
            "label": f"引擎正在初始化与校验分片 ({last_start_sec}s)...",
            "detail": "校验 GGUF 索引并分配 96GB 显存空间",
            "eta_text": "权重装载阶段预计 ~14–18 分钟",
        }
    return None


_COUNTRY_ZH_MAP: dict[str, str] = {
    "US": "美国",
    "NL": "荷兰",
    "IN": "印度",
    "BE": "比利时",
    "DE": "德国",
    "GB": "英国",
    "JP": "日本",
    "SG": "新加坡",
    "TW": "中国台湾",
    "FR": "法国",
    "CA": "加拿大",
    "AU": "澳大利亚",
    "FI": "芬兰",
    "CH": "瑞士",
    "PL": "波兰",
    "KR": "韩国",
    "BR": "巴西",
}


def _country_flag(code: str) -> str:
    """Convert a 2-letter ISO country code into its Unicode flag emoji."""
    cc = (code or "").strip().upper()
    if len(cc) == 2 and cc.isascii() and cc.isalpha():
        return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in cc)
    return "🌐"


def _format_vm_region(loc: Any) -> dict[str, Any]:
    """Normalize non-sensitive Colab VM city/region/country metadata for UI badges and logs."""
    if not isinstance(loc, dict):
        return {}
    country = str(loc.get("country") or "").strip().upper()
    if not country:
        return {}
    city = str(loc.get("city") or "").strip()
    region = str(loc.get("region") or "").strip()
    flag = _country_flag(country)
    country_zh = _COUNTRY_ZH_MAP.get(country, country)
    is_us = country == "US"
    short_label = f"{flag} {country_zh} · {city}" if city else f"{flag} {country_zh}"
    short_label_en = f"{flag} {country} · {city}" if city else f"{flag} {country}"
    full_label = ", ".join(p for p in (city, region, country) if p)
    return {
        "country": country,
        "country_zh": country_zh,
        "city": city,
        "region": region,
        "flag": flag,
        "is_us": is_us,
        "short_label": short_label,
        "short_label_en": short_label_en,
        "full_label": full_label,
    }


def _is_retryable_assign_error(err: str) -> bool:
    """Return True when Colab allocation failure looks like transient capacity/timeout rather than a hard error."""
    msg = (err or "").strip().lower()
    if not msg:
        return False
    hard_markers = (
        "toomanyassignmentserror",
        "412",
        "尚未登录",
        "oauth",
        "401",
        "403",
        "400",
        "bad request",
        "quota",
        "余额不足",
        "不支持的 gpu",
    )
    if any(m in msg for m in hard_markers):
        return False
    retryable_markers = (
        "assignment request failed",
        "retrying in",
        "timed out",
        "readtimeout",
        "timeout",
        "502",
        "503",
        "504",
        "capacity",
        "temporarily",
        "unavailable",
        "connectionerror",
        "remotedisconnected",
    )
    return any(m in msg for m in retryable_markers)


def _is_health_ready(health: Any) -> bool:
    if not isinstance(health, dict) or not health:
        return False
    if bool(health.get("unloaded")):
        return False
    if isinstance(health.get("loaded"), bool):
        return bool(health["loaded"])
    if health.get("ok") is True:
        return True
    st = str(health.get("status") or "").strip().lower()
    return st in ("ok", "ready", "healthy", "loaded", "idle", "busy", "generating")


def _find_local_ssh_key() -> Path | None:
    """定位本机可供 colab ssh 使用的 ed25519 / ecdsa 私钥路径。"""
    ssh_dir = Path.home() / ".ssh"
    for name in ("id_ed25519", "id_ecdsa"):
        cand = ssh_dir / name
        if cand.is_file():
            return cand
    return None


def _alloc_loopback_port() -> int:
    """分配一个当前空闲的 127.0.0.1 临时监听端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _advance_boot_log_stage(
    ln: str,
    *,
    pre_stage: int,
    in_download_stage: bool,
    in_compile_stage: bool,
    compile_stage: int,
) -> tuple[int, bool, bool, int]:
    """根据远端引导日志推进阶段状态机，防止下载前装包日志误触发编译阶段遮盖分片进度条。"""
    if "[2/6]" in ln:
        pre_stage = max(pre_stage, 1)
    if "[3/6]" in ln:
        pre_stage = max(pre_stage, 2)
    if "[4/6]" in ln:
        in_download_stage = True
        in_compile_stage = False
        compile_stage = 0
    if "dspark.bin" in ln or "vision.bin" in ln:
        pre_stage = max(pre_stage, 3)
    if "[5/6]" in ln:
        in_compile_stage = True
        in_download_stage = False
        compile_stage = max(compile_stage, 1)
    if "[6/6]" in ln:
        in_compile_stage = True
        in_download_stage = False
        compile_stage = max(compile_stage, 2)
    if in_compile_stage:
        if "libcurl4-openssl-dev" in ln or "maya_url_token_refresher" in ln:
            compile_stage = max(compile_stage, 3)
        if "gcs_tls_pread" in ln:
            compile_stage = max(compile_stage, 4)
        if "trycloudflare.com" in ln or "启动已提交" in ln or ("maya.py" in ln and "[6/6]" not in ln):
            compile_stage = max(compile_stage, 5)
    return pre_stage, in_download_stage, in_compile_stage, compile_stage


class ColabManager:
    """Coordinates Colab OAuth, G4-safe VM provisioning, non-destructive attach, keepalive & exec."""

    def __init__(
        self,
        config: ConfigStore,
        logs: LogBroker,
        proxy: EngineProxyServer,
        on_telemetry_refresh: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        _sync_macos_system_proxies_to_env()
        self.config = config
        self.logs = logs
        self.proxy = proxy
        self.on_telemetry_refresh = on_telemetry_refresh

        self._lock = threading.RLock()
        self.colab_bin, self.colab_python = _discover_colab_toolchain()

        self._colab_state: dict[str, Any] = {
            "logged_in": False,
            "email": "",
            "paid_balance": None,
            "burn_rate_hourly": None,
            "active_assignments": 0,
            "sessions": [],
            "keepalive_running": False,
            "selected_gpu": config.selected_gpu,
            "selected_session": config.selected_session,
            "gpu_name": "",
            "mounts": {},
            "vm_region": {},
        }
        self._deployment: dict[str, Any] = {
            "phase": "idle",
            "step_index": 0,
            "step_total": 6,
            "step_label": "",
            "percent": 0.0,
            "sub_percent": None,
            "detail": "",
            "eta_text": "",
            "started_at": None,
            "elapsed_sec": 0,
            "error": "",
        }
        self._deploy_thread: threading.Thread | None = None
        self._handoff_thread: threading.Thread | None = None
        self._keepalive_proc: subprocess.Popen[str] | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._keepalive_stop_ev = threading.Event()
        self._keepalive_session: str = config.selected_session
        self._ssh_lock = threading.Lock()
        self._ssh_tunnel_proc: subprocess.Popen[str] | None = None
        self._ssh_tunnel_port: int | None = None
        self._ssh_tunnel_session: str = ""
        self._ssh_tunnel_remote_port: int = 8000
        self._ssh_tunnel_engine_kind: str = "maya"
        self._ssh_watchdog_stop = threading.Event()
        self._ssh_watchdog_thread: threading.Thread | None = None

    def _build_subprocess_env(self) -> dict[str, str]:
        _sync_macos_system_proxies_to_env()
        env = os.environ.copy()
        extra_dirs = [
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ]
        if self.colab_bin:
            extra_dirs.insert(0, str(Path(self.colab_bin).resolve().parent))
        cur_path = env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        parts = [d for d in extra_dirs if d] + [p for p in cur_path.split(":") if p]
        deduped: list[str] = []
        for p in parts:
            if p not in deduped:
                deduped.append(p)
        env["PATH"] = ":".join(deduped)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return env

    def _run_bounded(
        self,
        cmd: list[str],
        *,
        stdin_data: str | None = None,
        timeout: float = 45.0,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        """Run a subprocess in its own session and kill its process group on timeout."""
        env = self._build_subprocess_env()
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_data is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(stdin_data, timeout=timeout)
            return int(proc.returncode or 0), out or "", err or ""
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            out, err = proc.communicate()
            return 124, out or "", (err or "") + f"\nCommand timed out after {timeout}s"

    def _run_bridge(
        self,
        *args: str,
        timeout: float = 35.0,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        if not self.colab_python:
            return None
        rc, out, err = self._run_bounded(
            [self.colab_python, "-c", _BRIDGE_HELPER_SCRIPT, *args],
            timeout=timeout,
            extra_env=extra_env,
        )
        parsed = _extract_marked_json(out, BRIDGE_MARKER)
        if parsed is not None:
            return parsed
        if rc != 0 and err.strip():
            return {"ok": False, "error": err.strip()[:400]}
        return None

    def _find_keepalive_pids(self, session: str = "") -> tuple[list[int], list[int]]:
        """Return (external_pids, studio_pids) of running keepalive_colab.sh processes."""
        studio_pids: list[int] = []
        if self._keepalive_proc is not None and self._keepalive_proc.poll() is None:
            studio_pids.append(self._keepalive_proc.pid)
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            studio_pids.append(os.getpid())

        external_pids: list[int] = []
        pgrep_cmd = ["pgrep", "-fl", "keepalive_colab.sh"] if sys.platform == "darwin" else ["pgrep", "-af", "keepalive_colab.sh"]
        try:
            r = subprocess.run(pgrep_cmd, capture_output=True, text=True, timeout=3)
            if r.returncode != 0:
                r = subprocess.run(["pgrep", "-f", "keepalive_colab.sh"], capture_output=True, text=True, timeout=3)
            if r.returncode == 0 and r.stdout:
                for line in r.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split(None, 1)
                    if not parts[0].isdigit():
                        continue
                    pid = int(parts[0])
                    cmdline = parts[1] if len(parts) > 1 else ""
                    if pid == os.getpid() or pid in studio_pids:
                        continue
                    if cmdline and ("pgrep" in cmdline or "keepalive_colab.sh" not in cmdline):
                        continue
                    if session and cmdline and session not in cmdline:
                        continue
                    external_pids.append(pid)
        except Exception:
            pass
        return external_pids, studio_pids

    def is_keepalive_running(self, session: str = "") -> bool:
        ext, stu = self._find_keepalive_pids(session)
        return bool(ext or stu)

    def get_colab_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._colab_state)
            snap["selected_gpu"] = self.config.selected_gpu
            snap["selected_session"] = self.config.selected_session
            snap["keepalive_running"] = self.is_keepalive_running(self.config.selected_session)
            return snap

    def get_deployment_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._deployment)
            started_at = snap.get("started_at")
            phase = str(snap.get("phase") or "idle")
            if started_at is not None and phase not in ("idle", "ready", "error"):
                snap["elapsed_sec"] = int(max(0.0, time.time() - float(started_at)))
            return snap

    def mark_warming_ready_if_idle_deploy(self) -> None:
        """Promote attached warming or timed-out error state to ready once telemetry confirms engine is loaded."""
        with self._lock:
            deploy_busy = self._deploy_thread is not None and self._deploy_thread.is_alive()
            phase = str(self._deployment.get("phase") or "")
        if not deploy_busy and phase in ("warming", "error"):
            self._set_deployment(
                phase="ready",
                step_index=6,
                step_label="部署完成，引擎在线",
                percent=100.0,
                sub_percent=100.0,
                detail="云端引擎已就绪在线",
                eta_text="已完成",
                error="",
            )

    def _set_deployment(
        self,
        *,
        phase: str,
        step_index: int,
        step_label: str,
        percent: float | None = None,
        sub_percent: float | None = None,
        detail: str | None = None,
        eta_text: str | None = None,
        error: str = "",
        reset_timer: bool = False,
    ) -> None:
        with self._lock:
            prev = self._deployment
            now = time.time()
            if phase == "idle":
                # 回到待机态时清零计时与进度，避免旧部署进度或计时残留到下一轮展示
                started_at = None
                elapsed_sec = 0
                next_pct = 0.0
                next_sub_pct = None
            else:
                if reset_timer:
                    started_at: float | None = now
                    elapsed_sec = 0
                    prev_pct = 0.0
                else:
                    started_at = prev.get("started_at")
                    if started_at is None:
                        started_at = now
                    elapsed_sec = int(max(0.0, now - float(started_at))) if started_at is not None else int(prev.get("elapsed_sec") or 0)
                    prev_pct = float(prev.get("percent") or 0.0)

                if percent is None:
                    next_pct = prev_pct
                elif phase == "error":
                    next_pct = round(float(percent), 1)
                else:
                    next_pct = max(prev_pct, min(100.0, round(float(percent), 1)))
                next_sub_pct = None if sub_percent is None else max(0.0, min(100.0, round(float(sub_percent), 1)))

            self._deployment = {
                "phase": phase,
                "step_index": step_index,
                "step_total": 6,
                "step_label": step_label,
                "percent": next_pct,
                "sub_percent": next_sub_pct,
                "detail": prev.get("detail", "") if detail is None else detail,
                "eta_text": prev.get("eta_text", "") if eta_text is None else eta_text,
                "started_at": started_at,
                "elapsed_sec": elapsed_sec,
                "error": error,
            }

    def refresh_auth_status(self, *, log_event: bool = False) -> dict[str, Any]:
        """Query Google Colab OAuth state, CU balance, hourly burn rate, and active sessions."""
        data = self._run_bridge("auth_status", timeout=25.0)
        if data is None and self.colab_bin:
            data = self._fallback_cli_auth_status()
        if data is None:
            data = {
                "ok": False,
                "logged_in": False,
                "email": "",
                "paid_balance": None,
                "burn_rate_hourly": None,
                "active_assignments": 0,
                "sessions": [],
                "error": "未检测到 colab CLI 或 colab_cli 运行环境",
            }

        clear_maya_upstream = False
        stop_studio_keepalive = False
        had_live_state = False
        selected_session_snap = self.config.selected_session
        with self._lock:
            for k in ("logged_in", "email", "paid_balance", "burn_rate_hourly", "active_assignments", "sessions"):
                if k in data:
                    self._colab_state[k] = data[k]
            self._colab_state["keepalive_running"] = self.is_keepalive_running(self.config.selected_session)
            # If user has an active session matching selected_session, keep selected_gpu aligned if unset
            sessions = data.get("sessions") or []
            if isinstance(sessions, list):
                for s in sessions:
                    if isinstance(s, dict) and s.get("name") == self.config.selected_session and s.get("accelerator"):
                        acc = str(s["accelerator"]).upper()
                        if acc in ("G4", "A100", "H100", "L4", "T4"):
                            self._colab_state["selected_gpu"] = acc
                            break

            # 会话自然到期或被外部回收后（active_assignments == 0），在非部署期自动清理残留 GPU/挂载与 Maya 状态
            if bool(data.get("ok")) and bool(data.get("logged_in")) and int(data.get("active_assignments") or 0) == 0:
                deploy_busy = self._deploy_thread is not None and self._deploy_thread.is_alive()
                if not deploy_busy:
                    had_live_state = bool(
                        self._colab_state.get("gpu_name")
                        or self._colab_state.get("vm_region")
                        or self.config.upstream_url
                    )
                    self._colab_state["gpu_name"] = ""
                    self._colab_state["mounts"] = {}
                    self._colab_state["vm_region"] = {}
                    stop_studio_keepalive = True
                    if self.config.engine_kind == "maya":
                        if str(self._deployment.get("phase") or "") in ("ready", "warming"):
                            self._set_deployment(
                                phase="idle",
                                step_index=0,
                                step_label="",
                                percent=0.0,
                                sub_percent=None,
                                detail="",
                                eta_text="",
                                error="",
                            )
                        if self.config.upstream_url:
                            clear_maya_upstream = True

        if stop_studio_keepalive:
            _, stu_pids = self._find_keepalive_pids(selected_session_snap)
            if stu_pids or (self._keepalive_thread is not None and self._keepalive_thread.is_alive()):
                self.keepalive(enabled=False, session=selected_session_snap)

        if had_live_state:
            self.logs.emit(
                "colab",
                "warn",
                f"检测到 Colab 会话 '{selected_session_snap}' 已消失（平台抢占/超时回收或容器退出），已自动复位本地代理与保活状态",
            )

        if clear_maya_upstream:
            self.config.set_selection(upstream_url="")
            self.proxy.set_upstream("", engine_kind="maya", api_key="")
            if self.on_telemetry_refresh is not None:
                self.on_telemetry_refresh()

        if log_event:
            if data.get("logged_in"):
                bal = data.get("paid_balance")
                rate = data.get("burn_rate_hourly")
                self.logs.emit(
                    "colab",
                    "info",
                    f"Colab 状态已刷新: active={data.get('active_assignments', 0)}, balance={bal} CU, rate={rate} CU/h",
                )
            else:
                self.logs.emit("colab", "warn", "Colab 尚未登录或凭据已过期")
        return self.get_colab_snapshot()

    def _fallback_cli_auth_status(self) -> dict[str, Any]:
        if not self.colab_bin:
            return {"ok": False, "logged_in": False, "sessions": []}
        rc_u, out_u, _ = self._run_bounded([self.colab_bin, "usage"], timeout=15.0)
        rc_s, out_s, _ = self._run_bounded([self.colab_bin, "sessions"], timeout=15.0)
        logged_in = rc_u == 0 or rc_s == 0
        paid_balance = None
        burn_rate = None
        m_bal = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:CU|compute units?)", out_u, re.IGNORECASE)
        if m_bal:
            paid_balance = round(float(m_bal.group(1)), 2)
        m_rate = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:CU/h|per hour|/hr)", out_u, re.IGNORECASE)
        if m_rate:
            burn_rate = round(float(m_rate.group(1)), 2)

        sessions: list[dict[str, Any]] = []
        for line in out_s.splitlines():
            m = re.match(
                r"^\[([^\]]+)\]\s+(\S+)\s+\|\s+Hardware:\s+(\S+)\s+\|\s+Shape:\s+(\S+)\s+\|\s+Variant:\s+(\S+)",
                line.strip(),
            )
            if m:
                sessions.append(
                    {
                        "name": m.group(1),
                        "endpoint": m.group(2),
                        "accelerator": m.group(3),
                        "shape": m.group(4),
                        "variant": m.group(5),
                    }
                )
        return {
            "ok": logged_in,
            "logged_in": logged_in,
            "email": "",
            "paid_balance": paid_balance,
            "burn_rate_hourly": burn_rate,
            "active_assignments": len(sessions),
            "sessions": sessions,
        }

    def auth_url(self) -> dict[str, Any]:
        res = self._run_bridge("auth_url", timeout=20.0)
        if res is None:
            return {"ok": False, "error": "未找到可用的 colab_cli Python 环境，请先安装 google-colab-cli"}
        if res.get("ok"):
            self.logs.emit("colab", "info", "已生成 Google OAuth2 PKCE 授权链接")
        else:
            self.logs.emit("colab", "error", f"生成 OAuth 链接失败: {res.get('error', 'unknown')}")
        return res

    def auth_code(self, code_or_url: str) -> dict[str, Any]:
        raw = (code_or_url or "").strip()
        if not raw:
            return {"ok": False, "logged_in": False, "error": "授权码不能为空"}
        if raw.startswith("http://") or raw.startswith("https://"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
            if qs.get("code"):
                raw = qs["code"][0]
        res = self._run_bridge("auth_code", raw, timeout=25.0)
        if res is None:
            return {"ok": False, "logged_in": False, "error": "未找到可用的 colab_cli Python 环境"}
        if res.get("ok") and res.get("logged_in"):
            with self._lock:
                for k in ("logged_in", "email", "paid_balance", "burn_rate_hourly", "active_assignments", "sessions"):
                    if k in res:
                        self._colab_state[k] = res[k]
            self.logs.emit("colab", "success", "Google Colab OAuth 授权登录成功")
        else:
            self.logs.emit("colab", "error", f"OAuth 授权码交换失败: {res.get('error', 'unknown')}")
        return res

    def auth_logout(self) -> dict[str, Any]:
        res = self._run_bridge("auth_logout", timeout=15.0)
        if res is None:
            res = {"ok": True, "logged_in": False, "email": ""}
        with self._lock:
            self._colab_state.update(
                {
                    "logged_in": False,
                    "email": "",
                    "paid_balance": None,
                    "burn_rate_hourly": None,
                    "active_assignments": 0,
                    "sessions": [],
                    "gpu_name": "",
                    "mounts": {},
                    "vm_region": {},
                }
            )
        self.logs.emit("colab", "info", "已退出当前 Google Colab OAuth 会话")
        return res

    def attach(
        self,
        session: str = "",
        engine_kind: str = "",
        *,
        auto_keepalive: bool = True,
    ) -> dict[str, Any]:
        """Non-destructive read-only attach to an existing Colab session via a single `colab exec`."""
        sess = (session or self.config.selected_session or "easycolab").strip()
        if not self.colab_bin:
            return {"ok": False, "attached": False, "error": "未找到 colab CLI 可执行文件"}

        chosen_kind = engine_kind if engine_kind in ("maya", "strata") else self.config.engine_kind
        self.config.set_selection(session=sess, engine_kind=chosen_kind)
        self.logs.emit("colab", "info", f"正在只读探测 Colab 会话 '{sess}' (不中断远端推理与外部保活)...")

        env = self._build_subprocess_env()
        try:
            proc = subprocess.run(
                [self.colab_bin, "exec", "-s", sess, "--timeout", "45"],
                input=_REMOTE_ATTACH_PROBE_PY,
                capture_output=True,
                text=True,
                timeout=55,
                env=env,
            )
        except subprocess.TimeoutExpired:
            self.logs.emit("colab", "error", f"只读探测 '{sess}' 超时 (55s)")
            return {"ok": False, "attached": False, "error": f"colab exec 探测 '{sess}' 超时"}
        except Exception as exc:
            self.logs.emit("colab", "error", f"只读探测 '{sess}' 异常: {exc}")
            return {"ok": False, "attached": False, "error": str(exc)}

        probe = _extract_marked_json(proc.stdout, PROBE_MARKER)
        if probe is None:
            err_msg = (proc.stderr or proc.stdout or "").strip()[-400:] or f"returncode={proc.returncode}"
            self.logs.emit("colab", "error", f"探测 '{sess}' 未返回有效 JSON: {err_msg}")
            return {"ok": False, "attached": False, "error": f"远端探测失败: {err_msg}"}

        gpu_name = str(probe.get("gpu_name") or "")
        processes = probe.get("processes") if isinstance(probe.get("processes"), dict) else {}
        mounts = probe.get("mounts") if isinstance(probe.get("mounts"), dict) else {}
        vm_region = _format_vm_region(probe.get("vm_region"))
        tunnel_url = str(probe.get("tunnel_url") or "").strip().rstrip("/")
        keepalive_running = self.is_keepalive_running(sess)
        keepalive_auto_started = False
        remote_engine_alive = (
            bool(tunnel_url)
            or bool(processes.get("maya_alive"))
            or bool(processes.get("strata_alive"))
        )

        inferred_gpu = None
        g_up = gpu_name.upper()
        for key, label in (("RTX PRO 6000", "G4"), ("BLACKWELL", "G4"), ("A100", "A100"), ("H100", "H100"), ("L4", "L4"), ("T4", "T4")):
            if key in g_up:
                inferred_gpu = label
                break

        detected_kind = chosen_kind
        if not engine_kind:
            if processes.get("strata_alive") and not processes.get("maya_alive"):
                detected_kind = "strata"
            elif processes.get("maya_alive"):
                detected_kind = "maya"

        with self._lock:
            self._colab_state["gpu_name"] = gpu_name
            self._colab_state["mounts"] = mounts
            if vm_region:
                self._colab_state["vm_region"] = vm_region
            self._colab_state["keepalive_running"] = keepalive_running
            self._colab_state["selected_session"] = sess
            if inferred_gpu:
                self._colab_state["selected_gpu"] = inferred_gpu
            deploy_busy = self._deploy_thread is not None and self._deploy_thread.is_alive()

        if auto_keepalive and not deploy_busy and remote_engine_alive and not keepalive_running:
            ka_res = self.keepalive(enabled=True, session=sess, interval_sec=720)
            if ka_res.get("keepalive_running"):
                keepalive_running = True
                keepalive_auto_started = True
                with self._lock:
                    self._colab_state["keepalive_running"] = True
                self.logs.emit(
                    "keepalive",
                    "success",
                    f"无损纳管 '{sess}' 时检测到本机无保活进程，已自动恢复 12m 保活守护",
                )

        self.refresh_auth_status(log_event=False)

        if not tunnel_url and (processes.get("maya_alive") or processes.get("strata_alive")):
            tunnel_url = self._active_ssh_tunnel_url(sess)
            if not tunnel_url and not deploy_busy and not processes.get("cloudflared_alive"):
                tunnel_url = self._open_ssh_tunnel_fallback(
                    sess, remote_port=8000, engine_kind=detected_kind
                )

        if tunnel_url:
            api_key = self.config.read_credential_file(
                "strata_api_key" if detected_kind == "strata" else "maya_api_key"
            )
            self.config.set_selection(
                gpu=inferred_gpu,
                session=sess,
                engine_kind=detected_kind,
                upstream_url=tunnel_url,
            )
            self.proxy.set_upstream(tunnel_url, engine_kind=detected_kind, api_key=api_key)
            tel = self.on_telemetry_refresh() if self.on_telemetry_refresh is not None else {}
            with self._lock:
                deploy_busy = self._deploy_thread is not None and self._deploy_thread.is_alive()
            if not deploy_busy:
                local_health = probe.get("local_health") if isinstance(probe.get("local_health"), dict) else {}
                maya_tail = probe.get("maya_log_tail") if isinstance(probe.get("maya_log_tail"), list) else []
                tel_ready = isinstance(tel, dict) and bool(tel.get("online")) and (
                    detected_kind == "strata" or bool(tel.get("loaded"))
                )
                if _is_health_ready(local_health) or tel_ready:
                    self._set_deployment(
                        phase="ready",
                        step_index=6,
                        step_label="部署完成，引擎在线",
                        percent=100.0,
                        sub_percent=100.0,
                        detail="云端引擎已就绪在线",
                        eta_text="已完成",
                    )
                elif processes.get("maya_alive") and maya_tail:
                    parsed_warm = _parse_maya_warmup_lines([str(x) for x in maya_tail], {})
                    if parsed_warm:
                        self._set_deployment(
                            phase="warming",
                            step_index=6,
                            step_label=parsed_warm["label"],
                            percent=parsed_warm["percent"],
                            sub_percent=parsed_warm["sub_percent"],
                            detail=parsed_warm["detail"],
                            eta_text=parsed_warm["eta_text"],
                        )
                    else:
                        self._set_deployment(
                            phase="warming",
                            step_index=6,
                            step_label="隧道已连通 · 正在等待权重装载...",
                            percent=56.0,
                            sub_percent=2.0,
                            detail="远端引擎已启动，等待开放 :8000",
                            eta_text="权重装载阶段预计 ~14–18 分钟",
                        )
            region_note = f", region={vm_region['short_label']}" if vm_region else ""
            ka_note = "True (auto-restored)" if keepalive_auto_started else str(keepalive_running)
            self.logs.emit(
                "colab",
                "success",
                f"无损纳管 '{sess}' 成功: GPU={gpu_name or 'unknown'}{region_note}, 隧道已绑定本地代理 :{self.proxy.proxy_port}, keepalive={ka_note}",
            )
        else:
            if inferred_gpu:
                self.config.set_selection(gpu=inferred_gpu, session=sess, engine_kind=detected_kind)
            self.logs.emit(
                "colab",
                "warn",
                f"已探测 '{sess}' (GPU={gpu_name or 'unknown'}), 但未在 cloudflared 日志中发现隧道 URL",
            )

        return {
            "ok": True,
            "attached": True,
            "session": sess,
            "engine_kind": detected_kind,
            "gpu_name": gpu_name,
            "processes": processes,
            "mounts": mounts,
            "tunnel_url": tunnel_url,
            "tunnel_masked": mask_url(tunnel_url) if tunnel_url else "",
            "keepalive_running": keepalive_running,
            "keepalive_auto_started": keepalive_auto_started,
            "local_health": probe.get("local_health"),
            "colab": self.get_colab_snapshot(),
        }

    def keepalive(self, *, enabled: bool, session: str = "", interval_sec: int = 720) -> dict[str, Any]:
        """Manage 12-minute Jupyter kernel keepalive without disturbing external daemons."""
        sess = (session or self.config.selected_session or "easycolab").strip()
        interval = max(60, min(3600, int(interval_sec or 720)))
        ext_pids, stu_pids = self._find_keepalive_pids(sess)

        if enabled:
            if ext_pids:
                with self._lock:
                    self._colab_state["keepalive_running"] = True
                self.logs.emit(
                    "keepalive",
                    "info",
                    f"检测到外部 keepalive_colab.sh 已在运行 (PID {', '.join(map(str, ext_pids))})，直接复用，不重复启动",
                )
                return {
                    "ok": True,
                    "keepalive_running": True,
                    "external": True,
                    "pids": ext_pids,
                    "session": sess,
                }
            if stu_pids:
                with self._lock:
                    self._colab_state["keepalive_running"] = True
                return {
                    "ok": True,
                    "keepalive_running": True,
                    "external": False,
                    "pids": stu_pids,
                    "session": sess,
                }

            script_path = REPO_ROOT / "scripts" / "keepalive_colab.sh"
            if script_path.is_file():
                log_path = Path(tempfile.gettempdir()) / f"colab-keepalive-studio-{sess}.log"
                log_fh = open(log_path, "a", encoding="utf-8")
                self._keepalive_session = sess
                self._keepalive_proc = subprocess.Popen(
                    ["bash", str(script_path), sess, str(interval)],
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                    env=self._build_subprocess_env(),
                    start_new_session=True,
                )
                log_fh.close()
                with self._lock:
                    self._colab_state["keepalive_running"] = True
                self.logs.emit(
                    "keepalive",
                    "success",
                    f"已启动 Studio 托管保活守护 (session={sess}, interval={interval}s, PID={self._keepalive_proc.pid})",
                )
                return {
                    "ok": True,
                    "keepalive_running": True,
                    "external": False,
                    "pids": [self._keepalive_proc.pid],
                    "session": sess,
                }

            # Fallback internal Python keepalive loop when bundled without shell script
            self._keepalive_stop_ev.clear()
            self._keepalive_session = sess

            def _loop() -> None:
                wait_sec = interval
                while not self._keepalive_stop_ev.wait(wait_sec):
                    if not self.colab_bin:
                        wait_sec = interval
                        continue
                    rc, out, err = self._run_bounded(
                        [self.colab_bin, "exec", "-s", sess, "--timeout", "30"],
                        stdin_data="print('__STUDIO_HB_OK__')\n",
                        timeout=40.0,
                    )
                    combined = f"{out}\n{err}"
                    if "not found" in combined or "No active sessions" in combined:
                        with self._lock:
                            self._colab_state["keepalive_running"] = False
                        self.logs.emit("keepalive", "info", f"Session '{sess}' 已结束或释放，停止内置保活线程")
                        break
                    if rc == 0 and "__STUDIO_HB_OK__" in out and "UNEXPECTED_EOF" not in combined:
                        self.logs.emit("keepalive", "info", f"Studio 内置心跳已发送至 '{sess}'")
                        wait_sec = interval
                    else:
                        self.logs.emit(
                            "keepalive",
                            "warn",
                            f"Studio 内置心跳未收到回执 (rc={rc})，60s 后快速重试...",
                        )
                        wait_sec = 60

            self._keepalive_thread = threading.Thread(target=_loop, name="studio-keepalive", daemon=True)
            self._keepalive_thread.start()
            with self._lock:
                self._colab_state["keepalive_running"] = True
            self.logs.emit("keepalive", "success", f"已启动内置 Python 保活线程 (session={sess}, interval={interval}s)")
            return {
                "ok": True,
                "keepalive_running": True,
                "external": False,
                "pids": [os.getpid()],
                "session": sess,
            }

        # Disable requested: only terminate Studio-owned keepalive; never kill external keepalive_colab.sh
        stopped_studio = False
        if self._keepalive_proc is not None and self._keepalive_proc.poll() is None:
            try:
                os.killpg(self._keepalive_proc.pid, signal.SIGTERM)
                self._keepalive_proc.wait(timeout=4)
            except Exception:
                try:
                    self._keepalive_proc.kill()
                except Exception:
                    pass
            self._keepalive_proc = None
            stopped_studio = True
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            self._keepalive_stop_ev.set()
            stopped_studio = True

        ext_after, _ = self._find_keepalive_pids(sess)
        if ext_after:
            with self._lock:
                self._colab_state["keepalive_running"] = True
            self.logs.emit(
                "keepalive",
                "warn",
                f"外部 keepalive_colab.sh (PID {', '.join(map(str, ext_after))}) 仍在运行；安全策略禁止 Studio 强杀外部进程",
            )
            return {
                "ok": True,
                "keepalive_running": True,
                "external": True,
                "pids": ext_after,
                "stopped_studio": stopped_studio,
                "message": "外部 keepalive_colab.sh 仍在运行（安全策略：仅停止由 Studio 启动的保活进程）",
            }
        with self._lock:
            self._colab_state["keepalive_running"] = False
        if stopped_studio:
            self.logs.emit("keepalive", "info", f"已停止 Studio 托管保活守护 (session={sess})")
        return {"ok": True, "keepalive_running": False, "external": False, "pids": [], "stopped_studio": stopped_studio}

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    @staticmethod
    def _is_loopback_port_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            return False

    def _stop_ssh_tunnel(self) -> None:
        """终止由 Studio 托管的 Colab SSH 备用端口转发进程与自动重连保活线程。"""
        with self._ssh_lock:
            self._ssh_watchdog_stop.set()
            proc = self._ssh_tunnel_proc
            watchdog = self._ssh_watchdog_thread
            self._ssh_tunnel_proc = None
            self._ssh_tunnel_port = None
            self._ssh_tunnel_session = ""
            self._ssh_watchdog_thread = None
        self._terminate_proc(proc)
        if watchdog is not None and watchdog is not threading.current_thread() and watchdog.is_alive():
            watchdog.join(timeout=2.0)

    def stop_ssh_tunnel_if_unused(self, new_upstream_url: str) -> None:
        """当上游切换离开当前 SSH 回环隧道地址时，自动清理备用隧道及其守护线程。"""
        with self._ssh_lock:
            port = self._ssh_tunnel_port
        if port is None:
            return
        expected = f"http://127.0.0.1:{port}"
        if (new_upstream_url or "").strip().rstrip("/") != expected:
            self._stop_ssh_tunnel()

    def _active_ssh_tunnel_url(self, session: str) -> str:
        """若本机已有存活的同会话 SSH 转发端口且仍在监听，直接复用其本地地址。"""
        with self._ssh_lock:
            proc = self._ssh_tunnel_proc
            port = self._ssh_tunnel_port
            same_session = self._ssh_tunnel_session == session
        if proc is None or port is None or not same_session or proc.poll() is not None:
            return ""
        return f"http://127.0.0.1:{port}" if self._is_loopback_port_open(port) else ""

    def _spawn_ssh_forward_process(
        self, *, session: str, local_port: int, remote_port: int
    ) -> tuple[subprocess.Popen[str] | None, str]:
        """拉起单条 colab ssh 端口转发并等待本地回环端口就绪（日志写入文件避免管道满缓冲死锁）。"""
        if not self.colab_bin:
            return None, "未找到 colab CLI"
        ssh_key = _find_local_ssh_key()
        if ssh_key is None:
            return None, "未找到本机 ~/.ssh/id_ed25519 或 id_ecdsa 私钥"

        safe_sess = re.sub(r"[^a-zA-Z0-9_-]", "_", session or "easycolab")
        log_path = Path(tempfile.gettempdir()) / f"studio-ssh-tunnel-{safe_sess}.log"
        proxy_cmd = f"{shlex.quote(self.colab_bin)} ssh --proxy-mode -s {shlex.quote(session)}"
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", f"ProxyCommand={proxy_cmd}",
            "-i", str(ssh_key),
            "-N",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            f"root@colab-{session}",
        ]
        try:
            log_fh = open(log_path, "w", encoding="utf-8")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=log_fh,
                    text=True,
                    env=self._build_subprocess_env(),
                    start_new_session=True,
                )
            finally:
                log_fh.close()
        except Exception as exc:
            return None, str(exc)

        deadline = time.monotonic() + 14.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err_tail = ""
                try:
                    err_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-240:]
                except Exception:
                    pass
                return None, err_tail or f"exit={proc.returncode}"
            if self._is_loopback_port_open(local_port):
                return proc, ""
            time.sleep(0.4)

        self._terminate_proc(proc)
        return None, "14s 内未建立监听"

    def _ssh_tunnel_watchdog_loop(
        self, stop_ev: threading.Event, session: str, remote_port: int
    ) -> None:
        """监控 Studio 托管 SSH 备用隧道，遇到 Colab WebSocket 超时断线时自动等待槽位释放并重连。"""
        backoff_steps = (0.0, 3.0, 6.0, 12.0, 25.0)
        fail_streak = 0
        while not stop_ev.wait(3.0):
            with self._ssh_lock:
                if self._ssh_tunnel_session != session or self._ssh_tunnel_port is None:
                    return
                proc = self._ssh_tunnel_proc
                port = self._ssh_tunnel_port
                kind = self._ssh_tunnel_engine_kind

            if proc is not None and proc.poll() is None and self._is_loopback_port_open(port):
                fail_streak = 0
                continue

            self.logs.emit(
                "colab",
                "warn",
                f"检测到 Colab SSH 备用隧道 ({session} -> :{port}) 断开，正在等待远端释放会话并自动重连...",
            )
            self._terminate_proc(proc)
            if stop_ev.wait(2.5):
                return

            while not stop_ev.is_set():
                with self._ssh_lock:
                    if self._ssh_tunnel_session != session:
                        return
                target_port = port if not self._is_loopback_port_open(port) else _alloc_loopback_port()
                new_proc, err_msg = self._spawn_ssh_forward_process(
                    session=session, local_port=target_port, remote_port=remote_port
                )
                if new_proc is not None:
                    new_url = f"http://127.0.0.1:{target_port}"
                    with self._ssh_lock:
                        if stop_ev.is_set() or self._ssh_tunnel_session != session:
                            self._terminate_proc(new_proc)
                            return
                        self._ssh_tunnel_proc = new_proc
                        self._ssh_tunnel_port = target_port
                    if target_port != port:
                        api_key = self.config.read_credential_file(
                            "strata_api_key" if kind == "strata" else "maya_api_key"
                        )
                        self.config.set_selection(session=session, engine_kind=kind, upstream_url=new_url)
                        self.proxy.set_upstream(new_url, engine_kind=kind, api_key=api_key)
                    if self.on_telemetry_refresh is not None:
                        try:
                            self.on_telemetry_refresh()
                        except Exception:
                            pass
                    self.logs.emit(
                        "colab",
                        "success",
                        f"Colab SSH 备用隧道已自动重连恢复 ({session} -> {new_url}, PID={new_proc.pid})",
                    )
                    fail_streak = 0
                    break

                fail_streak += 1
                self.logs.emit("colab", "warn", f"SSH 备用隧道第 {fail_streak} 次重连失败: {err_msg}")
                if fail_streak % 6 == 0:
                    snap = self.refresh_auth_status(log_event=False)
                    active_names = {
                        str(item.get("name") or "")
                        for item in (snap.get("sessions") or [])
                        if isinstance(item, dict)
                    }
                    if snap.get("logged_in") and session not in active_names:
                        self.logs.emit(
                            "colab",
                            "warn",
                            f"检测到 Colab 会话 '{session}' 已释放，停止 SSH 备用隧道自动重连",
                        )
                        with self._ssh_lock:
                            if self._ssh_tunnel_session == session:
                                self._ssh_tunnel_proc = None
                                self._ssh_tunnel_port = None
                                self._ssh_tunnel_session = ""
                        return

                delay = backoff_steps[min(fail_streak, len(backoff_steps) - 1)]
                if delay > 0 and stop_ev.wait(delay):
                    return

    def _open_ssh_tunnel_fallback(
        self, session: str, *, remote_port: int = 8000, engine_kind: str = ""
    ) -> str:
        """当 Cloudflare 429 限流导致快速隧道失效时，通过 colab ssh --proxy-mode 建立本地回环转发并启用自动重连保活。"""
        existing = self._active_ssh_tunnel_url(session)
        if existing:
            return existing

        self._stop_ssh_tunnel()
        local_port = _alloc_loopback_port()
        proc, err_msg = self._spawn_ssh_forward_process(
            session=session, local_port=local_port, remote_port=remote_port
        )
        if proc is None:
            self.logs.emit("colab", "warn", f"启动 Colab SSH 备用隧道失败: {err_msg}")
            return ""

        kind = engine_kind if engine_kind in ("maya", "strata") else self.config.engine_kind
        stop_ev = threading.Event()
        watchdog = threading.Thread(
            target=self._ssh_tunnel_watchdog_loop,
            args=(stop_ev, session, remote_port),
            name=f"studio-ssh-watchdog-{session}",
            daemon=True,
        )
        with self._ssh_lock:
            self._ssh_tunnel_proc = proc
            self._ssh_tunnel_port = local_port
            self._ssh_tunnel_session = session
            self._ssh_tunnel_remote_port = remote_port
            self._ssh_tunnel_engine_kind = kind
            self._ssh_watchdog_stop = stop_ev
            self._ssh_watchdog_thread = watchdog
        watchdog.start()

        url = f"http://127.0.0.1:{local_port}"
        self.logs.emit(
            "colab",
            "warn",
            f"Cloudflare 快速隧道不可用，已自动切换 Colab SSH 本地直连隧道（含断线自动重连保活）: {url}",
        )
        return url

    def deploy(
        self,
        *,
        gpu: str = "G4",
        session: str = "easycolab",
        engine_kind: str = "maya",
        mode: str = "b1_pure_hf",
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start asynchronous 6-stage Colab provisioning & Maya/Strata deployment."""
        gpu_clean = (gpu or "G4").strip().upper()
        if gpu_clean.lower() not in SUPPORTED_GPUS:
            return {"ok": False, "error": f"不支持的 GPU 型号: {gpu}"}

        sess = (session or "easycolab").strip()
        kind = engine_kind if engine_kind in ("maya", "strata") else "maya"
        mode_id = mode if mode in MODES_BY_ID else "b1_pure_hf"

        with self._lock:
            if self._deploy_thread is not None and self._deploy_thread.is_alive():
                return {"ok": False, "error": "已有部署任务正在运行中，请等待完成", "deployment": self.get_deployment_snapshot()}

        if settings:
            self.config.update_settings(settings)
        self.config.set_selection(gpu=gpu_clean, session=sess, engine_kind=kind, maya_mode=mode_id)

        self._set_deployment(
            phase="provisioning",
            step_index=1,
            step_label="分配与校验 Colab GPU 实例",
            percent=2.0,
            sub_percent=12.0,
            detail=f"请求 {gpu_clean} 实例规格",
            eta_text="本步预计 ~10–30 秒 · 首次冷启全程约 22–28 分钟",
            reset_timer=True,
        )
        self._deploy_thread = threading.Thread(
            target=self._deploy_worker,
            args=(gpu_clean, sess, kind, mode_id),
            name="studio-colab-deploy",
            daemon=True,
        )
        self._deploy_thread.start()
        return {"ok": True, "started": True, "deployment": self.get_deployment_snapshot()}

    def _upload_file(self, session: str, local_path: Path, remote_path: str) -> None:
        if not self.colab_bin:
            raise RuntimeError("未找到 colab CLI")
        rc, out, err = self._run_bounded(
            [self.colab_bin, "upload", "-s", session, str(local_path), remote_path],
            timeout=180.0,
        )
        if rc != 0:
            raise RuntimeError(f"上传 {local_path.name} 失败: {(err or out).strip()[-300:]}")

    def _probe_vm_region(self, session: str) -> dict[str, str]:
        """Query non-sensitive Colab VM city/region/country via ipinfo without logging any IP."""
        if not self.colab_bin:
            return {}
        probe_py = (
            "import json, urllib.request\n"
            "try:\n"
            "    with urllib.request.urlopen('https://ipinfo.io/json', timeout=4) as r:\n"
            "        d = json.loads(r.read().decode('utf-8', 'replace'))\n"
            "    out = {k: str(d.get(k) or '').strip() for k in ('city', 'region', 'country')}\n"
            "    print('STUDIO_LOC_JSON:' + json.dumps(out, ensure_ascii=False))\n"
            "except Exception:\n"
            "    pass\n"
        )
        try:
            rc, out, _ = self._run_bounded(
                [self.colab_bin, "exec", "-s", session, "--timeout", "10"],
                stdin_data=probe_py,
                timeout=12.0,
            )
            if rc != 0:
                return {}
            parsed = _extract_marked_json(out, "STUDIO_LOC_JSON:")
            if isinstance(parsed, dict):
                return {k: str(parsed.get(k) or "").strip() for k in ("city", "region", "country")}
        except Exception:
            pass
        return {}

    def _allocate_session_with_retry(
        self,
        *,
        session: str,
        gpu: str,
        max_attempts: int = 5,
    ) -> None:
        """Allocate or reuse a Colab GPU session, retrying automatically on transient 502/503/504 or timeout errors."""
        retry_delays = (15, 20, 25, 30)
        cli_env = {"COLAB_CLI_ASSIGN_RETRIES": "1", "COLAB_CLI_RETRY_BACKOFF": "8"}

        for attempt in range(1, max(1, int(max_attempts)) + 1):
            err_msg = ""
            if self.colab_python:
                ens = self._run_bridge("ensure_session", session, gpu, timeout=110.0, extra_env=cli_env)
                if ens and ens.get("ok"):
                    return
                err_msg = str((ens or {}).get("error") or "Colab 实例分配失败")
            elif self.colab_bin:
                cmd = [self.colab_bin, "new", "-s", session, "--gpu", gpu]
                if gpu.lower() in HIGH_MEM_GPUS:
                    cmd.append("--high-mem")
                rc, out, err = self._run_bounded(cmd, timeout=110.0, extra_env=cli_env)
                if rc == 0:
                    return
                err_msg = (err or out).strip()[-400:] or "colab new 失败"
            else:
                raise RuntimeError("未检测到 colab CLI 或 colab_cli 运行环境")

            if attempt < max_attempts and _is_retryable_assign_error(err_msg):
                wait_s = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
                short_err = err_msg.splitlines()[0][:140]
                self._set_deployment(
                    phase="provisioning",
                    step_index=1,
                    step_label=f"Colab {gpu} 调度繁忙，自动重试 ({attempt}/{max_attempts})",
                    percent=round(2.0 + attempt * 0.6, 1),
                    sub_percent=round(min(70.0, 15.0 + attempt * 11.0), 1),
                    detail=f"后端容量紧张或响应超时，{wait_s}s 后自动进行第 {attempt + 1}/{max_attempts} 次分配...",
                    eta_text=f"自动重试中 · {wait_s}s 后重试",
                )
                self.logs.emit(
                    "deploy",
                    "warn",
                    f"[1/6] Colab {gpu} 分配暂时受限/超时 ({short_err})，{wait_s}s 后自动进行第 {attempt + 1}/{max_attempts} 次重试...",
                )
                time.sleep(wait_s)
                continue

            if attempt > 1:
                raise RuntimeError(f"连续 {attempt} 次分配 Colab {gpu} 失败（当前资源池可能繁忙）: {err_msg}")
            raise RuntimeError(err_msg)

    def _deploy_worker(self, gpu: str, session: str, engine_kind: str, mode_id: str) -> None:
        try:
            self._stop_ssh_tunnel()
            self.logs.emit("deploy", "info", f"[1/6] 开始部署 {engine_kind} ({mode_id}) 至 Colab '{session}' ({gpu})...")
            if not self.colab_bin:
                raise RuntimeError("未检测到 colab CLI 可执行文件")
            if gpu.lower() in SINGLE_SHAPE_GPUS:
                self.logs.emit("deploy", "info", f"G4/单规格防呆已激活: {gpu} 不传 high_mem / Shape.HIGH_RAM")

            # Step 1: Allocate / reuse session safely (with automatic backoff retry on transient capacity/timeouts)
            self._allocate_session_with_retry(session=session, gpu=gpu, max_attempts=5)

            # 开机第一时间探测机房地区，写入状态以便顶部/左侧常驻显示，并对跨洲慢机房提前预警（不记录任何公网 IP）
            self._set_deployment(
                phase="provisioning",
                step_index=1,
                step_label="GPU 实例已就绪，正在探测机房地区...",
                percent=5.0,
                sub_percent=78.0,
                detail=f"已分配 {gpu} 实例，校验网络机房与可用区",
                eta_text="即将开始上传运行包 (~2s)",
            )
            loc = self._probe_vm_region(session)
            vm_region = _format_vm_region(loc)
            if vm_region:
                with self._lock:
                    self._colab_state["vm_region"] = vm_region
                if vm_region["is_us"]:
                    self.logs.emit("deploy", "info", f"[1/6] 已分配 Colab 实例机房: {vm_region['short_label']} · {vm_region['full_label']}（美区近源，HF CDN 冷启高速）")
                else:
                    self.logs.emit(
                        "deploy",
                        "warn",
                        f"[1/6] 已分配 Colab 实例机房: {vm_region['short_label']} · {vm_region['full_label']}（非美区跨洲节点，拉取美区 HF CDN 冷启可能需 35–55 分钟；加载完成后推理不受影响，如需快速冷启可立即释放重抽美区节点）",
                    )

            # Step 2: Upload runtime packages & credentials from ~/.config/maya-gcs/
            self._set_deployment(
                phase="uploading",
                step_index=2,
                step_label="上传预编译运行包与安全凭据",
                percent=6.0,
                sub_percent=5.0,
                detail="准备上传运行包与加速源码...",
                eta_text="本步预计 ~15–30 秒",
            )
            self.logs.emit("deploy", "info", "[2/6] 正在上传运行包与脚本至 /tmp...")

            res_dir = REPO_ROOT / "resources"
            scripts_dir = REPO_ROOT / "scripts"
            src_dir = REPO_ROOT / "src"

            uploads: list[tuple[Path, str]] = [
                (res_dir / "maya-g4-runtime.tar.gz", "/tmp/maya-g4-runtime.tar.gz"),
                (res_dir / "maya-ds4.json", "/tmp/maya-ds4.json"),
                (res_dir / "pack-meta-256g.tar.gz", "/tmp/pack-meta-256g.tar.gz"),
                (scripts_dir / "start_g4_256g.sh", "/tmp/start_g4_256g.sh"),
            ]
            if gpu != "G4" and (res_dir / "maya-a100-sm80-build.tar.gz").is_file():
                uploads.append((res_dir / "maya-a100-sm80-build.tar.gz", "/tmp/maya-a100-sm80-build.tar.gz"))
            for cname in ("hf_ro_fuse.c", "gcs_tls_pread.c"):
                cp = src_dir / cname
                if cp.is_file():
                    uploads.append((cp, f"/tmp/{cname}"))

            for local_p, _ in uploads:
                if not local_p.is_file():
                    raise RuntimeError(f"缺少部署资源文件: {local_p.name}")

            hf_tok = CONFIG_DIR / "hf-token"
            if hf_tok.is_file():
                uploads.append((hf_tok, "/tmp/hf-token"))

            if mode_id not in ("b1_pure_hf", "b2_shm"):
                gcs_key = CONFIG_DIR / "gcs-key.json"
                gcs_bucket = CONFIG_DIR / "bucket"
                if gcs_key.is_file():
                    uploads.append((gcs_key, "/tmp/gcs-key.json"))
                if gcs_bucket.is_file():
                    uploads.append((gcs_bucket, "/tmp/gcs-bucket"))

            maya_api_key = CONFIG_DIR / "maya-api-key"
            has_maya_api_key = maya_api_key.is_file() and bool(self.config.read_credential_file("maya_api_key"))
            if has_maya_api_key:
                uploads.append((maya_api_key, "/tmp/maya-api-key"))

            total_uploads = len(uploads)
            for idx, (local_p, remote_p) in enumerate(uploads, start=1):
                self._set_deployment(
                    phase="uploading",
                    step_index=2,
                    step_label="上传预编译运行包与安全凭据",
                    percent=round(6.0 + 7.5 * (idx / max(1, total_uploads)), 1),
                    sub_percent=round(100.0 * idx / max(1, total_uploads), 1),
                    detail=f"上传组件 ({idx}/{total_uploads}): {local_p.name}",
                    eta_text="本步预计 ~15–30 秒",
                )
                self._upload_file(session, local_p, remote_p)

            # Step 3 & 4: Detached remote execution with live log & shard-download telemetry streaming
            self._set_deployment(
                phase="mounting",
                step_index=3,
                step_label="准备运行环境与挂载 /mnt/hf FUSE3",
                percent=14.0,
                sub_percent=4.0,
                detail="启动远端部署守护并初始化环境...",
                eta_text="环境挂载预计 ~1–2 分钟 · 全程约 22–28 分钟",
            )
            cfg_settings = self.config.get_settings()
            script_env = resolve_mode_env(mode_id, cfg_settings, for_script=True)
            env_exports = " ".join(f"{k}={shlex_quote(v)}" for k, v in script_env.items())

            self.logs.emit("deploy", "info", f"[3/6] 正在远端执行 start_g4_256g.sh ({env_exports})...")

            clean_stale_gcs = (
                "rm -f /tmp/gcs-key.json /tmp/gcs-bucket\n" if mode_id in ("b1_pure_hf", "b2_shm") else ""
            )
            clean_stale_api = "" if has_maya_api_key else "rm -f /tmp/maya-api-key\n"
            self._run_remote_boot_streaming(
                session=session,
                mode_id=mode_id,
                env_exports=env_exports,
                clean_stale_gcs=clean_stale_gcs,
                clean_stale_api=clean_stale_api,
            )

            if engine_kind == "strata":
                self._set_deployment(
                    phase="starting",
                    step_index=4,
                    step_label="拉起 Strata 推理服务...",
                    percent=53.0,
                    sub_percent=90.0,
                    detail="后台启动 serve/server.py --engine strata",
                    eta_text="本步预计 ~5–10 秒",
                )
                self._launch_strata_on_colab(session, cfg_settings)

            # Step 5: Tunnel extraction & keepalive
            self._set_deployment(
                phase="tunneling",
                step_index=5,
                step_label="建立 Cloudflare 隧道与启动保活",
                percent=54.0,
                sub_percent=15.0,
                detail="提取 *.trycloudflare.com 并启动 12m 保活",
                eta_text="预计 ~5–10 秒",
            )
            self.logs.emit("deploy", "info", "[5/6] 正在等待并提取隧道 URL...")
            tunnel_url = ""
            for t_idx in range(1, 19):
                att = self.attach(session=session, engine_kind=engine_kind, auto_keepalive=False)
                tunnel_url = str(att.get("tunnel_url") or "")
                if tunnel_url:
                    self._set_deployment(
                        phase="tunneling",
                        step_index=5,
                        step_label="Cloudflare 隧道已就绪",
                        percent=55.8,
                        sub_percent=100.0,
                        detail="已提取 *.trycloudflare.com 隧道地址，准备装入权重",
                        eta_text="正在进入权重装载阶段",
                    )
                    break
                self._set_deployment(
                    phase="tunneling",
                    step_index=5,
                    step_label=f"等待 Cloudflare 隧道注册 ({t_idx}/18)...",
                    percent=round(min(55.5, 54.0 + t_idx * 0.1), 1),
                    sub_percent=round(min(92.0, 15.0 + t_idx * 8.0), 1),
                    detail="轮询 cloudflared.log 提取公网 HTTPS 隧道",
                    eta_text="预计 ~5–10 秒",
                )
                time.sleep(3.0)

            if not tunnel_url:
                tunnel_url = self._open_ssh_tunnel_fallback(
                    session, remote_port=8000, engine_kind=engine_kind
                )
                if tunnel_url:
                    self._set_deployment(
                        phase="tunneling",
                        step_index=5,
                        step_label="SSH 备用隧道已就绪",
                        percent=55.8,
                        sub_percent=100.0,
                        detail=f"Cloudflare 限流，已自动降级为本机直连 ({tunnel_url})",
                        eta_text="正在进入权重装载阶段",
                    )
                    self.config.set_selection(session=session, engine_kind=engine_kind, upstream_url=tunnel_url)
                    api_key = self.config.read_credential_file(
                        "strata_api_key" if engine_kind == "strata" else "maya_api_key"
                    )
                    self.proxy.set_upstream(tunnel_url, engine_kind=engine_kind, api_key=api_key)

            if not tunnel_url:
                raise RuntimeError("未检测到 Cloudflare 隧道 URL 且 SSH 备用隧道不可用，请检查远端 cloudflared.log")

            # Step 6: Bind proxy, start keepalive & wait for full weight load into VRAM/RAM
            self._set_deployment(
                phase="warming",
                step_index=6,
                step_label="隧道已连通，正在将权重装入显存与内存...",
                percent=56.0,
                sub_percent=2.0,
                detail="正在初始化 GGUF 索引并流式装载 748B 专家...",
                eta_text="权重装载阶段预计 ~14–18 分钟",
            )
            self.keepalive(enabled=True, session=session, interval_sec=720)
            self._wait_for_engine_ready(session=session, tunnel_url=tunnel_url, engine_kind=engine_kind)
            if self.on_telemetry_refresh is not None:
                self.on_telemetry_refresh()
            self._set_deployment(
                phase="ready",
                step_index=6,
                step_label="部署完成，引擎在线",
                percent=100.0,
                sub_percent=100.0,
                detail="96GB VRAM + 系统内存专家池已全部就绪",
                eta_text="已完成",
            )
            self.logs.emit("deploy", "success", "[6/6] 引擎权重加载完毕，WebUI 与 /v1 推理接口已正式上线！")
        except Exception as exc:
            self._set_deployment(
                phase="error",
                step_index=0,
                step_label="部署失败",
                detail=str(exc),
                eta_text="已中止",
                error=str(exc),
            )
            self.logs.emit("deploy", "error", f"部署异常: {exc}")

    def _run_remote_boot_streaming(
        self,
        *,
        session: str,
        mode_id: str,
        env_exports: str,
        clean_stale_gcs: str,
        clean_stale_api: str,
    ) -> None:
        """Run start_g4_256g.sh detached and stream log chunks + NVMe shard progress every ~4s."""
        runner_script = (
            "#!/usr/bin/env bash\n"
            "set -uo pipefail\n"
            f"{clean_stale_gcs}"
            f"{clean_stale_api}"
            "mkdir -p /content/project-maya\n"
            "tar -xzf /tmp/maya-g4-runtime.tar.gz -C /content/project-maya/\n"
            "cp -f /tmp/maya-ds4.json /content/project-maya/maya-ds4.json\n"
            "cp -f /tmp/pack-meta-256g.tar.gz /content/project-maya/pack-meta-256g.tar.gz\n"
            "chmod +x /tmp/start_g4_256g.sh\n"
            f"env {env_exports} bash /tmp/start_g4_256g.sh\n"
            "rc=$?\n"
            'echo "$rc" > /tmp/studio_boot.rc\n'
            'exit "$rc"\n'
        )
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".sh", delete=False) as tf:
            tf.write(runner_script)
            tmp_runner = Path(tf.name)
        try:
            self._upload_file(session, tmp_runner, "/tmp/studio_boot_runner.sh")
        finally:
            try:
                tmp_runner.unlink()
            except OSError:
                pass

        launch_py = (
            "import subprocess\n"
            "cmd = \"rm -f /tmp/studio_boot.log /tmp/studio_boot.rc /tmp/studio_boot.pid "
            "&& chmod +x /tmp/studio_boot_runner.sh "
            "&& (if command -v stdbuf >/dev/null 2>&1; then "
            "nohup stdbuf -oL -eL bash /tmp/studio_boot_runner.sh > /tmp/studio_boot.log 2>&1 < /dev/null & "
            "else nohup bash /tmp/studio_boot_runner.sh > /tmp/studio_boot.log 2>&1 < /dev/null & fi; "
            "echo $! > /tmp/studio_boot.pid)\"\n"
            "subprocess.run(['bash', '-lc', cmd], check=True)\n"
        )
        rc, out, err = self._run_bounded(
            [self.colab_bin, "exec", "-s", session, "--timeout", "30"],
            stdin_data=launch_py,
            timeout=40.0,
        )
        if rc != 0:
            raise RuntimeError((err or out).strip()[-300:] or "启动远端引导脚本失败")

        if mode_id == "a_dual_disk":
            target_bytes = 346_378_296_480
        elif mode_id in ("b1_gcs", "b2_shm"):
            target_bytes = 110_595_290_592
        else:
            target_bytes = 205_809_923_712

        offset = 0
        prev_bytes = 0
        prev_t = time.monotonic()
        ema_bps = 0.0
        last_dl_log_t = 0.0
        in_download_stage = False
        in_compile_stage = False
        pre_stage = 0  # 0: init, 1: [2/6], 2: [3/6], 3: extra_assets (dspark/vision)
        compile_stage = 0  # 1: [5/6], 2: [6/6], 3: refresher/libcurl, 4: gcc/gcs_tls_pread, 5: cloudflared/maya
        deadline = time.monotonic() + 1800.0
        poll_fail_streak = 0

        while time.monotonic() < deadline:
            poll_py = (
                "import json, os\n"
                f"offset = {offset}\n"
                "chunk = ''\n"
                "new_off = offset\n"
                "if os.path.isfile('/tmp/studio_boot.log'):\n"
                "    try:\n"
                "        with open('/tmp/studio_boot.log', 'rb') as f:\n"
                "            f.seek(offset)\n"
                "            data = f.read(65536)\n"
                "            new_off = offset + len(data)\n"
                "            chunk = data.decode('utf-8', 'replace')\n"
                "    except Exception:\n"
                "        pass\n"
                "rc = None\n"
                "if os.path.isfile('/tmp/studio_boot.rc'):\n"
                "    try:\n"
                "        rc = int(open('/tmp/studio_boot.rc').read().strip())\n"
                "    except Exception:\n"
                "        pass\n"
                "alive = False\n"
                "if os.path.isfile('/tmp/studio_boot.pid'):\n"
                "    try:\n"
                "        pid = int(open('/tmp/studio_boot.pid').read().strip())\n"
                "        os.kill(pid, 0)\n"
                "        alive = True\n"
                "    except Exception:\n"
                "        pass\n"
                "sb = 0\n"
                "for d in ('/content/maya-models', '/mnt/local-scratch/maya-shards', '/dev/shm/maya-s2'):\n"
                "    if os.path.isdir(d):\n"
                "        for dp, _, fns in os.walk(d):\n"
                "            for fn in fns:\n"
                "                if fn.endswith('.gguf') or fn.endswith('.incomplete'):\n"
                "                    fp = os.path.join(dp, fn)\n"
                "                    if not os.path.islink(fp):\n"
                "                        try:\n"
                "                            sb += os.path.getsize(fp)\n"
                "                        except OSError:\n"
                "                            pass\n"
                "print('STUDIO_BOOT_POLL:' + json.dumps({'offset': new_off, 'chunk': chunk, 'rc': rc, 'alive': alive, 'shard_bytes': sb}, ensure_ascii=False))\n"
            )
            p_rc, p_out, _ = self._run_bounded(
                [self.colab_bin, "exec", "-s", session, "--timeout", "20"],
                stdin_data=poll_py,
                timeout=25.0,
            )
            parsed = _extract_marked_json(p_out, "STUDIO_BOOT_POLL:")
            if parsed is None:
                poll_fail_streak += 1
                if poll_fail_streak >= 10:
                    raise RuntimeError("连续多次无法轮询远端部署状态，请检查 Colab 会话连接")
                time.sleep(4.0)
                continue
            poll_fail_streak = 0

            offset = int(parsed.get("offset") or offset)
            chunk = str(parsed.get("chunk") or "")
            boot_rc = parsed.get("rc")
            alive = bool(parsed.get("alive"))
            shard_bytes = int(parsed.get("shard_bytes") or 0)

            for raw_ln in chunk.splitlines():
                ln = raw_ln.replace("\r", "").strip()
                if not ln:
                    continue
                self.logs.emit("deploy", "info", ln)
                pre_stage, in_download_stage, in_compile_stage, compile_stage = _advance_boot_log_stage(
                    ln,
                    pre_stage=pre_stage,
                    in_download_stage=in_download_stage,
                    in_compile_stage=in_compile_stage,
                    compile_stage=compile_stage,
                )

            now = time.monotonic()
            dt = max(0.1, now - prev_t)
            if shard_bytes > prev_bytes and dt > 0.5:
                inst_bps = (shard_bytes - prev_bytes) / dt
                ema_bps = inst_bps if ema_bps <= 0.0 else (0.35 * inst_bps + 0.65 * ema_bps)
            prev_bytes = max(prev_bytes, shard_bytes)
            prev_t = now

            if in_compile_stage:
                compile_map = {
                    1: (49.0, 20.0, "恢复预打包索引与自适应配置"),
                    2: (50.2, 42.0, "准备启动推理服务进程"),
                    3: (51.2, 64.0, "配置 HTTP/2 直连与令牌刷新守护"),
                    4: (52.4, 82.0, "编译 gcs_tls_pread.so 加速库并拉起引擎"),
                    5: (53.5, 96.0, "引擎进程与隧道后台已拉起"),
                }
                c_pct, c_sub, c_lbl = compile_map.get(
                    compile_stage,
                    (51.0, 60.0, "编译 gcs_tls_pread.so 加速库并拉起引擎"),
                )
                self._set_deployment(
                    phase="starting",
                    step_index=4,
                    step_label=c_lbl,
                    percent=c_pct,
                    sub_percent=c_sub,
                    detail="gcc -O2 编译双模态预读库并后台启动 maya.py",
                    eta_text="本步预计 ~15–30 秒",
                )
            elif in_download_stage or shard_bytes > 50_000_000:
                frac = min(1.0, shard_bytes / max(1, target_bytes))
                pct = round(18.0 + 30.0 * frac, 1)
                raw_dl_pct = round(100.0 * frac, 1)
                sub_pct = round(min(99.0, max(20.0 + 76.0 * frac, 98.0 if pre_stage >= 3 else 0.0)), 1)
                cur_gib = shard_bytes / (1024 ** 3)
                tot_gib = target_bytes / (1024 ** 3)
                speed_str = f" · {ema_bps / 1048576:.0f} MiB/s" if ema_bps > 1_048_576 else ""
                if ema_bps > 5_000_000 and shard_bytes < target_bytes:
                    dl_rem = max(0.0, (target_bytes - shard_bytes) / ema_bps)
                    eta = f"分片剩余 ~{_fmt_duration(dl_rem)} · 预计总剩余 ~{_fmt_duration(dl_rem + 920.0)}"
                elif frac >= 0.99:
                    eta = "分片已就绪，即将编译加速库 (~15s)"
                else:
                    eta = "分片拉取预计 ~8–11 分钟 · 随后装入显存 ~15 分钟"
                self._set_deployment(
                    phase="mounting",
                    step_index=3,
                    step_label=f"高速拉取 NVMe 模型分片 ({raw_dl_pct:.1f}%)",
                    percent=pct,
                    sub_percent=sub_pct,
                    detail=f"已拉取 {cur_gib:.1f} / {tot_gib:.1f} GiB{speed_str}",
                    eta_text=eta,
                )
                if now - last_dl_log_t >= 16.0:
                    last_dl_log_t = now
                    self.logs.emit(
                        "deploy",
                        "info",
                        f"[3/6] NVMe 分片进度: {raw_dl_pct:.1f}% ({cur_gib:.1f} / {tot_gib:.1f} GiB{speed_str})",
                    )
            elif pre_stage >= 1:
                pre_map = {
                    1: (15.0, 10.0, "恢复 maya-ds4 运行环境与校验 GPU"),
                    2: (16.5, 16.0, "检查并准备 Python .venv 依赖环境"),
                }
                p_pct, p_sub, p_lbl = pre_map.get(pre_stage, (14.5, 8.0, "初始化远端运行环境..."))
                self._set_deployment(
                    phase="mounting",
                    step_index=3,
                    step_label=p_lbl,
                    percent=p_pct,
                    sub_percent=p_sub,
                    detail="正在准备远端挂载与模型拉取环境...",
                    eta_text="分片拉取预计 ~8–11 分钟 · 随后装入显存 ~15 分钟",
                )

            if boot_rc is not None:
                if int(boot_rc) != 0:
                    raise RuntimeError(f"远端启动脚本失败 (exit={boot_rc})，请查看右侧部署日志")
                return
            if not alive and offset > 0 and p_rc == 0:
                # Re-check rc briefly before exiting
                if boot_rc is None:
                    raise RuntimeError("远端部署进程意外退出，未写入退出码，请检查右侧日志")

            time.sleep(4.0)

        raise RuntimeError("远端启动脚本执行超时 (30m)")

    def _wait_for_engine_ready(self, *, session: str, tunnel_url: str, engine_kind: str) -> None:
        """Wait until the remote engine finishes loading experts into VRAM/RAM and serves :8000."""
        self.logs.emit("deploy", "info", "[6/6] 隧道已建立，正在等待远端引擎完成权重装入并监听 :8000...")
        api_key = self.config.read_credential_file("strata_api_key" if engine_kind == "strata" else "maya_api_key")
        deadline = time.monotonic() + 3600.0
        last_log_check = 0.0
        last_label = ""
        ram_track: dict[str, float] = {}
        log_probe_py = (
            "from pathlib import Path\n"
            "p = Path('/content/project-maya/maya-ds4.log')\n"
            "if p.is_file():\n"
            "    print('\\n'.join(p.read_text(errors='replace').splitlines()[-200:]))\n"
        )

        while time.monotonic() < deadline:
            tel = fetch_engine_telemetry(tunnel_url, engine_kind=engine_kind, api_key=api_key, timeout=4.0)
            if tel.get("online") and (engine_kind == "strata" or tel.get("loaded")):
                return

            now = time.monotonic()
            if engine_kind == "maya" and self.colab_bin and (now - last_log_check >= 8.0):
                last_log_check = now
                rc, out, _ = self._run_bounded(
                    [self.colab_bin, "exec", "-s", session, "--timeout", "15"],
                    stdin_data=log_probe_py,
                    timeout=20.0,
                )
                parsed = None
                if rc == 0 and out:
                    parsed = _parse_maya_warmup_lines(out.splitlines(), ram_track)
                if parsed:
                    self._set_deployment(
                        phase="warming",
                        step_index=6,
                        step_label=parsed["label"],
                        percent=parsed["percent"],
                        sub_percent=parsed["sub_percent"],
                        detail=parsed["detail"],
                        eta_text=parsed["eta_text"],
                    )
                    log_line = f"[6/6] {parsed['label']} · {parsed['detail']} · {parsed['eta_text']}"
                    if log_line != last_label:
                        last_label = log_line
                        self.logs.emit("deploy", "info", log_line)
                elif tel.get("online"):
                    fallback_lbl = "引擎端口 :8000 已监听，正在完成最终权重初始化..."
                    self._set_deployment(
                        phase="warming",
                        step_index=6,
                        step_label=fallback_lbl,
                        percent=99.0,
                        sub_percent=99.0,
                        detail="CUDA 图与预热即将完成",
                        eta_text="预计剩余 < 15s",
                    )
                    if fallback_lbl != last_label:
                        last_label = fallback_lbl
                        self.logs.emit("deploy", "info", f"[6/6] {fallback_lbl}")

            time.sleep(5.0)

        raise RuntimeError("等待远端引擎加载权重超时 (60m)，请查看远端 maya-ds4.log")

    def _launch_strata_on_colab(self, session: str, settings: dict[str, Any]) -> None:
        """Start Strata mode via serve/server.py --engine strata when requested on Colab."""
        model_arg = str(settings.get("strata_model") or "").strip()
        max_ctx = int(settings.get("strata_max_context") or 262144)
        api_key = self.config.read_credential_file("strata_api_key")
        script = (
            "import json, os, subprocess\n"
            f"model_id = {model_arg!r}\n"
            f"max_ctx = {max_ctx!r}\n"
            f"api_key = {api_key!r}\n"
            "cmd = ['bash', '-lc', f\"nohup /content/project-maya/.venv/bin/python /content/project-maya/serve/server.py --engine strata --config /content/project-maya/maya-ds4.json --port 8000 > /content/project-maya/strata-console.log 2>&1 < /dev/null &\"]\n"
            "subprocess.run(cmd, check=False)\n"
        )
        self._run_bounded([self.colab_bin, "exec", "-s", session, "--timeout", "45"], stdin_data=script, timeout=55.0)

    def stop_session(self, *, session: str = "", confirm: bool = False) -> dict[str, Any]:
        """Release active Colab instance ONLY when confirm is explicitly True."""
        if confirm is not True:
            return {"ok": False, "error": "必须传入 confirm: true 才可释放云端 Colab 实例"}

        sess = (session or self.config.selected_session or "easycolab").strip()
        self.keepalive(enabled=False, session=sess)
        if self._ssh_tunnel_session == sess:
            self._stop_ssh_tunnel()

        res = self._run_bridge("stop_session", sess, timeout=35.0)
        if res is None and self.colab_bin:
            rc, out, err = self._run_bounded([self.colab_bin, "stop", "-s", sess], timeout=35.0)
            res = {"ok": rc == 0, "stopped_count": 1 if rc == 0 else 0, "error": (err or out).strip()}

        if res is None:
            return {"ok": False, "error": "未找到 colab CLI 或 colab_cli"}

        if res.get("ok"):
            with self._lock:
                self._colab_state["gpu_name"] = ""
                self._colab_state["mounts"] = {}
                self._colab_state["vm_region"] = {}
            self._set_deployment(
                phase="idle",
                step_index=0,
                step_label="",
                percent=0.0,
                sub_percent=None,
                detail="",
                eta_text="",
                error="",
            )
            if self.config.engine_kind == "maya":
                self.config.set_selection(upstream_url="")
                self.proxy.set_upstream("", engine_kind="maya", api_key="")
                if self.on_telemetry_refresh is not None:
                    self.on_telemetry_refresh()
            self.refresh_auth_status(log_event=False)
            self.logs.emit("colab", "warn", f"已释放 Colab 会话 '{sess}'")
        else:
            self.logs.emit("colab", "error", f"释放 Colab 会话失败: {res.get('error', 'unknown')}")
        return res

    def exec_command(self, *, preset: str = "", command: str = "", session: str = "") -> dict[str, Any]:
        """Run a safe diagnostic preset or audited custom shell command on Colab or locally."""
        sess = (session or self.config.selected_session or "easycolab").strip()
        preset_key = (preset or "custom").strip().lower()
        t0 = time.perf_counter()

        if preset_key == "handoff_easycolab" or (
            preset_key == "custom" and (command or "").strip().lower() in ("/handoff-easycolab", "handoff-easycolab")
        ):
            res = self.handoff_to_easycolab(session=sess, confirm=True, clean_models=True, launch_easycolab=True)
            msg = res.get("message") or res.get("error") or ""
            return {
                "ok": bool(res.get("ok")),
                "preset": "handoff_easycolab",
                "exit_code": 0 if res.get("ok") else 400,
                "stdout": msg,
                "stderr": "" if res.get("ok") else msg,
                "output": msg,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        if preset_key == "colab_usage":
            snap = self.refresh_auth_status(log_event=False)
            out_lines = [
                f"logged_in: {snap.get('logged_in')}",
                f"paid_balance: {snap.get('paid_balance')} CU",
                f"burn_rate_hourly: {snap.get('burn_rate_hourly')} CU/h",
                f"active_assignments: {snap.get('active_assignments')}",
                f"keepalive_running: {snap.get('keepalive_running')}",
                f"sessions: {json.dumps(snap.get('sessions', []), ensure_ascii=False)}",
            ]
            output = "\n".join(out_lines)
            self.logs.emit("cmd", "info", f"[preset:colab_usage] balance={snap.get('paid_balance')} CU")
            for line in out_lines:
                self.logs.emit("cmd", "info", line)
            return {
                "ok": True,
                "preset": preset_key,
                "exit_code": 0,
                "stdout": output,
                "stderr": "",
                "output": output,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        preset_cmds = {
            "nvidia_smi": "nvidia-smi",
            "mounts": "df -h && echo '--- MOUNTS ---' && mount | grep -E '/mnt/|/dev/shm' || true",
            "tail_engine": "tail -n 60 /content/project-maya/maya-ds4.log 2>/dev/null || tail -n 60 /content/project-maya/maya-console.log 2>/dev/null || echo 'no engine log'",
            "processes": (
                "ps -ef | grep -E 'maya\\.py|maya-ds4|serve/server\\.py|strata|cloudflared|hf_ro_fuse|gcsfuse|refresher' | grep -v grep || true; "
                "echo '--- TUNNEL LOG ---'; "
                "grep -hoE 'https://[a-zA-Z0-9-]+\\.trycloudflare\\.com' /content/project-maya/cloudflared.log /tmp/cloudflared.log 2>/dev/null | tail -n 5 || true"
            ),
        }

        if preset_key == "custom":
            shell_cmd = (command or "").strip()
            if not shell_cmd:
                return {"ok": False, "error": "custom 命令不能为空", "exit_code": 400, "stdout": "", "stderr": "", "output": ""}
            self.logs.emit("cmd", "warn", f"[custom cmd] session={sess} cmd={shell_cmd}")
        elif preset_key in preset_cmds:
            shell_cmd = preset_cmds[preset_key]
            self.logs.emit("cmd", "info", f"[preset:{preset_key}] session={sess}")
        else:
            return {"ok": False, "error": f"未知命令预设: {preset_key}", "exit_code": 400, "stdout": "", "stderr": "", "output": ""}

        if not self.colab_bin:
            return {"ok": False, "error": "未找到 colab CLI 可执行文件", "exit_code": 127, "stdout": "", "stderr": "", "output": ""}

        remote_py = (
            "import subprocess, sys\n"
            f"cmd = {shell_cmd!r}\n"
            "p = subprocess.run(['bash', '-lc', cmd], capture_output=True, text=True)\n"
            "if p.stdout:\n"
            "    sys.stdout.write(p.stdout)\n"
            "if p.stderr:\n"
            "    sys.stderr.write(p.stderr)\n"
            "sys.stdout.flush()\n"
            "sys.stderr.flush()\n"
            "if p.returncode != 0:\n"
            "    print(f'__EXIT_CODE__:{p.returncode}')\n"
        )
        rc, out, err = self._run_bounded(
            [self.colab_bin, "exec", "-s", sess, "--timeout", "45"],
            stdin_data=remote_py,
            timeout=58.0,
        )
        dur = round((time.perf_counter() - t0) * 1000.0, 1)
        m_ec = re.search(r"__EXIT_CODE__:(\d+)", out)
        cmd_rc = int(m_ec.group(1)) if m_ec else rc
        clean_out = re.sub(r"__EXIT_CODE__:\d+\n?", "", out).strip()
        combined = clean_out if not err.strip() else f"{clean_out}\n{err.strip()}".strip()

        out_lines = [ln for ln in clean_out.splitlines() if ln.strip()]
        if out_lines:
            max_emit = 60
            for ln in out_lines[:max_emit]:
                self.logs.emit("cmd", "info" if cmd_rc == 0 else "warn", ln)
            if len(out_lines) > max_emit:
                self.logs.emit("cmd", "info", f"... (已省略 {len(out_lines) - max_emit} 行输出)")
        elif not err.strip():
            self.logs.emit("cmd", "info", f"[{preset_key}] (无输出, exit={cmd_rc}, {dur}ms)")

        if err.strip():
            for ln in err.strip().splitlines()[:20]:
                if ln.strip():
                    self.logs.emit("cmd", "warn", ln)

        if preset_key == "custom":
            self.logs.emit("cmd", "info" if cmd_rc == 0 else "warn", f"[custom cmd done] exit={cmd_rc} duration={dur}ms")

        return {
            "ok": rc == 0 and cmd_rc == 0,
            "preset": preset_key,
            "exit_code": cmd_rc,
            "stdout": clean_out,
            "stderr": err.strip(),
            "output": combined,
            "duration_ms": dur,
        }

    @staticmethod
    def discover_easycolab_bundle() -> dict[str, str]:
        """Locate local EasyColab.app resources and venv Python via standard paths (no private hardcoding)."""
        candidates: list[Path] = []
        env_dir = os.environ.get("EASYCOLAB_APP_DIR", "").strip()
        if env_dir:
            candidates.append(Path(env_dir).expanduser())
        candidates.extend(
            [
                Path("/Applications/EasyColab.app"),
                Path.home() / "Applications" / "EasyColab.app",
            ]
        )
        app_path: Path | None = None
        res_dir: Path | None = None
        for cand in candidates:
            if (cand / "Contents" / "Resources" / "app.py").is_file():
                app_path = cand
                res_dir = cand / "Contents" / "Resources"
                break
            if (cand / "app.py").is_file():
                res_dir = cand
                if (cand / "EasyColab.app").is_dir():
                    app_path = cand / "EasyColab.app"
                break

        venv_py = Path.home() / "Library" / "Application Support" / "EasyColab" / "venv" / "bin" / "python"
        return {
            "installed": "1" if (app_path or res_dir) else "",
            "app_path": str(app_path) if app_path else "",
            "res_dir": str(res_dir) if res_dir else "",
            "app_py": str(res_dir / "app.py") if res_dir and (res_dir / "app.py").is_file() else "",
            "runtime_auth_py": str(res_dir / "runtime_auth.py") if res_dir and (res_dir / "runtime_auth.py").is_file() else "",
            "venv_python": str(venv_py) if venv_py.is_file() else "",
        }

    def handoff_to_easycolab(
        self,
        *,
        session: str = "",
        confirm: bool = False,
        clean_models: bool = True,
        launch_easycolab: bool = True,
    ) -> dict[str, Any]:
        """Non-destructively clear Maya LLM runtime/cache while keeping Colab VM alive and hand off to EasyColab."""
        if confirm is not True:
            return {"ok": False, "error": "必须传入 confirm: true 才可执行热切 EasyColab 清场"}
        if not self.colab_bin:
            return {"ok": False, "error": "未找到 colab CLI 可执行文件"}

        sess = (session or self.config.selected_session or "easycolab").strip()
        with self._lock:
            if self._deploy_thread is not None and self._deploy_thread.is_alive():
                return {"ok": False, "error": "当前有部署任务正在运行，请等待或停止后再热切"}
            if self._handoff_thread is not None and self._handoff_thread.is_alive():
                return {"ok": False, "error": "热切 EasyColab 任务已在执行中，请查看右侧日志"}

            gpu_label = str(self._colab_state.get("selected_gpu") or self.config.selected_gpu or "G4").upper()
            self._handoff_thread = threading.Thread(
                target=self._handoff_worker,
                args=(sess, gpu_label, bool(clean_models), bool(launch_easycolab)),
                name="studio-easycolab-handoff",
                daemon=True,
            )
            self._handoff_thread.start()

        return {
            "ok": True,
            "started": True,
            "session": sess,
            "message": f"已启动保留 Colab VM '{sess}' 的热切任务，正在清场腾出显存与磁盘...",
        }

    def _handoff_worker(self, sess: str, gpu_label: str, clean_models: bool, launch_easycolab: bool) -> None:
        try:
            self.logs.emit(
                "colab",
                "info",
                f"[热切 EasyColab] 开始清理 '{sess}' 上的 Maya LLM 占用（绝不释放 Colab {gpu_label} 实例）...",
            )
            self.keepalive(enabled=False, session=sess)
            if self._ssh_tunnel_session == sess:
                self._stop_ssh_tunnel()

            rm_block = (
                "    for p in ('/content/maya-models', '/content/project-maya', '/dev/shm/mmproj'):\n"
                "        shutil.rmtree(p, ignore_errors=True)\n"
                "    import glob\n"
                "    for pat in ('/tmp/maya-*', '/tmp/hf-*', '/tmp/hf_ro_fuse*', '/tmp/gcs*', '/tmp/start_g4_256g.sh', '/tmp/studio_boot*', '/dev/shm/maya*', '/dev/shm/.maya*'):\n"
                "        for m in glob.glob(pat):\n"
                "            if os.path.isdir(m):\n"
                "                shutil.rmtree(m, ignore_errors=True)\n"
                "            else:\n"
                "                try:\n"
                "                    os.remove(m)\n"
                "                except OSError:\n"
                "                    pass\n"
                if clean_models
                else "    pass\n"
            )
            cleanup_py = (
                "import json, os, shutil, subprocess, time\n"
                "for pat in ('/content/project-maya/maya.py', '/content/project-maya/serve/server.py', '/content/project-maya/build/maya-ds4', 'maya_url_token_refresher', 'cloudflared'):\n"
                "    subprocess.run(['pkill', '-9', '-f', pat], check=False)\n"
                "time.sleep(1.0)\n"
                "for mp in ('/mnt/hf', '/mnt/gcs'):\n"
                "    subprocess.run(['fusermount3', '-u', mp], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "    subprocess.run(['umount', '-l', mp], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "subprocess.run(['pkill', '-9', '-f', 'hf_ro_fuse|gcsfuse'], check=False)\n"
                "if True:\n"
                f"{rm_block}"
                "gpu_name = ''\n"
                "vram_used = 0\n"
                "vram_total = 0\n"
                "try:\n"
                "    out = subprocess.check_output(['nvidia-smi', '--query-gpu=name,memory.used,memory.total', '--format=csv,noheader,nounits'], text=True).strip().splitlines()[0]\n"
                "    parts = [x.strip() for x in out.split(',')]\n"
                "    gpu_name = parts[0]\n"
                "    vram_used = int(float(parts[1]))\n"
                "    vram_total = int(float(parts[2]))\n"
                "except Exception:\n"
                "    pass\n"
                "du = shutil.disk_usage('/content' if os.path.isdir('/content') else '/')\n"
                "disk_avail_gb = round(du.free / (1024 ** 3), 1)\n"
                "ram_avail_gb = 0.0\n"
                "try:\n"
                "    for ln in open('/proc/meminfo'):\n"
                "        if ln.startswith('MemAvailable:'):\n"
                "            ram_avail_gb = round(int(ln.split()[1]) / (1024 ** 2), 1)\n"
                "            break\n"
                "except Exception:\n"
                "    pass\n"
                "print('STUDIO_CLEANUP_JSON:' + json.dumps({'gpu_name': gpu_name, 'vram_used_mb': vram_used, 'vram_total_mb': vram_total, 'ram_avail_gb': ram_avail_gb, 'disk_avail_gb': disk_avail_gb}, ensure_ascii=False))\n"
            )
            rc, out, err = self._run_bounded(
                [self.colab_bin, "exec", "-s", sess, "--timeout", "45"],
                stdin_data=cleanup_py,
                timeout=60.0,
            )
            stats = _extract_marked_json(out, "STUDIO_CLEANUP_JSON:")
            if rc != 0 or stats is None:
                detail = (err or out or "").strip()[-300:] or f"rc={rc}"
                self.logs.emit("colab", "error", f"[热切 EasyColab] 远端清场失败: {detail}")
                return

            with self._lock:
                self._colab_state["gpu_name"] = ""
                self._colab_state["mounts"] = {}
                self._colab_state["vm_region"] = {}
            self._set_deployment(
                phase="idle",
                step_index=0,
                step_label="",
                percent=0.0,
                sub_percent=None,
                detail="",
                eta_text="",
                error="",
            )
            self.config.set_selection(upstream_url="")
            self.proxy.set_upstream("", engine_kind="maya", api_key="")
            if self.on_telemetry_refresh is not None:
                self.on_telemetry_refresh()

            self.logs.emit(
                "colab",
                "success",
                f"[热切 EasyColab] 远端清场完成（VM 已保留）: GPU={stats.get('gpu_name') or gpu_label}, "
                f"VRAM 占用 {stats.get('vram_used_mb')}/{stats.get('vram_total_mb')} MiB, "
                f"可用内存 {stats.get('ram_avail_gb')} GiB, 磁盘可用 {stats.get('disk_avail_gb')} GiB",
            )

            if not launch_easycolab:
                return

            ec = self.discover_easycolab_bundle()
            if not ec.get("installed"):
                self.logs.emit(
                    "colab",
                    "info",
                    "[热切 EasyColab] 本机未检测到 EasyColab.app，但云端算力与空间已清场完毕，可直接从任意 EasyColab 端接管此实例。",
                )
                return

            # Align EasyColab macOS wakeGPUChoiceV2 so clicking Wake won't accidentally discard the preserved GPU shape
            if sys.platform == "darwin":
                subprocess.run(
                    ["defaults", "write", "app.easycolab.studio.macos", "wakeGPUChoiceV2", "-string", gpu_label],
                    check=False,
                )

            if ec.get("app_py") and ec.get("runtime_auth_py"):
                self.logs.emit("colab", "info", "[热切 EasyColab] 正在上传 EasyColab 多模型服务端并拉起通道...")
                self._upload_file(sess, Path(ec["app_py"]), "/content/app.py")
                self._upload_file(sess, Path(ec["runtime_auth_py"]), "/content/runtime_auth.py")

                admin_pw = secrets.token_urlsafe(36)
                launcher_src = (
                    "import contextlib, os, re, shutil, signal, subprocess, sys, time, urllib.parse\n"
                    "sys.path.insert(0, '/content')\n"
                    "import app as ec_app\n"
                    "from runtime_auth import authenticated_ingress, GRADIO_INGRESS, GRADIO_BACKEND\n"
                    "from gradio import networking\n"
                    "pw = os.environ.pop('EASYCOLAB_ADMIN_PASSWORD', '')\n"
                    "ingress_ctx = authenticated_ingress(pw) if pw else contextlib.nullcontext()\n"
                    "signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0)))\n"
                    "with ingress_ctx:\n"
                    "    ui = ec_app.create_ui()\n"
                    "    ui.queue()\n"
                    "    fapp, _, _ = ui.launch(server_name='127.0.0.1', server_port=GRADIO_BACKEND, share=False, inline=False, prevent_thread_lock=True, css=ec_app.CUSTOM_CSS)\n"
                    "    ec_app.attach_macos_api_routes(fapp)\n"
                    "    share_url = ''\n"
                    "    try:\n"
                    "        tunnel = networking.setup_tunnel(local_host='127.0.0.1', local_port=GRADIO_INGRESS, share_token=ui.share_token, share_server_address=None, share_server_tls_certificate=None)\n"
                    "        share_url = urllib.parse.urlsplit(tunnel)._replace(scheme='https').geturl()\n"
                    "    except Exception as exc:\n"
                    "        print(f'Gradio tunnel fallback to cloudflared ({exc})', flush=True)\n"
                    "        cf_bin = shutil.which('cloudflared') or '/usr/local/bin/cloudflared'\n"
                    "        if not os.path.isfile(cf_bin):\n"
                    "            subprocess.run(['curl', '-fsSL', 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64', '-o', cf_bin], check=True)\n"
                    "            os.chmod(cf_bin, 0o755)\n"
                    "        cf_log = '/content/easycolab_cf.log'\n"
                    "        if os.path.exists(cf_log): os.remove(cf_log)\n"
                    "        subprocess.Popen([cf_bin, 'tunnel', '--no-autoupdate', '--url', f'http://127.0.0.1:{GRADIO_INGRESS}'], stdout=open(cf_log, 'w'), stderr=subprocess.STDOUT)\n"
                    "        cf_re = re.compile(r'https://[a-zA-Z0-9-]+\\.trycloudflare\\.com')\n"
                    "        for _ in range(45):\n"
                    "            time.sleep(1)\n"
                    "            if os.path.exists(cf_log):\n"
                    "                m = cf_re.search(open(cf_log, errors='replace').read())\n"
                    "                if m:\n"
                    "                    share_url = m.group(0)\n"
                    "                    break\n"
                    "        if not share_url: raise RuntimeError('cloudflared tunnel failed')\n"
                    "    print('EasyColab URL: ' + share_url, flush=True)\n"
                    "    try: ui.block_thread()\n"
                    "    finally: ui.close()\n"
                )
                remote_boot = (
                    "import os, re, shutil, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "if not shutil.which('nginx'):\n"
                    "    subprocess.run(['apt-get', 'update', '-qq'], check=False)\n"
                    "    subprocess.run(['apt-get', 'install', '-y', '-qq', 'nginx-light'], check=False)\n"
                    "    subprocess.run(['service', 'nginx', 'stop'], check=False)\n"
                    "if not os.path.exists('/content/DiffSynth-Studio'):\n"
                    "    subprocess.run(['git', 'clone', '--depth', '1', 'https://github.com/modelscope/DiffSynth-Studio.git', '/content/DiffSynth-Studio'], check=True)\n"
                    "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-U', 'transformers', 'accelerate', 'bitsandbytes', 'huggingface_hub', 'hf_transfer', 'qwen-vl-utils', 'einops', 'kernels>=0.17.2,<0.18.0', 'av', 'gradio', 'modelscope', 'imageio', 'imageio-ffmpeg', 'scipy', 'soundfile', 'librosa'], check=True)\n"
                    "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '--no-deps', 'fla-core', 'flash-linear-attention', 'causal-conv1d'], check=False)\n"
                    "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-e', '/content/DiffSynth-Studio'], check=True)\n"
                    "for p in ('python.*/content/app.py', 'easycolab_launcher', 'cloudflared.*7860', 'nginx'):\n"
                    "    subprocess.run(['pkill', '-9', '-f', p], check=False)\n"
                    "time.sleep(1.0)\n"
                    f"Path('/content/easycolab_launcher.py').write_text({launcher_src!r}, encoding='utf-8')\n"
                    "if os.path.exists('/content/easycolab_server.log'): os.remove('/content/easycolab_server.log')\n"
                    "env = dict(os.environ)\n"
                    f"env['EASYCOLAB_ADMIN_PASSWORD'] = {admin_pw!r}\n"
                    "env['EASYCOLAB_IDLE_TIMEOUT_MINUTES'] = '0'\n"
                    "subprocess.Popen([sys.executable, '-u', '/content/easycolab_launcher.py'], cwd='/content', env=env, stdout=open('/content/easycolab_server.log', 'w'), stderr=subprocess.STDOUT, start_new_session=True)\n"
                    "url_re = re.compile(r'^EasyColab URL: (https://\\S+)$', re.MULTILINE)\n"
                    "found = ''\n"
                    "for _ in range(75):\n"
                    "    time.sleep(2)\n"
                    "    if os.path.exists('/content/easycolab_server.log'):\n"
                    "        m = url_re.search(open('/content/easycolab_server.log', errors='replace').read())\n"
                    "        if m:\n"
                    "            found = m.group(1)\n"
                    "            break\n"
                    "print('EASYCOLAB_URL_OUT:' + found)\n"
                )
                rc_b, out_b, err_b = self._run_bounded(
                    [self.colab_bin, "exec", "-s", sess, "--timeout", "240"],
                    stdin_data=remote_boot,
                    timeout=260.0,
                )
                ec_url = ""
                for ln in out_b.splitlines():
                    if ln.startswith("EASYCOLAB_URL_OUT:"):
                        ec_url = ln.split(":", 1)[1].strip().rstrip("/")
                        break
                if rc_b == 0 and ec_url:
                    if sys.platform == "darwin":
                        plist_domain = "app.easycolab.studio.macos"
                        pw_map: dict[str, str] = {}
                        try:
                            raw_pl = subprocess.check_output(["defaults", "export", plist_domain, "-"], stderr=subprocess.DEVNULL)
                            pl = plistlib.loads(raw_pl)
                            if isinstance(pl.get("adminPasswordsByURL"), dict):
                                pw_map = {str(k): str(v) for k, v in pl["adminPasswordsByURL"].items()}
                        except Exception:
                            pw_map = {}
                        pw_map[ec_url] = admin_pw
                        subprocess.run(["defaults", "write", plist_domain, "colabServerURL", "-string", ec_url], check=False)
                        flat_kv = [x for k, v in pw_map.items() for x in (k, v)]
                        subprocess.run(["defaults", "write", plist_domain, "adminPasswordsByURL", "-dict", *flat_kv], check=False)
                        if ec.get("app_path"):
                            subprocess.run(["open", "-a", ec["app_path"]], check=False)
                    self.logs.emit(
                        "colab",
                        "success",
                        f"已热切至 EasyColab：远端 MiniMax-H3 工作台已在 {gpu_label} 实例上线 ({mask_url(ec_url)})；请切换到 EasyColab 窗口使用（如窗口早先已打开，重开一次即可载入新连接）。",
                    )
                    return

                self.logs.emit(
                    "colab",
                    "warn",
                    f"[热切 EasyColab] 自动拉起隧道未返回新地址 ({(err_b or out_b).strip()[-200:]})，但云端已完成清场；正为你打开 EasyColab，请在窗口内选 {gpu_label} 点「唤醒并部署」。",
                )

            if sys.platform == "darwin" and ec.get("app_path"):
                subprocess.run(["open", "-a", ec["app_path"]], check=False)
                self.logs.emit("colab", "success", "已清场并拉起 EasyColab 客户端。")
        except Exception as exc:
            self.logs.emit("colab", "error", f"[热切 EasyColab] 异常: {exc}")


def shlex_quote(s: str) -> str:
    """POSIX shell quote helper."""
    if not s:
        return "''"
    if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", s):
        return s
    return "'" + s.replace("'", "'\"'\"'") + "'"
