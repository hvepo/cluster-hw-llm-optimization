#!/usr/bin/env python3
"""Cross-OS configuration, LM Studio path resolution, and HTTP helpers for cluster-hw-llm-optimization."""
import glob
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_WSL_UNC_RE = re.compile(r"^(?:\\\\|//)(?:wsl\.localhost|wsl\$)[\\/][^\\/]+([\\/].*)?$", re.IGNORECASE)
_MNT_DRIVE_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")


def detect_platform():
    sysname = platform.system().lower()
    if sysname.startswith("windows"):
        return "windows"
    if sysname == "darwin":
        return "macos"
    try:
        with open("/proc/version", "r", encoding="utf-8", errors="ignore") as f:
            v = f.read().lower()
        if "microsoft" in v or "wsl" in v:
            return "wsl"
    except OSError:
        pass
    return "linux"


def resolve_host_binary(name):
    """Locate host binaries (nvidia-smi, powershell.exe, cmd.exe, wsl.exe, wslpath) even under stripped IDE MCP PATHs."""
    found = shutil.which(name)
    if found:
        return found
    plat = detect_platform()
    low = name.lower()
    candidates = []
    if low in ("nvidia-smi", "nvidia-smi.exe"):
        if plat == "wsl":
            candidates = [
                "/usr/lib/wsl/lib/nvidia-smi",
                "/usr/bin/nvidia-smi",
                "/mnt/c/Windows/System32/nvidia-smi.exe",
                "/mnt/c/Program Files/NVIDIA Corporation/NVSMI/nvidia-smi.exe",
            ]
        elif plat == "windows":
            sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
            pfiles = os.environ.get("ProgramFiles") or r"C:\Program Files"
            candidates = [
                os.path.join(sysroot, "System32", "nvidia-smi.exe"),
                os.path.join(pfiles, "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe"),
            ]
        else:
            candidates = ["/usr/bin/nvidia-smi", "/usr/local/bin/nvidia-smi"]
    elif low in ("powershell.exe", "powershell"):
        if plat == "wsl":
            candidates = [
                "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
                "/mnt/c/Program Files/PowerShell/7/pwsh.exe",
            ]
        elif plat == "windows":
            sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
            pfiles = os.environ.get("ProgramFiles") or r"C:\Program Files"
            candidates = [
                os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
                os.path.join(pfiles, "PowerShell", "7", "pwsh.exe"),
            ]
    elif low in ("cmd.exe", "cmd"):
        if plat == "wsl":
            candidates = ["/mnt/c/Windows/System32/cmd.exe"]
        elif plat == "windows":
            sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
            candidates = [os.path.join(sysroot, "System32", "cmd.exe")]
    elif low in ("wsl.exe", "wsl"):
        if plat == "windows":
            sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
            candidates = [os.path.join(sysroot, "System32", "wsl.exe")]
        elif plat == "wsl":
            candidates = ["/mnt/c/Windows/System32/wsl.exe"]
    elif low == "wslpath":
        candidates = ["/usr/bin/wslpath", "/bin/wslpath"]

    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return name


def normalize_local_path(raw_path, target_plat=None):
    """Translate a filesystem path across Windows <-> WSL/POSIX boundaries for the current (or target) platform."""
    if not raw_path:
        return raw_path
    p = str(raw_path).strip()
    if not p:
        return p
    plat = target_plat or detect_platform()

    if plat in ("wsl", "linux", "macos"):
        m_unc = _WSL_UNC_RE.match(p)
        if m_unc:
            tail = (m_unc.group(1) or "/").replace("\\", "/")
            return tail if tail.startswith("/") else "/" + tail
        m_drv = _WIN_DRIVE_RE.match(p)
        if m_drv:
            drv = m_drv.group(1).lower()
            rest = m_drv.group(2).replace("\\", "/").lstrip("/")
            return f"/mnt/{drv}/{rest}" if rest else f"/mnt/{drv}"
        return p

    if plat == "windows":
        m_mnt = _MNT_DRIVE_RE.match(p)
        if m_mnt:
            drv = m_mnt.group(1).upper()
            rest = (m_mnt.group(2) or "").replace("/", "\\")
            return f"{drv}:\\{rest}" if rest else f"{drv}:\\"
        if p.startswith("/"):
            distro = os.environ.get("WSL_DISTRO_NAME")
            if not distro:
                try:
                    wsl_bin = resolve_host_binary("wsl.exe")
                    w = subprocess.check_output(
                        [wsl_bin, "-e", "wslpath", "-w", p],
                        stdin=subprocess.DEVNULL,
                        text=True,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                    ).strip()
                    if w:
                        return w
                except Exception:
                    distro = "Ubuntu"
            if distro:
                rel = p.lstrip("/").replace("/", "\\")
                return f"\\\\wsl.localhost\\{distro}\\{rel}"
        return p

    return p


def find_repo_root(start=None):
    env_root = normalize_local_path(os.environ.get("CLUSTER_REPO_ROOT"))
    if env_root and os.path.isdir(env_root):
        return os.path.abspath(env_root)

    here = os.path.abspath(start or os.path.dirname(__file__))
    for candidate in (here, os.path.dirname(here), os.path.dirname(os.path.dirname(here))):
        marker = os.path.join(candidate, "repo_root.txt")
        if os.path.isfile(marker):
            with open(marker, "r", encoding="utf-8") as f:
                p = normalize_local_path(f.read().strip())
            if p and os.path.isdir(p):
                return os.path.abspath(p)
        if os.path.isfile(os.path.join(candidate, "cluster.example.json")):
            return candidate
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _deep_merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _win_userprofile_from_wsl():
    if os.environ.get("CLUSTER_WIN_HOME"):
        return os.environ["CLUSTER_WIN_HOME"]
    try:
        cmd_bin = resolve_host_binary("cmd.exe")
        out = subprocess.check_output(
            [cmd_bin, "/c", "echo", "%USERPROFILE%"],
            stdin=subprocess.DEVNULL,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
        if out and "%" not in out:
            return normalize_local_path(out, "wsl")
    except Exception:
        pass
    return None


def resolve_path_token(val, plat=None):
    if not val or (val.startswith("<") and val.endswith(">")):
        return None
    return val


def load_cluster_config(repo_root=None):
    root = find_repo_root(repo_root)
    ex_path = os.path.join(root, "cluster.example.json")
    loc_path = os.path.join(root, "cluster.local.json")
    with open(ex_path, encoding="utf-8") as f:
        cfg = json.load(f)
    if os.path.isfile(loc_path):
        with open(loc_path, encoding="utf-8") as f:
            cfg = _deep_merge(cfg, json.load(f))

    # Drop nodes explicitly marked disabled (enabled=false or disabled=true) in cluster.local.json
    nodes = cfg.get("nodes")
    if isinstance(nodes, dict):
        cfg["nodes"] = {
            k: v
            for k, v in nodes.items()
            if not (isinstance(v, dict) and (v.get("enabled") is False or v.get("disabled") is True))
        }

    # Environment variable overrides
    if os.environ.get("CLUSTER_LOCAL_NODE"):
        cfg["local_node"] = os.environ["CLUSTER_LOCAL_NODE"]
    if os.environ.get("CLUSTER_TORRE_URL"):
        cfg["nodes"]["torre"]["base_url"] = os.environ["CLUSTER_TORRE_URL"]
    if os.environ.get("CLUSTER_PORTATIL_URL"):
        cfg["nodes"]["portatil"]["base_url"] = os.environ["CLUSTER_PORTATIL_URL"]
    if os.environ.get("CLUSTER_LMS_HOME"):
        local_node = cfg.get("local_node", "torre")
        if local_node in cfg.get("nodes", {}):
            cfg["nodes"][local_node].setdefault("paths", {})["lmstudio_home"] = os.environ["CLUSTER_LMS_HOME"]
    return cfg


def resolve_local_lmstudio_home(cfg=None, node=None):
    plat = detect_platform()
    if cfg is None:
        cfg = load_cluster_config()
    node = node or cfg.get("local_node", "torre")
    paths = cfg.get("nodes", {}).get(node, {}).get("paths", {})
    explicit = os.environ.get("CLUSTER_LMS_HOME") or resolve_path_token(paths.get("lmstudio_home"), plat)
    if explicit:
        return explicit
    if plat in ("windows", "linux", "macos"):
        return os.path.join(os.path.expanduser("~"), ".lmstudio")
    # WSL: try native Linux first if running there, else Windows host %USERPROFILE%\.lmstudio
    wsl_home = os.path.join(os.path.expanduser("~"), ".lmstudio")
    if os.path.isdir(os.path.join(wsl_home, ".internal")):
        return wsl_home
    win_home = _win_userprofile_from_wsl()
    if win_home:
        return os.path.join(win_home, ".lmstudio")
    return wsl_home


def resolve_lms_cli(cfg=None, node=None):
    plat = detect_platform()
    if cfg is None:
        cfg = load_cluster_config()
    node = node or cfg.get("local_node", "torre")
    paths = cfg.get("nodes", {}).get(node, {}).get("paths", {})
    explicit = os.environ.get("CLUSTER_LMS_CLI") or resolve_path_token(paths.get("lms_cli"), plat)
    if explicit and os.path.exists(explicit):
        return explicit
    lms_home = resolve_local_lmstudio_home(cfg, node=node)
    exe = "lms.exe" if plat in ("windows", "wsl") else "lms"
    cand = os.path.join(lms_home, "bin", exe)
    if os.path.exists(cand):
        return cand
    return exe


def resolve_win_python(cfg=None):
    if os.environ.get("CLUSTER_WIN_PYTHON"):
        return os.environ["CLUSTER_WIN_PYTHON"]
    if cfg is None:
        cfg = load_cluster_config()
    for n in cfg.get("nodes", {}).values():
        p = resolve_path_token(n.get("paths", {}).get("win_python"))
        if p and os.path.exists(p):
            return p
    plat = detect_platform()
    if plat == "windows":
        import sys
        return sys.executable
    if plat == "wsl":
        win_home = _win_userprofile_from_wsl()
        if win_home:
            for rel in (
                "AppData/Local/Python/bin/python.exe",
                "AppData/Local/Programs/Python/Python315/python.exe",
                "AppData/Local/Programs/Python/Python314/python.exe",
                "AppData/Local/Programs/Python/Python313/python.exe",
                "AppData/Local/Programs/Python/Python312/python.exe",
                "AppData/Local/Programs/Python/Python311/python.exe",
            ):
                cand = os.path.join(win_home, rel)
                if os.path.isfile(cand):
                    return cand
        for sys_cand in (
            "/mnt/c/Python315/python.exe",
            "/mnt/c/Python314/python.exe",
            "/mnt/c/Python313/python.exe",
            "/mnt/c/Python312/python.exe",
        ):
            if os.path.isfile(sys_cand):
                return sys_cand
    return "python.exe"


def resolve_afterburner_cfg(cfg=None):
    if os.environ.get("CLUSTER_AFTERBURNER_CFG"):
        return os.environ["CLUSTER_AFTERBURNER_CFG"]
    if cfg is None:
        cfg = load_cluster_config()
    torre_paths = cfg.get("nodes", {}).get("torre", {}).get("paths", {})
    explicit = resolve_path_token(torre_paths.get("afterburner_cfg"))
    if explicit and os.path.isfile(explicit):
        return explicit
    base = (
        r"C:\Program Files (x86)\MSI Afterburner\Profiles"
        if detect_platform() == "windows"
        else "/mnt/c/Program Files (x86)/MSI Afterburner/Profiles"
    )
    if os.path.isdir(base):
        for fn in sorted(os.listdir(base)):
            if fn.startswith("VEN_10DE") and fn.endswith(".cfg"):
                return os.path.join(base, fn)
    return None


def node_for_model(model_key, cfg=None):
    if cfg is None:
        cfg = load_cluster_config()
    for node_name, node_cfg in cfg.get("nodes", {}).items():
        for pfx in node_cfg.get("model_prefixes", []):
            if model_key.startswith(pfx):
                return node_name
    return None


def node_url(node_name, cfg=None):
    if cfg is None:
        cfg = load_cluster_config()
    n = cfg.get("nodes", {}).get(node_name)
    if not n:
        raise KeyError(f"Unknown cluster node {node_name!r}")
    url = (n.get("base_url") or "").rstrip("/")
    if not url or "<" in url:
        raise RuntimeError(
            f"Node {node_name!r} has unconfigured endpoint {url!r}. "
            f"Create cluster.local.json (from cluster.example.json) or set CLUSTER_{node_name.upper()}_URL."
        )
    return url


def api_request(base_url, method, path, payload=None, timeout=30):
    url = base_url.rstrip("/") + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} on {method} {url}: {body}") from e


def get_api_models(base_url, timeout=8):
    _, data = api_request(base_url, "GET", "/api/v1/models", timeout=timeout)
    return data.get("models", [])


def load_best_config(repo_root=None):
    root = find_repo_root(repo_root)
    with open(os.path.join(root, "profiles", "best-config.json"), encoding="utf-8") as f:
        return json.load(f)


def _nvidia_key_paths(home_override=None):
    paths = []
    if home_override:
        paths.append(os.path.join(home_override, ".config", "nvidia_api_key"))
        return paths
    if os.environ.get("CLUSTER_INSTALL_POSIX_HOME"):
        paths.append(os.path.join(os.environ["CLUSTER_INSTALL_POSIX_HOME"], ".config", "nvidia_api_key"))
    if os.environ.get("CLUSTER_INSTALL_WIN_HOME"):
        paths.append(os.path.join(os.environ["CLUSTER_INSTALL_WIN_HOME"], ".config", "nvidia_api_key"))
    if paths:
        return paths

    local_home = os.path.expanduser("~")
    paths.append(os.path.join(local_home, ".config", "nvidia_api_key"))
    if detect_platform() == "wsl":
        win_home = _win_userprofile_from_wsl()
        if win_home:
            w_p = os.path.join(win_home, ".config", "nvidia_api_key")
            if w_p not in paths:
                paths.append(w_p)
    return paths


def resolve_nvidia_api_key(cfg=None, home_override=None):
    """Resolve NVIDIA NIM API key from env, ~/.config/nvidia_api_key (POSIX/Windows), or gitignored cluster.local.json."""
    env_k = (os.environ.get("NVIDIA_API_KEY") or "").strip()
    if env_k and "<" not in env_k:
        return env_k
    for p in _nvidia_key_paths(home_override=home_override):
        if p and os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    val = f.read().strip()
                if val and "<" not in val:
                    return val
            except OSError:
                continue
    if cfg is not None:
        gw_k = str(((cfg.get("gateway") or {}).get("nvidia_api_key") or "")).strip()
        if gw_k and "<" not in gw_k:
            return gw_k
    return ""


_WIN_WSL_AGY_PROBE = None


def resolve_agy_cli_cmd(cfg=None):
    """Return argv prefix to invoke an authenticated Antigravity CLI (`agy`) across Linux/WSL/Windows.

    Honors `CLUSTER_AGY_BIN` first (used for overrides & mocked tests). On Windows, prefers
    bridging via `wsl.exe` to WSL `~/.gemini/bin/agy` where Gemini Pro OAuth + MCP are logged in.
    """
    global _WIN_WSL_AGY_PROBE
    env_bin = (os.environ.get("CLUSTER_AGY_BIN") or "").strip()
    if env_bin:
        if os.path.isfile(env_bin) or shutil.which(env_bin):
            return [env_bin]
        return None

    plat = detect_platform()
    if plat != "windows":
        cand = os.path.join(os.path.expanduser("~"), ".gemini", "bin", "agy")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return [cand]
        which_agy = shutil.which("agy")
        if which_agy:
            return [which_agy]
        return None

    wsl_bin = resolve_host_binary("wsl.exe")
    if wsl_bin and os.path.isfile(wsl_bin):
        if _WIN_WSL_AGY_PROBE is None:
            try:
                r = subprocess.run(
                    [wsl_bin, "-e", "/bin/sh", "-c", 'test -x "$HOME/.gemini/bin/agy"'],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                )
                _WIN_WSL_AGY_PROBE = (r.returncode == 0)
            except Exception:
                _WIN_WSL_AGY_PROBE = False
        if _WIN_WSL_AGY_PROBE:
            return [wsl_bin, "-e", "/bin/sh", "-c", 'cd "$HOME" && exec "$HOME/.gemini/bin/agy" "$@"', "--"]

    win_cand = os.path.join(os.path.expanduser("~"), ".gemini", "bin", "agy.exe")
    if os.path.isfile(win_cand):
        return [win_cand]
    which_win = shutil.which("agy.exe")
    if which_win:
        return [which_win]
    return None


def is_gemini_pro_configured(cfg=None):
    """Return True when an Antigravity CLI runtime is available for `gemini/*` cloud models."""
    return bool(resolve_agy_cli_cmd(cfg=cfg))


def write_nvidia_api_key(api_key, home_override=None):
    """Atomically store NVIDIA NIM API key in ~/.config/nvidia_api_key (0600) and mirror to Windows host on WSL."""
    key = str(api_key or "").strip()
    if not key:
        return []
    written = []
    for p in _nvidia_key_paths(home_override=home_override):
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = f"{p}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(key + "\n")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, p)
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
            written.append(p)
        except OSError:
            continue
    return written


def resolve_gateway_token(cfg=None, repo_root=None):
    """Resolve the Cluster Gateway (:1235) Bearer/X-Api-Key token from env or cluster.local.json."""
    env_tok = (os.environ.get("CLUSTER_GATEWAY_TOKEN") or "").strip()
    if env_tok and "<" not in env_tok:
        return env_tok
    if cfg is None:
        cfg = load_cluster_config(repo_root)
    tok = str(((cfg.get("gateway") or {}).get("token") or "")).strip()
    if tok and "<" not in tok:
        return tok
    return ""


def ensure_gateway_token(repo_root=None):
    """Return existing gateway token or generate + atomically persist a 256-bit token in cluster.local.json."""
    env_tok = (os.environ.get("CLUSTER_GATEWAY_TOKEN") or "").strip()
    if env_tok and "<" not in env_tok:
        return env_tok
    root = find_repo_root(repo_root)
    ex_path = os.path.join(root, "cluster.example.json")
    loc_path = os.path.join(root, "cluster.local.json")
    raw = {}
    if os.path.isfile(loc_path):
        try:
            with open(loc_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = {}
    elif os.path.isfile(ex_path):
        try:
            with open(ex_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = {}
    gw_sec = raw.setdefault("gateway", {})
    existing = str(gw_sec.get("token") or "").strip()
    if existing and "<" not in existing:
        return existing
    tok = secrets.token_hex(32)
    gw_sec["token"] = tok
    os.makedirs(os.path.dirname(loc_path), exist_ok=True)
    tmp = f"{loc_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, loc_path)
    try:
        os.chmod(loc_path, 0o600)
    except OSError:
        pass
    return tok


def gateway_auth_headers(cfg=None, repo_root=None):
    """Return HTTP auth header dict for calling the local Cluster Gateway (:1235)."""
    tok = resolve_gateway_token(cfg=cfg, repo_root=repo_root)
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def rotate_log_if_needed(path, max_bytes=5 * 1024 * 1024, keep=3):
    """Rotate a log file when it exceeds max_bytes, keeping up to `keep` archives."""
    try:
        if not path or not os.path.isfile(path):
            return False
        if os.path.getsize(path) < int(max_bytes):
            return False
        for i in range(int(keep), 0, -1):
            src = path if i == 1 else f"{path}.{i - 1}"
            dst = f"{path}.{i}"
            if os.path.isfile(src):
                try:
                    if os.path.isfile(dst) and i == int(keep):
                        os.remove(dst)
                    os.replace(src, dst)
                except OSError:
                    pass
        return True
    except OSError:
        return False


def prune_old_files(directory, pattern, max_age_days=14, max_count=200):
    """Remove old files matching glob `pattern` in `directory` exceeding age or count limits."""
    if not directory or not os.path.isdir(directory):
        return 0
    matches = glob.glob(os.path.join(directory, pattern))
    if not matches:
        return 0
    now = time.time()
    cutoff = now - float(max_age_days) * 86400.0 if max_age_days and max_age_days > 0 else None
    entries = []
    for p in matches:
        try:
            if os.path.isfile(p):
                entries.append((os.path.getmtime(p), p))
        except OSError:
            continue
    entries.sort(reverse=True)  # newest first
    removed = 0
    for idx, (mtime, p) in enumerate(entries):
        over_count = max_count is not None and idx >= int(max_count)
        over_age = cutoff is not None and mtime < cutoff
        if over_count or over_age:
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
    return removed

