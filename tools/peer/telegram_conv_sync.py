#!/usr/bin/env python3
"""Safe bidirectional sync of Telegram Antigravity conversations between desktop nodes.

Unifies Telegram CLI sessions into the Desktop App data directory (`~/.gemini/antigravity`)
under a shared project (`telegram-bridge-app`, displayed as "Telegram") and syncs SQLite
snapshots (`sqlite3.backup`), annotations, and brain artifacts through the shared Drive sync dir.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

APP_DATA_DIR_NAME = "antigravity"
CLI_DATA_DIR_NAME = "antigravity-cli"
TELEGRAM_PROJECT_ID = "telegram-bridge-app"  # 19 bytes (matches len("default-cli-project"))
TELEGRAM_PROJECT_NAME = "Telegram"

_OLD_PROJ_WIRE = b"\x92\x01\x13default-cli-project"
_NEW_PROJ_WIRE = b"\x92\x01\x13" + TELEGRAM_PROJECT_ID.encode("ascii")


def gemini_root():
    return os.path.join(os.path.expanduser("~"), ".gemini")


def app_data_root(app_dir_name=APP_DATA_DIR_NAME):
    return os.path.join(gemini_root(), app_dir_name)


def ensure_telegram_project(project_id=TELEGRAM_PROJECT_ID, project_name=TELEGRAM_PROJECT_NAME, home_dir=None):
    """Ensure the shared Telegram project descriptor exists in ~/.gemini/config/projects/."""
    home = os.path.abspath(home_dir or os.path.expanduser("~"))
    proj_dir = os.path.join(gemini_root(), "config", "projects")
    os.makedirs(proj_dir, exist_ok=True)
    proj_path = os.path.join(proj_dir, f"{project_id}.json")
    folder_uri = "file://" + home.replace("\\", "/")
    desired = {
        "id": project_id,
        "name": project_name,
        "projectResources": {"resources": [{"folderUri": folder_uri}]},
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }
    if os.path.isfile(proj_path):
        try:
            with open(proj_path, "r", encoding="utf-8") as f:
                cur = json.load(f)
            if cur.get("id") == project_id and cur.get("name") == project_name:
                return proj_path
        except Exception:
            pass
    tmp = f"{proj_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(desired, f, indent=2)
        f.write("\n")
    os.replace(tmp, proj_path)
    return proj_path


def ensure_app_oauth_token(app_dir_name=APP_DATA_DIR_NAME, cli_dir_name=CLI_DATA_DIR_NAME):
    """Ensure Desktop App dir has a copy of the CLI OAuth token (without logging token contents)."""
    src = os.path.join(app_data_root(cli_dir_name), "antigravity-oauth-token")
    dst = os.path.join(app_data_root(app_dir_name), "antigravity-oauth-token")
    try:
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            return {"ok": True, "action": "present", "path": dst}
    except OSError:
        pass
    try:
        if not (os.path.isfile(src) and os.path.getsize(src) > 0):
            return {"ok": False, "action": "missing_source", "path": dst}
    except OSError:
        return {"ok": False, "action": "missing_source", "path": dst}

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = f"{dst}.{os.getpid()}.tmp"
    try:
        shutil.copy2(src, tmp)
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, dst)
        if os.name != "nt":
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return {"ok": True, "action": "copied", "path": dst}


def is_conversation_locked(conv_id, app_dir_name=APP_DATA_DIR_NAME):
    """Return True if an active Antigravity turn holds the OS flock on presence/<conv_id>.lock."""
    lock_path = os.path.join(app_data_root(app_dir_name), "presence", f"{conv_id}.lock")
    if not os.path.isfile(lock_path) or fcntl is None:
        return False
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_step_count(db_path):
    """Read step count safely from a conversation SQLite DB (including live WAL pages)."""
    if not db_path or not os.path.isfile(db_path):
        return 0
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        row = con.execute("SELECT COUNT(*) FROM steps").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def sqlite_snapshot_backup(src_db, dst_db):
    """Create a self-contained, WAL-safe atomic SQLite snapshot from src_db to dst_db."""
    os.makedirs(os.path.dirname(dst_db), exist_ok=True)
    tmp_db = f"{dst_db}.{os.getpid()}.tmp"
    src = None
    dst = None
    try:
        src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
        dst = sqlite3.connect(tmp_db, timeout=5.0)
        src.backup(dst)
        dst.commit()
    except Exception:
        try:
            if os.path.exists(tmp_db):
                os.remove(tmp_db)
        except OSError:
            pass
        raise
    finally:
        for c in (dst, src):
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
    os.replace(tmp_db, dst_db)
    if os.name != "nt":
        try:
            os.chmod(dst_db, 0o600)
        except OSError:
            pass
    return dst_db


def rewrite_project_id_in_db(db_path, new_project_id=TELEGRAM_PROJECT_ID):
    """Rewrite top-level protobuf field #18 from default-cli-project to new_project_id (same length)."""
    if len(new_project_id.encode("ascii")) != len("default-cli-project"):
        raise ValueError("new_project_id must be 19 ASCII bytes for safe in-place wire replacement")
    new_wire = b"\x92\x01\x13" + new_project_id.encode("ascii")
    con = sqlite3.connect(db_path, timeout=5.0)
    changed = False
    try:
        rows = con.execute("SELECT rowid, data FROM trajectory_metadata_blob").fetchall()
        for rowid, blob in rows:
            if isinstance(blob, (bytes, bytearray)) and _OLD_PROJ_WIRE in blob:
                updated = bytes(blob).replace(_OLD_PROJ_WIRE, new_wire)
                con.execute("UPDATE trajectory_metadata_blob SET data=? WHERE rowid=?", (updated, rowid))
                changed = True
        try:
            cur = con.execute("UPDATE trajectory_meta SET source=1 WHERE source=17")
            if cur.rowcount and cur.rowcount > 0:
                changed = True
        except sqlite3.Error:
            pass
        if changed:
            con.commit()
    finally:
        con.close()
    return changed


def _copy_tree_safe(src_dir, dst_dir):
    if not src_dir or not os.path.isdir(src_dir):
        return
    os.makedirs(dst_dir, exist_ok=True)
    for root, dirs, files in os.walk(src_dir):
        rel = os.path.relpath(root, src_dir)
        # Skip ephemeral system logs/locks inside brain
        dirs[:] = [d for d in dirs if d not in ("logs",)]
        target_root = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            if name.endswith((".lock", ".tmp")):
                continue
            sp = os.path.join(root, name)
            dp = os.path.join(target_root, name)
            try:
                if os.path.isfile(dp):
                    st_s, st_d = os.stat(sp), os.stat(dp)
                    if st_s.st_size == st_d.st_size and abs(st_s.st_mtime - st_d.st_mtime) < 1.0:
                        continue
                tmp = f"{dp}.{os.getpid()}.tmp"
                shutil.copy2(sp, tmp)
                os.replace(tmp, dp)
            except OSError:
                pass


def refresh_app_summary_index(conv_id, project_id=TELEGRAM_PROJECT_ID, title=None, step_count=None, app_dir_name=APP_DATA_DIR_NAME):
    """Update conversation_summaries.db so the Desktop App sidebar displays the synced thread."""
    app_root = app_data_root(app_dir_name)
    sum_db = os.path.join(app_root, "conversation_summaries.db")
    if not os.path.isfile(sum_db):
        return False
    con = None
    try:
        con = sqlite3.connect(sum_db, timeout=5.0)
        exists = con.execute(
            "SELECT conversation_id, title, step_count, raw_summary FROM conversation_summaries WHERE conversation_id=?",
            (conv_id,),
        ).fetchone()
        now_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime())
        home_uri = json.dumps(["file://" + os.path.expanduser("~").replace("\\", "/")])
        eff_title = title or (exists[1] if exists and exists[1] else "Telegram Bridge — Antigravity")
        eff_steps = int(step_count) if step_count is not None else (int(exists[2]) if exists else 0)
        if exists:
            raw_sum = exists[3]
            if isinstance(raw_sum, (bytes, bytearray)) and _OLD_PROJ_WIRE in raw_sum and len(project_id.encode("ascii")) == len("default-cli-project"):
                raw_sum = bytes(raw_sum).replace(_OLD_PROJ_WIRE, b"\x92\x01\x13" + project_id.encode("ascii"))
            con.execute(
                "UPDATE conversation_summaries SET project_id=?, app_data_dir=?, source='', title=?, step_count=?, last_modified_time=?, raw_summary=? "
                "WHERE conversation_id=?",
                (project_id, app_dir_name, eff_title, eff_steps, now_iso, raw_sum, conv_id),
            )
        else:
            con.execute(
                "INSERT INTO conversation_summaries "
                "(conversation_id, title, preview, step_count, last_modified_time, workspace_uris, status, source, "
                "project_id, agent_name, parent_conversation_id, nesting_depth, battle_id, winning_conversation_id, "
                "not_fully_idle, killed, last_user_input_time, last_user_input_step_index, app_data_dir, raw_summary, group_id) "
                "VALUES (?, ?, ?, ?, ?, ?, 'CASCADE_RUN_STATUS_IDLE', '', ?, '', '', 0, '', '', 0, 0, ?, -1, ?, X'', '')",
                (conv_id, eff_title, eff_title, eff_steps, now_iso, home_uri, project_id, now_iso, app_dir_name),
            )
        con.commit()
        return True
    except Exception:
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _nudge_agy_index(app_dir_name=APP_DATA_DIR_NAME):
    agy = os.path.join(gemini_root(), "bin", "agy")
    if not (os.path.isfile(agy) and os.access(agy, os.X_OK)):
        return
    try:
        subprocess.run(
            [agy, f"--app_data_dir={app_dir_name}", "conversations", "list"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except Exception:
        pass


def _archive_cli_copy(conv_id, cli_dir_name=CLI_DATA_DIR_NAME):
    """Move migrated CLI DB files out of antigravity-cli/conversations so language_server won't re-index them."""
    cli_root = app_data_root(cli_dir_name)
    conv_dir = os.path.join(cli_root, "conversations")
    backup_dir = os.path.join(cli_root, "migrated-backup")
    moved = []
    for suf in (".db", ".db-wal", ".db-shm"):
        src = os.path.join(conv_dir, f"{conv_id}{suf}")
        if os.path.exists(src):
            os.makedirs(backup_dir, exist_ok=True)
            dst = os.path.join(backup_dir, f"{conv_id}{suf}")
            try:
                shutil.move(src, dst)
                moved.append(src)
            except OSError:
                pass
    return moved


def migrate_cli_conversation_to_app(conv_id, project_id=TELEGRAM_PROJECT_ID):
    """One-time safe migration of an existing antigravity-cli conversation into ~/.gemini/antigravity/."""
    ensure_telegram_project(project_id=project_id)
    ensure_app_oauth_token()
    cli_root = app_data_root(CLI_DATA_DIR_NAME)
    app_root = app_data_root(APP_DATA_DIR_NAME)
    src_db = os.path.join(cli_root, "conversations", f"{conv_id}.db")
    dst_db = os.path.join(app_root, "conversations", f"{conv_id}.db")
    if not os.path.isfile(src_db):
        return {"ok": False, "skipped": True, "reason": "cli_db_missing"}

    cli_steps = read_step_count(src_db)
    app_steps = read_step_count(dst_db)
    if app_steps >= cli_steps and app_steps > 0:
        if is_conversation_locked(conv_id, APP_DATA_DIR_NAME):
            return {"ok": False, "reason": "app_conv_locked"}
        rewrote = rewrite_project_id_in_db(dst_db, new_project_id=project_id)
        archived = _archive_cli_copy(conv_id)
        refresh_app_summary_index(conv_id, project_id=project_id, step_count=app_steps)
        if archived:
            _nudge_agy_index(APP_DATA_DIR_NAME)
        return {"ok": True, "migrated": False, "steps": app_steps, "rewrote_project_id": rewrote, "archived_cli": bool(archived)}
    if is_conversation_locked(conv_id, APP_DATA_DIR_NAME):
        return {"ok": False, "reason": "app_conv_locked"}

    for suf in ("-wal", "-shm"):
        p = dst_db + suf
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    sqlite_snapshot_backup(src_db, dst_db)
    rewrote = rewrite_project_id_in_db(dst_db, new_project_id=project_id)

    src_ann = os.path.join(cli_root, "annotations", f"{conv_id}.pbtxt")
    dst_ann = os.path.join(app_root, "annotations", f"{conv_id}.pbtxt")
    if os.path.isfile(src_ann):
        os.makedirs(os.path.dirname(dst_ann), exist_ok=True)
        shutil.copy2(src_ann, dst_ann)

    _copy_tree_safe(os.path.join(cli_root, "brain", conv_id), os.path.join(app_root, "brain", conv_id))
    archived = _archive_cli_copy(conv_id)
    refresh_app_summary_index(conv_id, project_id=project_id, step_count=cli_steps)
    _nudge_agy_index(APP_DATA_DIR_NAME)
    return {"ok": True, "migrated": True, "steps": cli_steps, "rewrote_project_id": rewrote, "archived_cli": bool(archived)}


def _ensure_sync_dir_mounted(sync_dir):
    """Self-heal stale WSL drvfs mounts (e.g. /mnt/g ENODEV after Windows sleep/Google Drive restart)."""
    if not sync_dir:
        return False
    try:
        if os.path.isdir(sync_dir):
            os.listdir(sync_dir)
            return True
    except OSError:
        pass
    parts = sync_dir.split("/")
    if os.name != "nt" and len(parts) >= 3 and parts[1] == "mnt" and len(parts[2]) == 1 and parts[2].isalpha():
        drv = parts[2].upper()
        mnt = f"/mnt/{parts[2].lower()}"
        try:
            subprocess.run(
                ["wsl.exe", "-u", "root", "-e", "sh", "-c", f"umount -l {mnt} 2>/dev/null || true; mkdir -p {mnt}; mount -t drvfs {drv}: {mnt}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except Exception:
            pass
    try:
        return os.path.isdir(sync_dir) and (os.listdir(sync_dir) is not None)
    except OSError:
        return False


def sync_conversation_bidirectional(conv_id, sync_dir, local_node="torre", project_id=TELEGRAM_PROJECT_ID):
    """Bidirectionally sync a Telegram conversation between ~/.gemini/antigravity and shared sync_dir."""
    if not conv_id or not sync_dir or not _ensure_sync_dir_mounted(sync_dir):
        return {"ok": False, "action": "noop", "reason": "missing_conv_or_sync_dir"}

    ensure_telegram_project(project_id=project_id)
    ensure_app_oauth_token()
    app_root = app_data_root(APP_DATA_DIR_NAME)
    local_db = os.path.join(app_root, "conversations", f"{conv_id}.db")
    local_ann = os.path.join(app_root, "annotations", f"{conv_id}.pbtxt")
    local_brain = os.path.join(app_root, "brain", conv_id)

    shared_dir = os.path.join(sync_dir, "telegram-conversations", conv_id)
    shared_db = os.path.join(shared_dir, "conversation.db")
    shared_ann = os.path.join(shared_dir, "annotations.pbtxt")
    shared_brain = os.path.join(shared_dir, "brain")
    shared_meta_path = os.path.join(shared_dir, "meta.json")

    local_steps = read_step_count(local_db)
    shared_meta = {}
    if os.path.isfile(shared_meta_path):
        try:
            with open(shared_meta_path, "r", encoding="utf-8") as f:
                shared_meta = json.load(f) or {}
        except Exception:
            shared_meta = {}
    shared_steps = int(shared_meta.get("step_count") or 0)
    if shared_steps == 0 and os.path.isfile(shared_db):
        shared_steps = read_step_count(shared_db)

    if local_steps == 0 and shared_steps == 0:
        return {"ok": True, "action": "noop", "local_steps": 0, "shared_steps": 0}

    if local_steps > shared_steps:
        if is_conversation_locked(conv_id, APP_DATA_DIR_NAME):
            return {"ok": True, "action": "deferred_locked", "local_steps": local_steps, "shared_steps": shared_steps}
        os.makedirs(shared_dir, exist_ok=True)
        sqlite_snapshot_backup(local_db, shared_db)
        if os.path.isfile(local_ann):
            tmp_ann = f"{shared_ann}.{os.getpid()}.tmp"
            shutil.copy2(local_ann, tmp_ann)
            os.replace(tmp_ann, shared_ann)
        _copy_tree_safe(local_brain, shared_brain)
        meta = {
            "conversation_id": conv_id,
            "project_id": project_id,
            "source_node": local_node,
            "step_count": local_steps,
            "updated_at": time.time(),
            "title": shared_meta.get("title") or "Telegram Bridge — Antigravity",
        }
        tmp_meta = f"{shared_meta_path}.{os.getpid()}.tmp"
        with open(tmp_meta, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
            f.write("\n")
        os.replace(tmp_meta, shared_meta_path)
        refresh_app_summary_index(
            conv_id,
            project_id=project_id,
            title=meta["title"],
            step_count=local_steps,
        )
        return {"ok": True, "action": "pushed", "local_steps": local_steps, "shared_steps": local_steps}

    if shared_steps > local_steps and os.path.isfile(shared_db):
        if is_conversation_locked(conv_id, APP_DATA_DIR_NAME):
            return {"ok": True, "action": "deferred_locked", "local_steps": local_steps, "shared_steps": shared_steps}
        os.makedirs(os.path.dirname(local_db), exist_ok=True)
        for suf in ("-wal", "-shm"):
            p = local_db + suf
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        sqlite_snapshot_backup(shared_db, local_db)
        rewrite_project_id_in_db(local_db, new_project_id=project_id)
        if os.path.isfile(shared_ann):
            os.makedirs(os.path.dirname(local_ann), exist_ok=True)
            tmp_ann = f"{local_ann}.{os.getpid()}.tmp"
            shutil.copy2(shared_ann, tmp_ann)
            os.replace(tmp_ann, local_ann)
        _copy_tree_safe(shared_brain, local_brain)
        refresh_app_summary_index(
            conv_id,
            project_id=project_id,
            title=shared_meta.get("title") or "Telegram Bridge — Antigravity",
            step_count=shared_steps,
        )
        _nudge_agy_index(APP_DATA_DIR_NAME)
        return {"ok": True, "action": "pulled", "local_steps": shared_steps, "shared_steps": shared_steps}

    return {"ok": True, "action": "in_sync", "local_steps": local_steps, "shared_steps": shared_steps}


def list_tracked_conversation_ids(sync_dir):
    """Return active Telegram conversation IDs from shared telegram-sessions.json."""
    if not sync_dir or not _ensure_sync_dir_mounted(sync_dir):
        return []
    spath = os.path.join(sync_dir, "openclaw-ha", "telegram-sessions.json")
    if not os.path.isfile(spath):
        return []
    try:
        with open(spath, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        return []
    sessions = data.get("sessions") if isinstance(data.get("sessions"), dict) else data
    ids = []
    if isinstance(sessions, dict):
        for entry in sessions.values():
            if isinstance(entry, dict) and entry.get("conversation_id"):
                cid = str(entry["conversation_id"]).strip()
                if cid and cid not in ids:
                    ids.append(cid)
    return ids


def sync_all_telegram_conversations(sync_dir, local_node="torre", project_id=TELEGRAM_PROJECT_ID):
    """Sync all tracked Telegram conversations bidirectionally."""
    ensure_app_oauth_token()
    results = {}
    for cid in list_tracked_conversation_ids(sync_dir):
        try:
            results[cid] = sync_conversation_bidirectional(cid, sync_dir, local_node=local_node, project_id=project_id)
        except Exception as exc:
            results[cid] = {"ok": False, "error": str(exc)}
    return results
