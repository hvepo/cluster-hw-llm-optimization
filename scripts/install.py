#!/usr/bin/env python3
"""Universal cross-OS & multi-client installer for cluster-hw-llm-optimization.

Supports any combination of:
- OS environments (--os): auto, windows, wsl, linux, all (or comma-separated list)
- Agent clients (--targets): agy, vscode, opencode, all (or comma-separated list)
- Scopes (--scope): all, user, workspace
"""
import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))

import cluster_lib  # noqa: E402

ALL_KNOWN_SKILLS = (
    "hw-node-profiler",
    "llm-node-finetune",
    "cluster-install-migrate",
    "cluster-ops-bridge",
    "cluster-router",
    "hw-tuning-stability",
    "llm-inference-hillclimb",
    "cluster-migrate-install",
)

TARGET_ALIASES = {
    "agy": "agy",
    "antigravity": "agy",
    "vscode": "vscode",
    "code": "vscode",
    "vs-code": "vscode",
    "opencode": "opencode",
    "oc": "opencode",
}


def parse_targets(raw):
    items = {t.strip().lower() for t in (raw or "").split(",") if t.strip()}
    if not items or "all" in items:
        return {"agy", "vscode", "opencode"}
    out = set()
    for it in items:
        if it not in TARGET_ALIASES:
            raise ValueError(f"Unknown target {it!r}. Valid targets: agy, vscode, opencode, all")
        out.add(TARGET_ALIASES[it])
    return out


def parse_os_list(raw, current_plat, win_ctx_available, wsl_bridge_available):
    items = {o.strip().lower() for o in (raw or "auto").split(",") if o.strip()}
    if not items or "auto" in items:
        if current_plat == "wsl":
            res = ["wsl"]
            if win_ctx_available:
                res.append("windows")
            return res
        if current_plat == "windows":
            res = ["windows"]
            if wsl_bridge_available:
                res.append("wsl")
            return res
        return ["linux"]
    if "all" in items:
        res = []
        if current_plat == "windows":
            res.append("windows")
            res.append("wsl")
        elif current_plat == "wsl":
            res.append("wsl")
            res.append("windows")
        else:
            res.append("linux")
            if win_ctx_available:
                res.append("windows")
        return res
    out = []
    for it in items:
        if it in ("wsl", "linux", "posix"):
            norm = "wsl" if current_plat in ("wsl", "windows") and it != "linux" else ("wsl" if it == "wsl" else "linux")
            if norm not in out:
                out.append(norm)
        elif it in ("win", "windows"):
            if "windows" not in out:
                out.append("windows")
        else:
            raise ValueError(f"Unknown --os value {it!r}. Valid values: auto, windows, wsl, linux, all")
    return out


def load_json_safe(path, default=None):
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {} if default is None else default


def write_json_atomic(path, data, dry_run=False, mode=None):
    if dry_run:
        return
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)
    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def sync_skills_dir(src_skills, dest_skills, dry_run=False):
    if dry_run:
        return
    os.makedirs(dest_skills, exist_ok=True)
    for old_s in ALL_KNOWN_SKILLS:
        p_old = os.path.join(dest_skills, old_s)
        if os.path.exists(p_old):
            shutil.rmtree(p_old)
    for sname in sorted(os.listdir(src_skills)):
        sdir = os.path.join(src_skills, sname)
        if os.path.isdir(sdir):
            shutil.copytree(sdir, os.path.join(dest_skills, sname))


def remove_skills_dir(dest_skills, dry_run=False):
    if not os.path.isdir(dest_skills):
        return
    for sname in ALL_KNOWN_SKILLS:
        sp = os.path.join(dest_skills, sname)
        if os.path.exists(sp):
            print(f"[uninstall] remove skill {sp}")
            if not dry_run:
                shutil.rmtree(sp)


def detect_windows_context(current_plat, force_wsl_python=False):
    """Return Windows host paths & execution command specification (works from native Windows, WSL, or test sandbox)."""
    sandbox_win_home = os.environ.get("CLUSTER_INSTALL_WIN_HOME")
    sandbox_win_appdata = os.environ.get("CLUSTER_INSTALL_WIN_APPDATA")

    win_userprofile_local = None
    win_appdata_local = None
    win_userprofile_winstr = None

    if sandbox_win_home:
        win_userprofile_local = sandbox_win_home
        win_appdata_local = sandbox_win_appdata or os.path.join(sandbox_win_home, "AppData", "Roaming")
        win_userprofile_winstr = r"C:\Users\<USER>"
    elif current_plat == "windows":
        win_userprofile_local = os.path.expanduser("~")
        win_appdata_local = os.environ.get("APPDATA") or os.path.join(win_userprofile_local, "AppData", "Roaming")
        win_userprofile_winstr = win_userprofile_local
    elif current_plat == "wsl":
        try:
            cmd_bin = cluster_lib.resolve_host_binary("cmd.exe")
            raw_up = subprocess.check_output(
                [cmd_bin, "/c", "echo", "%USERPROFILE%"],
                stdin=subprocess.DEVNULL,
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).strip()
            if raw_up and "%" not in raw_up:
                win_userprofile_winstr = raw_up
                win_userprofile_local = cluster_lib.normalize_local_path(raw_up, "wsl")
            raw_app = subprocess.check_output(
                [cmd_bin, "/c", "echo", "%APPDATA%"],
                stdin=subprocess.DEVNULL,
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).strip()
            if raw_app and "%" not in raw_app:
                win_appdata_local = cluster_lib.normalize_local_path(raw_app, "wsl")
            elif win_userprofile_local:
                win_appdata_local = os.path.join(win_userprofile_local, "AppData", "Roaming")
        except Exception:
            pass

    if not win_userprofile_local or not os.path.isdir(win_userprofile_local):
        return None

    # Resolve Windows repo path and Python command (or wsl.exe -e python3 fallback)
    posix_repo = cluster_lib.normalize_local_path(REPO_ROOT, "wsl")
    win_repo_str = cluster_lib.normalize_local_path(REPO_ROOT, "windows")
    if current_plat == "wsl" and not sandbox_win_home:
        try:
            wslpath_bin = cluster_lib.resolve_host_binary("wslpath")
            w = subprocess.check_output([wslpath_bin, "-w", REPO_ROOT], text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
            if w:
                win_repo_str = w
        except Exception:
            pass

    win_py_winstr = None
    if not force_wsl_python:
        if sandbox_win_home:
            win_py_winstr = os.environ.get("CLUSTER_INSTALL_WIN_PYTHON") or (win_userprofile_winstr + r"\AppData\Local\Python\bin\python.exe")
        elif current_plat == "windows":
            exe = sys.executable
            if exe and "WindowsApps" not in exe and os.path.isfile(exe):
                win_py_winstr = exe
        elif current_plat == "wsl" and win_userprofile_local and win_userprofile_winstr:
            candidates = []
            for rel_posix, rel_win in (
                ("AppData/Local/Python/bin/python.exe", r"AppData\Local\Python\bin\python.exe"),
                ("AppData/Local/Programs/Python/Python315/python.exe", r"AppData\Local\Programs\Python\Python315\python.exe"),
                ("AppData/Local/Programs/Python/Python314/python.exe", r"AppData\Local\Programs\Python\Python314\python.exe"),
                ("AppData/Local/Programs/Python/Python313/python.exe", r"AppData\Local\Programs\Python\Python313\python.exe"),
                ("AppData/Local/Programs/Python/Python312/python.exe", r"AppData\Local\Programs\Python\Python312\python.exe"),
                ("AppData/Local/Programs/Python/Python311/python.exe", r"AppData\Local\Programs\Python\Python311\python.exe"),
            ):
                candidates.append((os.path.join(win_userprofile_local, rel_posix), win_userprofile_winstr.rstrip("\\") + "\\" + rel_win))
            candidates.extend([
                ("/mnt/c/Python315/python.exe", r"C:\Python315\python.exe"),
                ("/mnt/c/Python314/python.exe", r"C:\Python314\python.exe"),
                ("/mnt/c/Python313/python.exe", r"C:\Python313\python.exe"),
                ("/mnt/c/Python312/python.exe", r"C:\Python312\python.exe"),
            ])
            for posix_cand, win_cand in candidates:
                if os.path.isfile(posix_cand):
                    win_py_winstr = win_cand
                    break

    if win_py_winstr:
        win_mcp_script = win_repo_str.rstrip("\\") + r"\mcp\cluster_mcp_server.py"
        return {
            "mode": "native_win_python",
            "home_local": win_userprofile_local,
            "appdata_local": win_appdata_local,
            "repo_str": win_repo_str,
            "mcp_command": win_py_winstr,
            "mcp_args": [win_mcp_script],
            "opencode_command": [win_py_winstr, win_mcp_script],
            "hook_session_cmd": f'"{win_py_winstr}" ./hooks/session_start.py',
            "hook_pre_tool_cmd": f'"{win_py_winstr}" ./hooks/pre_tool_guard.py',
        }

    # Fallback: Windows host runs MCP and hooks through wsl.exe -e python3
    posix_mcp_script = f"{posix_repo}/mcp/cluster_mcp_server.py"
    return {
        "mode": "wsl_python_bridge",
        "home_local": win_userprofile_local,
        "appdata_local": win_appdata_local,
        "repo_str": posix_repo,
        "mcp_command": "wsl.exe",
        "mcp_args": ["-e", "python3", posix_mcp_script],
        "opencode_command": ["wsl.exe", "-e", "python3", posix_mcp_script],
        "hook_session_cmd": "wsl.exe -e python3 ./hooks/session_start.py",
        "hook_pre_tool_cmd": "wsl.exe -e python3 ./hooks/pre_tool_guard.py",
    }


def detect_posix_context(current_plat):
    sandbox_posix_home = os.environ.get("CLUSTER_INSTALL_POSIX_HOME")
    if sandbox_posix_home:
        posix_home = sandbox_posix_home
    elif current_plat in ("wsl", "linux", "macos"):
        posix_home = os.path.expanduser("~")
    else:
        return None

    posix_py = os.environ.get("CLUSTER_INSTALL_POSIX_PYTHON") or (sys.executable if current_plat != "windows" else "/usr/bin/python3")
    posix_repo = cluster_lib.normalize_local_path(REPO_ROOT, "wsl")
    posix_mcp_script = f"{posix_repo}/mcp/cluster_mcp_server.py"
    return {
        "mode": "posix_python",
        "home_local": posix_home,
        "repo_str": posix_repo,
        "mcp_command": posix_py,
        "mcp_args": [posix_mcp_script],
        "opencode_command": [posix_py, posix_mcp_script],
        "hook_session_cmd": f'"{posix_py}" ./hooks/session_start.py',
        "hook_pre_tool_cmd": f'"{posix_py}" ./hooks/pre_tool_guard.py',
    }


def wsl_available_from_windows():
    if cluster_lib.detect_platform() != "windows":
        return False
    try:
        wsl_bin = cluster_lib.resolve_host_binary("wsl.exe")
        r = subprocess.run(
            [wsl_bin, "-e", "python3", "-c", "print('ok')"],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=5,
        )
        return r.returncode == 0 and "ok" in (r.stdout or "")
    except Exception:
        return False


def configure_cluster_local_json(node, node_explicit, torre_url, portatil_url, os_label, dry_run=False):
    if os.environ.get("CLUSTER_INSTALL_SKIP_CONFIG") == "1":
        return
    local_cfg_path = os.path.join(REPO_ROOT, "cluster.local.json")
    ex_cfg = load_json_safe(os.path.join(REPO_ROOT, "cluster.example.json"), {})
    existed = os.path.isfile(local_cfg_path)
    cfg = load_json_safe(local_cfg_path, ex_cfg) if existed else ex_cfg
    cfg.pop("routing_presets", None)
    if node_explicit or not existed or not cfg.get("local_node"):
        cfg["local_node"] = node
    active_node = cfg["local_node"]
    if active_node not in cfg.setdefault("nodes", {}):
        cfg["nodes"][active_node] = {
            "label": active_node,
            "role": "custom-cluster-node",
            "os": os_label,
            "base_url": "http://127.0.0.1:1234",
            "model_prefixes": [],
            "hardware": {},
            "paths": {},
        }
    if torre_url:
        cfg["nodes"].setdefault("torre", {})["base_url"] = torre_url
    if portatil_url:
        cfg["nodes"].setdefault("portatil", {})["base_url"] = portatil_url
    gw_sec = cfg.setdefault("gateway", {})
    gw_tok = str(gw_sec.get("token") or "").strip()
    if not gw_tok or "<" in gw_tok:
        gw_sec["token"] = secrets.token_hex(32)
    print(f"[config] {local_cfg_path} (local_node={active_node})")
    write_json_atomic(local_cfg_path, cfg, dry_run=dry_run, mode=0o600)


def sync_workspace_mirrors(dry_run=False):
    src_skills = os.path.join(REPO_ROOT, "skills")
    for mirror in (
        os.path.join(REPO_ROOT, ".github", "skills"),
        os.path.join(REPO_ROOT, "plugins", "cluster-hw-llm-optimization", "skills"),
    ):
        print(f"[workspace] sync skills -> {mirror}")
        if not dry_run:
            if os.path.exists(mirror):
                shutil.rmtree(mirror)
            shutil.copytree(src_skills, mirror)
    agents_skills_json = os.path.join(REPO_ROOT, ".agents", "skills.json")
    write_json_atomic(agents_skills_json, {"entries": [{"path": "skills"}]}, dry_run=dry_run)


CBM_INSTALL_URL = "https://raw.githubusercontent.com/DeusData/codebase-memory-mcp/main/install.sh"


def get_cbm_bin_path(ctx, os_tag):
    """Return resolved codebase-memory-mcp binary path for WSL/Linux, else None."""
    if os_tag not in ("wsl", "linux"):
        return None
    return os.path.join(ctx["home_local"], ".local", "bin", "codebase-memory-mcp")


def ensure_cbm_binary(ctx, os_tag, dry_run=False):
    """Ensure the pure-C codebase-memory-mcp binary is installed without touching agent configs."""
    cbm_bin = get_cbm_bin_path(ctx, os_tag)
    if not cbm_bin:
        return None
    if os.environ.get("CLUSTER_INSTALL_POSIX_HOME"):
        return cbm_bin
    if os.path.isfile(cbm_bin) and os.access(cbm_bin, os.X_OK):
        print(f"[{os_tag}:cbm] already installed -> {cbm_bin}")
        return cbm_bin
    bin_dir = os.path.dirname(cbm_bin)
    if dry_run:
        print(f"[{os_tag}:cbm] dry-run: would run {CBM_INSTALL_URL} --skip-config --dir {bin_dir}")
        return cbm_bin
    os.makedirs(bin_dir, exist_ok=True)
    # CBM's activation barrier rejects group/world-writable target dirs (WSL default umask 0002 -> 0775).
    cur_mode = os.stat(bin_dir).st_mode & 0o777
    if cur_mode & 0o022:
        os.chmod(bin_dir, cur_mode & ~0o022)
    print(f"[{os_tag}:cbm] installing binary (--skip-config) -> {cbm_bin}")
    cmd = (
        f'curl -fsSL "{CBM_INSTALL_URL}" | bash -s -- --skip-config --dir "{bin_dir}"'
    )
    r = subprocess.run(["bash", "-lc", cmd], stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"Failed to install codebase-memory-mcp (exit {r.returncode})")
    return cbm_bin


def install_agy(ctx, os_tag, dry_run=False, uninstall=False, enable_cbm=True):
    agy_dest = os.path.join(ctx["home_local"], ".gemini", "config", "plugins", "cluster-hw-llm-optimization")
    cbm_dest = os.path.join(ctx["home_local"], ".gemini", "config", "plugins", "codebase-memory")
    cbm_bin = get_cbm_bin_path(ctx, os_tag) if enable_cbm else None
    if uninstall:
        for dest in (agy_dest, cbm_dest):
            if os.path.exists(dest):
                print(f"[{os_tag}:agy] uninstall {dest}")
                if not dry_run:
                    shutil.rmtree(dest)
        return

    src_plugin = os.path.join(REPO_ROOT, "plugins", "cluster-hw-llm-optimization")
    print(f"[{os_tag}:agy] install plugin -> {agy_dest} ({ctx['mode']})")
    if not dry_run:
        os.makedirs(os.path.dirname(agy_dest), exist_ok=True)
        if os.path.exists(agy_dest):
            shutil.rmtree(agy_dest)
        shutil.copytree(src_plugin, agy_dest)
        with open(os.path.join(agy_dest, "repo_root.txt"), "w", encoding="utf-8") as f:
            f.write(ctx["repo_str"] + "\n")

        mcp_json = {
            "mcpServers": {
                "cluster-hw-llm": {
                    "command": ctx["mcp_command"],
                    "args": ctx["mcp_args"],
                    "env": {"CLUSTER_REPO_ROOT": ctx["repo_str"]},
                }
            }
        }
        write_json_atomic(os.path.join(agy_dest, "mcp_config.json"), mcp_json, dry_run=False)

        hooks_json = {
            "cluster-safety-guard": {
                "SessionStart": [
                    {"type": "command", "command": ctx["hook_session_cmd"], "timeout": 10}
                ],
                "PreToolUse": [
                    {
                        "matcher": "run_command",
                        "hooks": [
                            {"type": "command", "command": ctx["hook_pre_tool_cmd"], "timeout": 10}
                        ],
                    }
                ],
            }
        }
        write_json_atomic(os.path.join(agy_dest, "hooks.json"), hooks_json, dry_run=False)

    if cbm_bin:
        src_cbm = os.path.join(REPO_ROOT, "plugins", "codebase-memory")
        print(f"[{os_tag}:agy] install plugin -> {cbm_dest}")
        if not dry_run:
            if os.path.exists(cbm_dest):
                shutil.rmtree(cbm_dest)
            shutil.copytree(src_cbm, cbm_dest)
            cbm_mcp_json = {
                "mcpServers": {
                    "codebase-memory": {
                        "command": cbm_bin,
                        "args": [],
                    }
                }
            }
            write_json_atomic(os.path.join(cbm_dest, "mcp_config.json"), cbm_mcp_json, dry_run=False)


def _merge_or_remove_vscode_mcp(mcp_path, ctx, os_tag, dry_run=False, uninstall=False, enable_cbm=True):
    cbm_bin = get_cbm_bin_path(ctx, os_tag) if enable_cbm else None
    if uninstall:
        if not os.path.isfile(mcp_path):
            return
        data = load_json_safe(mcp_path, {})
        srvs = data.get("servers")
        changed = False
        if isinstance(srvs, dict):
            for key in ("cluster-hw-llm", "codebase-memory"):
                if key in srvs:
                    print(f"[{os_tag}:vscode] uninstall servers.{key} from {mcp_path}")
                    del srvs[key]
                    changed = True
            if changed:
                write_json_atomic(mcp_path, data, dry_run=dry_run)
        return

    print(f"[{os_tag}:vscode] merge servers.cluster-hw-llm -> {mcp_path}")
    data = load_json_safe(mcp_path, {})
    if not isinstance(data.get("servers"), dict):
        data["servers"] = {}
    data["servers"]["cluster-hw-llm"] = {
        "type": "stdio",
        "command": ctx["mcp_command"],
        "args": ctx["mcp_args"],
        "env": {"CLUSTER_REPO_ROOT": ctx["repo_str"]},
    }
    if cbm_bin:
        data["servers"]["codebase-memory"] = {
            "type": "stdio",
            "command": cbm_bin,
            "args": [],
        }
    write_json_atomic(mcp_path, data, dry_run=dry_run)


def _merge_or_remove_vscode_settings_mcp(settings_path, ctx, os_tag, dry_run=False, uninstall=False):
    if uninstall:
        if not os.path.isfile(settings_path):
            return
        data = load_json_safe(settings_path, {})
        twinny = data.get("twinny.chatToolsMcpServers")
        if isinstance(twinny, dict) and "cluster-hw-llm" in twinny:
            print(f"[{os_tag}:vscode] uninstall twinny.chatToolsMcpServers.cluster-hw-llm from {settings_path}")
            del twinny["cluster-hw-llm"]
            write_json_atomic(settings_path, data, dry_run=dry_run)
        return

    data = load_json_safe(settings_path, {})
    if data.get("chat.disableAIFeatures") is True:
        print(f"[{os_tag}:vscode] re-enabled chat.disableAIFeatures=false in {settings_path}")
        data["chat.disableAIFeatures"] = False
    if not isinstance(data.get("twinny.chatToolsMcpServers"), dict):
        data["twinny.chatToolsMcpServers"] = {}
    data["twinny.chatToolsMcpServers"]["cluster-hw-llm"] = {
        "command": ctx["mcp_command"],
        "args": ctx["mcp_args"],
        "env": {"CLUSTER_REPO_ROOT": ctx["repo_str"]},
    }
    print(f"[{os_tag}:vscode] merge twinny.chatToolsMcpServers.cluster-hw-llm -> {settings_path}")
    write_json_atomic(settings_path, data, dry_run=dry_run)


def _merge_or_remove_ext_mcp(global_storage_root, ext_roots, ctx, os_tag, dry_run=False, uninstall=False):
    ext_specs = (
        ("saoudrizwan.claude-dev", "cline_mcp_settings.json"),
        ("rooveterinaryinc.roo-cline", "mcp_settings.json"),
        ("kilocode.kilo-code", "mcp_settings.json"),
    )
    for ext_id, fname in ext_specs:
        cfg_path = os.path.join(global_storage_root, ext_id, "settings", fname)
        if uninstall:
            if not os.path.isfile(cfg_path):
                continue
            data = load_json_safe(cfg_path, {})
            srvs = data.get("mcpServers")
            if isinstance(srvs, dict) and "cluster-hw-llm" in srvs:
                print(f"[{os_tag}:vscode-ext] uninstall mcpServers.cluster-hw-llm from {cfg_path}")
                del srvs["cluster-hw-llm"]
                write_json_atomic(cfg_path, data, dry_run=dry_run)
            continue

        installed = os.path.isdir(os.path.join(global_storage_root, ext_id)) or os.path.isfile(cfg_path)
        if not installed:
            for er in ext_roots:
                if os.path.isdir(er) and any(d.startswith(ext_id) for d in os.listdir(er)):
                    installed = True
                    break
        if not installed:
            continue

        data = load_json_safe(cfg_path, {})
        if not isinstance(data.get("mcpServers"), dict):
            data["mcpServers"] = {}
        data["mcpServers"]["cluster-hw-llm"] = {
            "command": ctx["mcp_command"],
            "args": ctx["mcp_args"],
            "env": {"CLUSTER_REPO_ROOT": ctx["repo_str"]},
            "disabled": False,
        }
        print(f"[{os_tag}:vscode-ext] merge mcpServers.cluster-hw-llm -> {cfg_path}")
        write_json_atomic(cfg_path, data, dry_run=dry_run)


def install_vscode(ctx, os_tag, dry_run=False, uninstall=False, enable_cbm=True):
    src_skills = os.path.join(REPO_ROOT, "skills")
    home = ctx["home_local"]
    mcp_targets = []
    settings_targets = []
    ext_storage_targets = []

    if os_tag == "windows":
        appdata = ctx["appdata_local"]
        mcp_targets.append(os.path.join(appdata, "Code", "User", "mcp.json"))
        settings_targets.append(os.path.join(appdata, "Code", "User", "settings.json"))
        ext_storage_targets.append((
            os.path.join(appdata, "Code", "User", "globalStorage"),
            [os.path.join(home, ".vscode", "extensions")],
        ))
        insiders_dir = os.path.join(appdata, "Code - Insiders")
        if os.path.isdir(insiders_dir):
            mcp_targets.append(os.path.join(insiders_dir, "User", "mcp.json"))
            settings_targets.append(os.path.join(insiders_dir, "User", "settings.json"))
            ext_storage_targets.append((
                os.path.join(insiders_dir, "User", "globalStorage"),
                [os.path.join(home, ".vscode-insiders", "extensions")],
            ))
    else:
        mcp_targets.append(os.path.join(home, ".config", "Code", "User", "mcp.json"))
        if os.path.isdir(os.path.join(home, ".config", "Code")) or os.environ.get("CLUSTER_INSTALL_POSIX_HOME"):
            settings_targets.append(os.path.join(home, ".config", "Code", "User", "settings.json"))
            ext_storage_targets.append((
                os.path.join(home, ".config", "Code", "User", "globalStorage"),
                [os.path.join(home, ".vscode", "extensions")],
            ))
        insiders_cfg = os.path.join(home, ".config", "Code - Insiders")
        if os.path.isdir(insiders_cfg):
            mcp_targets.append(os.path.join(insiders_cfg, "User", "mcp.json"))
            settings_targets.append(os.path.join(insiders_cfg, "User", "settings.json"))
        if os_tag == "wsl" or os.path.isdir(os.path.join(home, ".vscode-server")):
            mcp_targets.append(os.path.join(home, ".vscode-server", "data", "User", "mcp.json"))
            settings_targets.append(os.path.join(home, ".vscode-server", "data", "Machine", "settings.json"))
            ext_storage_targets.append((
                os.path.join(home, ".vscode-server", "data", "User", "globalStorage"),
                [os.path.join(home, ".vscode-server", "extensions"), os.path.join(home, ".vscode", "extensions")],
            ))
        if os.path.isdir(os.path.join(home, ".vscode-server-insiders")):
            mcp_targets.append(os.path.join(home, ".vscode-server-insiders", "data", "User", "mcp.json"))
            settings_targets.append(os.path.join(home, ".vscode-server-insiders", "data", "Machine", "settings.json"))

    for mcp_path in mcp_targets:
        _merge_or_remove_vscode_mcp(mcp_path, ctx, os_tag, dry_run=dry_run, uninstall=uninstall, enable_cbm=enable_cbm)

    for spath in settings_targets:
        _merge_or_remove_vscode_settings_mcp(spath, ctx, os_tag, dry_run=dry_run, uninstall=uninstall)

    for gs_root, ext_roots in ext_storage_targets:
        _merge_or_remove_ext_mcp(gs_root, ext_roots, ctx, os_tag, dry_run=dry_run, uninstall=uninstall)

    copilot_skills = os.path.join(home, ".copilot", "skills")
    if uninstall:
        remove_skills_dir(copilot_skills, dry_run=dry_run)
    else:
        print(f"[{os_tag}:vscode] sync user skills -> {copilot_skills}")
        sync_skills_dir(src_skills, copilot_skills, dry_run=dry_run)


def _merge_or_remove_opencode_dir(oc_dir, ctx, os_tag, dry_run=False, uninstall=False, enable_cbm=True):
    oc_cfg = os.path.join(oc_dir, "opencode.json")
    oc_skills = os.path.join(oc_dir, "skills")
    src_skills = os.path.join(REPO_ROOT, "skills")
    cbm_bin = get_cbm_bin_path(ctx, os_tag) if enable_cbm else None

    if uninstall:
        if os.path.isfile(oc_cfg):
            data = load_json_safe(oc_cfg, {})
            srvs = (data.get("mcp") or {}).get("servers")
            changed = False
            if isinstance(srvs, dict):
                for key in ("cluster-hw-llm", "codebase-memory"):
                    if key in srvs:
                        print(f"[{os_tag}:opencode] uninstall mcp.servers.{key} from {oc_cfg}")
                        del srvs[key]
                        changed = True
                if changed:
                    write_json_atomic(oc_cfg, data, dry_run=dry_run)
        remove_skills_dir(oc_skills, dry_run=dry_run)
        return

    print(f"[{os_tag}:opencode] merge mcp.servers.cluster-hw-llm -> {oc_cfg} and sync skills -> {oc_skills}")
    data = load_json_safe(oc_cfg, {})
    if not isinstance(data.get("mcp"), dict):
        data["mcp"] = {}
    if not isinstance(data["mcp"].get("servers"), dict):
        data["mcp"]["servers"] = {}
    data["mcp"]["servers"]["cluster-hw-llm"] = {
        "type": "local",
        "command": ctx["opencode_command"],
        "environment": {"CLUSTER_REPO_ROOT": ctx["repo_str"]},
    }
    if cbm_bin:
        data["mcp"]["servers"]["codebase-memory"] = {
            "type": "local",
            "command": [cbm_bin],
        }
    write_json_atomic(oc_cfg, data, dry_run=dry_run)
    sync_skills_dir(src_skills, oc_skills, dry_run=dry_run)


def install_opencode(ctx, os_tag, dry_run=False, uninstall=False, enable_cbm=True):
    home = ctx["home_local"]
    oc_dirs = []
    if os_tag == "windows":
        oc_dirs.append(os.path.join(home, ".config", "opencode"))
        appdata_oc = os.path.join(ctx["appdata_local"], "opencode")
        if os.path.isdir(appdata_oc):
            oc_dirs.append(appdata_oc)
    else:
        if os.environ.get("CLUSTER_INSTALL_POSIX_HOME"):
            base_cfg = os.path.join(home, ".config")
        else:
            base_cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
        oc_dirs.append(os.path.join(base_cfg, "opencode"))

    for oc_dir in oc_dirs:
        _merge_or_remove_opencode_dir(oc_dir, ctx, os_tag, dry_run=dry_run, uninstall=uninstall, enable_cbm=enable_cbm)


def apply_for_os(os_tag, ctx, targets, dry_run=False, uninstall=False, enable_cbm=True):
    if enable_cbm and not uninstall:
        ensure_cbm_binary(ctx, os_tag, dry_run=dry_run)
    if "agy" in targets:
        install_agy(ctx, os_tag, dry_run=dry_run, uninstall=uninstall, enable_cbm=enable_cbm)
    if "vscode" in targets:
        install_vscode(ctx, os_tag, dry_run=dry_run, uninstall=uninstall, enable_cbm=enable_cbm)
    if "opencode" in targets:
        install_opencode(ctx, os_tag, dry_run=dry_run, uninstall=uninstall, enable_cbm=enable_cbm)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Universal installer for cluster-hw-llm-optimization")
    ap.add_argument("--node", default=None, help="Cluster node name in cluster.local.json (default: torre)")
    ap.add_argument("--targets", default="agy,opencode,vscode", help="Comma-separated client targets: agy,vscode,opencode,all")
    ap.add_argument("--os", dest="os_targets", default="auto", help="Comma-separated OS targets: auto,windows,wsl,linux,all")
    ap.add_argument("--scope", choices=("all", "user", "workspace"), default="all", help="Install scope (default: all)")
    ap.add_argument("--torre-url", default="", help="Override nodes.torre.base_url in cluster.local.json")
    ap.add_argument("--portatil-url", default="", help="Override nodes.portatil.base_url in cluster.local.json")
    ap.add_argument("--win-use-wsl-python", action="store_true", help="Configure Windows targets to bridge via wsl.exe -e python3")
    ap.add_argument("--serving", "--with-gateway", dest="serving", action="store_true", help="Configure Cluster Router Gateway (:1235), autostart, and IDE/CLI clients")
    ap.add_argument("--clients", default="all", help="Clients for --serving (default: all -> opencode,vscode,continue,lmstudio,env)")
    ap.add_argument("--peer", action="store_true", help="Configure Bidirectional Peer Order Daemon (:1236) + autostart")
    ap.add_argument("--openclaw", action="store_true", help="Install/configure WSL OpenClaw + Active-Standby HA sentinel")
    ap.add_argument("--no-cbm", action="store_true", help="Skip codebase-memory-mcp binary install and client MCP registration")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without modifying files")
    ap.add_argument("--uninstall", action="store_true", help="Remove installed global plugin/MCP/skills entries")
    ap.add_argument("--doctor", action="store_true", help="Run scripts/doctor.py after installation")
    args = ap.parse_args(argv)

    current_plat = cluster_lib.detect_platform()
    targets = parse_targets(args.targets)
    win_ctx = detect_windows_context(current_plat, force_wsl_python=args.win_use_wsl_python)
    posix_ctx = detect_posix_context(current_plat)
    wsl_from_win = wsl_available_from_windows()

    os_list = parse_os_list(
        args.os_targets,
        current_plat=current_plat,
        win_ctx_available=(win_ctx is not None),
        wsl_bridge_available=(posix_ctx is not None or wsl_from_win),
    )

    node_explicit = args.node is not None
    node_name = args.node or "torre"

    if not args.uninstall:
        if args.scope in ("all", "workspace"):
            configure_cluster_local_json(
                node=node_name,
                node_explicit=node_explicit,
                torre_url=args.torre_url,
                portatil_url=args.portatil_url,
                os_label="+".join(os_list),
                dry_run=args.dry_run,
            )
            sync_workspace_mirrors(dry_run=args.dry_run)

    enable_cbm = not args.no_cbm
    if args.scope in ("all", "user"):
        for os_tag in os_list:
            if os_tag == "windows":
                if win_ctx is None:
                    print("[warn] Windows host environment not reachable from this machine; skipping --os windows", file=sys.stderr)
                    continue
                apply_for_os("windows", win_ctx, targets, dry_run=args.dry_run, uninstall=args.uninstall, enable_cbm=enable_cbm)
            elif os_tag in ("wsl", "linux"):
                if posix_ctx is not None:
                    apply_for_os(os_tag, posix_ctx, targets, dry_run=args.dry_run, uninstall=args.uninstall, enable_cbm=enable_cbm)
                elif current_plat == "windows" and wsl_from_win:
                    wsl_bin = cluster_lib.resolve_host_binary("wsl.exe")
                    posix_repo = cluster_lib.normalize_local_path(REPO_ROOT, "wsl")
                    cmd = [
                        wsl_bin,
                        "-e",
                        "python3",
                        f"{posix_repo}/scripts/install.py",
                        "--os",
                        "wsl",
                        "--targets",
                        ",".join(sorted(targets)),
                        "--scope",
                        "user",
                    ]
                    if args.dry_run:
                        cmd.append("--dry-run")
                    if args.uninstall:
                        cmd.append("--uninstall")
                    print(f"[bridge:windows->wsl] {' '.join(cmd)}")
                    r = subprocess.run(cmd, stdin=subprocess.DEVNULL)
                    if r.returncode != 0:
                        return r.returncode
                else:
                    print(f"[warn] POSIX/WSL environment not reachable for --os {os_tag}; skipping", file=sys.stderr)

    if args.serving:
        setup_script = os.path.join(REPO_ROOT, "scripts", "setup_clients.py")
        gw_ctl = os.path.join(REPO_ROOT, "tools", "gateway", "gateway_ctl.py")
        sc_args = [sys.executable, setup_script, "--os", args.os_targets, "--clients", args.clients]
        if args.win_use_wsl_python:
            sc_args.append("--win-use-wsl-python")
        if args.dry_run:
            sc_args.append("--dry-run")
        if args.uninstall:
            sc_args.append("--uninstall")
        r = subprocess.run(sc_args, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return r.returncode

        if args.uninstall:
            if not args.dry_run:
                subprocess.run([sys.executable, gw_ctl, "stop"], stdin=subprocess.DEVNULL)
                subprocess.run([sys.executable, gw_ctl, "uninstall-autostart"], stdin=subprocess.DEVNULL)
        else:
            if args.dry_run:
                subprocess.run([sys.executable, gw_ctl, "install-autostart", "--dry-run"], stdin=subprocess.DEVNULL)
            else:
                subprocess.run([sys.executable, gw_ctl, "install-autostart"], stdin=subprocess.DEVNULL, check=True)
                subprocess.run([sys.executable, gw_ctl, "restart"], stdin=subprocess.DEVNULL, check=True)
                subprocess.run([sys.executable, gw_ctl, "check-lmlink"], stdin=subprocess.DEVNULL)

    if args.peer or args.openclaw:
        posix_repo = cluster_lib.normalize_local_path(REPO_ROOT, "wsl")
        if current_plat == "windows" and wsl_from_win:
            wsl_bin = cluster_lib.resolve_host_binary("wsl.exe")
            def _run_wsl_py(rel_script, *sargs):
                return subprocess.run(
                    [wsl_bin, "-e", "python3", f"{posix_repo}/{rel_script}", *sargs],
                    stdin=subprocess.DEVNULL,
                    check=True,
                )
        else:
            def _run_wsl_py(rel_script, *sargs):
                return subprocess.run(
                    [sys.executable, os.path.join(REPO_ROOT, rel_script), *sargs],
                    stdin=subprocess.DEVNULL,
                    check=True,
                )

        if args.peer:
            if args.uninstall:
                if not args.dry_run:
                    _run_wsl_py("tools/peer/peer_ctl.py", "stop")
                    _run_wsl_py("tools/peer/peer_ctl.py", "uninstall-autostart")
            elif not args.dry_run:
                _run_wsl_py("tools/peer/peer_ctl.py", "init-token")
                _run_wsl_py("tools/peer/peer_ctl.py", "install-autostart")
                _run_wsl_py("tools/peer/peer_ctl.py", "restart")
            else:
                _run_wsl_py("tools/peer/peer_ctl.py", "install-autostart", "--dry-run")

        if args.openclaw:
            if args.uninstall:
                if not args.dry_run:
                    _run_wsl_py("tools/peer/openclaw_ctl.py", "sentinel-stop")
                    _run_wsl_py("tools/peer/openclaw_ctl.py", "stop")
            elif not args.dry_run:
                _run_wsl_py("tools/peer/openclaw_ctl.py", "install-runtime")
                _run_wsl_py("tools/peer/openclaw_ctl.py", "configure")
                _run_wsl_py("tools/peer/openclaw_ctl.py", "sentinel", "--daemon")

    if args.doctor and not args.dry_run and not args.uninstall:
        doctor_script = os.path.join(REPO_ROOT, "scripts", "doctor.py")
        r = subprocess.run([sys.executable, doctor_script, "--all", "--check-privacy"], stdin=subprocess.DEVNULL)
        return r.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
