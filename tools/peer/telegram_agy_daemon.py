#!/usr/bin/env python3
"""Lightweight Active-Standby Telegram -> Antigravity (`agy`) responder daemon.

Polls Telegram Bot API `getUpdates` for allowlisted users, persists per-chat
`conversation_id` across turns and HA failovers, and routes incoming messages
through an extensible dispatcher (`route_message`) defaulting to Antigravity
with full autonomous permissions and a project-independent working directory.

Local LM Studio models (`:1234` / `:1235`) are NOT invoked unless Antigravity
itself chooses to delegate a task to cluster tools/subagents.
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

PEER_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.abspath(os.path.join(PEER_DIR, ".."))
REPO_ROOT = os.path.abspath(os.path.join(TOOLS_DIR, ".."))
for _d in (PEER_DIR, TOOLS_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import cluster_lib  # noqa: E402
import openclaw_ctl  # noqa: E402
import peer_ctl  # noqa: E402
import telegram_conv_sync  # noqa: E402


class TelegramConflictError(RuntimeError):
    """Raised when Telegram returns 409 Conflict (another getUpdates poller active)."""


def load_telegram_settings(config_path=None):
    cpath = config_path or openclaw_ctl.openclaw_config_path()
    if not os.path.isfile(cpath):
        raise FileNotFoundError(f"Telegram config not found: {cpath}")
    with open(cpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    tg = (data.get("channels") or {}).get("telegram") or {}
    bot_token = str(tg.get("botToken") or "").strip()
    allow_from = [str(x).strip() for x in (tg.get("allowFrom") or []) if str(x).strip()]
    if not bot_token:
        raise RuntimeError(f"channels.telegram.botToken is missing in {cpath}")
    return {"bot_token": bot_token, "allow_from": allow_from}


def is_authorized_sender(chat_id, user_id, allow_from):
    allow_set = {str(x).strip() for x in (allow_from or []) if str(x).strip()}
    if not allow_set:
        return False
    return (str(chat_id).strip() in allow_set) or (str(user_id).strip() in allow_set)


def chunk_text(text, max_len=3900):
    raw = str(text or "").strip()
    if not raw:
        return []
    if len(raw) <= max_len:
        return [raw]

    chunks = []
    cur = []
    cur_len = 0
    for line in raw.splitlines(keepends=True):
        if len(line) > max_len:
            if cur:
                chunks.append("".join(cur).rstrip("\n"))
                cur = []
                cur_len = 0
            for i in range(0, len(line), max_len):
                part = line[i : i + max_len].strip("\n")
                if part:
                    chunks.append(part)
            continue
        if cur_len + len(line) > max_len and cur:
            chunks.append("".join(cur).rstrip("\n"))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += len(line)
    if cur:
        tail = "".join(cur).rstrip("\n")
        if tail:
            chunks.append(tail)
    return chunks or [raw[:max_len]]


def tg_api_call(bot_token, method, payload=None, timeout=35, retries=None):
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json"} if payload is not None else {}
    if retries is None:
        retries = 1 if method in ("getUpdates", "sendChatAction") else 3
    attempts = max(1, int(retries))
    last_exc = None
    body = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if payload is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = json.loads(r.read().decode("utf-8", "replace"))
            last_exc = None
            break
        except urllib.error.HTTPError as exc:
            err_code = exc.code
            desc = exc.reason or f"HTTP {err_code}"
            try:
                err_body = json.loads(exc.read().decode("utf-8", "replace"))
                err_code = err_body.get("error_code", err_code)
                desc = err_body.get("description") or desc
            except Exception:
                pass
            if int(err_code) == 409:
                raise TelegramConflictError(f"Telegram {method} 409 Conflict: {desc}") from None
            last_exc = RuntimeError(f"Telegram {method} failed ({err_code}): {desc}")
            if int(err_code) < 500 or attempt + 1 >= attempts:
                raise last_exc from None
        except urllib.error.URLError as exc:
            last_exc = RuntimeError(f"Telegram {method} network error: {exc.reason}")
            if attempt + 1 >= attempts:
                raise last_exc from None
        except (ConnectionError, TimeoutError, OSError) as exc:
            last_exc = RuntimeError(f"Telegram {method} network error: {exc}")
            if attempt + 1 >= attempts:
                raise last_exc from None
        except Exception as exc:
            raise RuntimeError(f"Telegram {method} error: {type(exc).__name__}") from None
        time.sleep(0.5 * (2 ** attempt))

    if last_exc is not None:
        raise last_exc from None

    if not body.get("ok"):
        err_code = body.get("error_code")
        desc = body.get("description") or "unknown error"
        if err_code == 409:
            raise TelegramConflictError(f"Telegram {method} 409 Conflict: {desc}")
        raise RuntimeError(f"Telegram {method} returned ok=false ({err_code}): {desc}")
    return body.get("result")


def send_message(bot_token, chat_id, text):
    sent_ids = []
    for chunk in chunk_text(text, max_len=3900):
        res = tg_api_call(bot_token, "sendMessage", {"chat_id": str(chat_id), "text": chunk}, timeout=15)
        if isinstance(res, dict) and res.get("message_id") is not None:
            sent_ids.append(res["message_id"])
    return sent_ids


def start_typing_loop(bot_token, chat_id):
    stop_event = threading.Event()

    def _worker():
        while not stop_event.is_set():
            try:
                tg_api_call(bot_token, "sendChatAction", {"chat_id": str(chat_id), "action": "typing"}, timeout=5)
            except Exception:
                pass
            stop_event.wait(4.0)

    t = threading.Thread(target=_worker, daemon=True, name="tg-typing")
    t.start()
    return stop_event, t


MAX_MEDIA_BYTES = 20 * 1024 * 1024
MEDIA_MAX_AGE_S = 7 * 24 * 3600
MEDIA_MAX_FILES = 100

_MIME_EXT_MAP = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
}

_KIND_DEFAULT_EXT = {
    "voice": ".ogg",
    "audio": ".mp3",
    "photo": ".jpg",
    "video": ".mp4",
    "video_note": ".mp4",
    "document": ".bin",
}

_KIND_DEFAULT_MIME = {
    "voice": "audio/ogg",
    "audio": "audio/mpeg",
    "photo": "image/jpeg",
    "video": "video/mp4",
    "video_note": "video/mp4",
    "document": "application/octet-stream",
}


def media_cache_dir(base_dir=None):
    root = base_dir or openclaw_ctl.state_dir()
    d = os.path.join(root, "telegram-media")
    os.makedirs(d, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def prune_media_cache(cache_dir, max_age_s=MEDIA_MAX_AGE_S, max_files=MEDIA_MAX_FILES):
    if not cache_dir or not os.path.isdir(cache_dir):
        return 0
    now = time.time()
    entries = []
    removed = 0
    try:
        for name in os.listdir(cache_dir):
            path = os.path.join(cache_dir, name)
            if not os.path.isfile(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if max_age_s > 0 and (now - st.st_mtime) > max_age_s:
                try:
                    os.remove(path)
                    removed += 1
                    continue
                except OSError:
                    pass
            entries.append((st.st_mtime, path))
        if max_files > 0 and len(entries) > max_files:
            entries.sort(key=lambda item: item[0])
            for _, old_path in entries[: len(entries) - max_files]:
                try:
                    os.remove(old_path)
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def extract_media_spec(msg):
    """Extract normalized attachment metadata from a Telegram message dict, or None."""
    if not isinstance(msg, dict):
        return None

    voice = msg.get("voice")
    if isinstance(voice, dict) and voice.get("file_id"):
        return {
            "kind": "voice",
            "file_id": str(voice["file_id"]),
            "file_unique_id": str(voice.get("file_unique_id") or ""),
            "file_name": "",
            "mime_type": str(voice.get("mime_type") or "audio/ogg"),
            "duration": voice.get("duration"),
            "file_size": voice.get("file_size"),
        }

    audio = msg.get("audio")
    if isinstance(audio, dict) and audio.get("file_id"):
        return {
            "kind": "audio",
            "file_id": str(audio["file_id"]),
            "file_unique_id": str(audio.get("file_unique_id") or ""),
            "file_name": str(audio.get("file_name") or ""),
            "mime_type": str(audio.get("mime_type") or "audio/mpeg"),
            "duration": audio.get("duration"),
            "file_size": audio.get("file_size"),
            "title": str(audio.get("title") or ""),
            "performer": str(audio.get("performer") or ""),
        }

    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        valid_photos = [p for p in photos if isinstance(p, dict) and p.get("file_id")]
        if valid_photos:
            best = max(
                valid_photos,
                key=lambda p: (int(p.get("file_size") or 0), int(p.get("width") or 0) * int(p.get("height") or 0)),
            )
            return {
                "kind": "photo",
                "file_id": str(best["file_id"]),
                "file_unique_id": str(best.get("file_unique_id") or ""),
                "file_name": "",
                "mime_type": "image/jpeg",
                "file_size": best.get("file_size"),
                "width": best.get("width"),
                "height": best.get("height"),
            }

    doc = msg.get("document")
    if isinstance(doc, dict) and doc.get("file_id"):
        return {
            "kind": "document",
            "file_id": str(doc["file_id"]),
            "file_unique_id": str(doc.get("file_unique_id") or ""),
            "file_name": str(doc.get("file_name") or ""),
            "mime_type": str(doc.get("mime_type") or "application/octet-stream"),
            "file_size": doc.get("file_size"),
        }

    video = msg.get("video")
    if isinstance(video, dict) and video.get("file_id"):
        return {
            "kind": "video",
            "file_id": str(video["file_id"]),
            "file_unique_id": str(video.get("file_unique_id") or ""),
            "file_name": str(video.get("file_name") or ""),
            "mime_type": str(video.get("mime_type") or "video/mp4"),
            "duration": video.get("duration"),
            "file_size": video.get("file_size"),
            "width": video.get("width"),
            "height": video.get("height"),
        }

    vnote = msg.get("video_note")
    if isinstance(vnote, dict) and vnote.get("file_id"):
        return {
            "kind": "video_note",
            "file_id": str(vnote["file_id"]),
            "file_unique_id": str(vnote.get("file_unique_id") or ""),
            "file_name": "",
            "mime_type": "video/mp4",
            "duration": vnote.get("duration"),
            "file_size": vnote.get("file_size"),
        }

    return None


def _safe_ext(name):
    raw_ext = os.path.splitext(str(name or "").strip())[1].lower()
    if raw_ext and re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext):
        return raw_ext
    return ""


def _choose_media_extension(spec, remote_path=""):
    kind = str((spec or {}).get("kind") or "document")
    mime = str((spec or {}).get("mime_type") or "").split(";", 1)[0].strip().lower()
    ext = _safe_ext((spec or {}).get("file_name")) or _safe_ext(remote_path) or _MIME_EXT_MAP.get(mime, "")
    # Telegram voice notes arrive as Ogg Opus with `.oga`; save as `.ogg` for wider tool compatibility.
    if kind == "voice" and ext in ("", ".oga"):
        return ".ogg"
    return ext or _KIND_DEFAULT_EXT.get(kind, ".bin")


def download_telegram_media(bot_token, spec, cache_dir=None, max_bytes=MAX_MEDIA_BYTES, timeout=45):
    """Download a Telegram media attachment via Bot API `getFile` into a private local cache."""
    if not isinstance(spec, dict) or not spec.get("file_id"):
        raise ValueError("Invalid media spec: missing file_id")

    declared_size = spec.get("file_size")
    if declared_size is not None and int(declared_size) > int(max_bytes):
        raise RuntimeError(
            f"File is too large ({int(declared_size) / (1024 * 1024):.1f} MB; Bot API limit is {int(max_bytes) // (1024 * 1024)} MB)."
        )

    file_info = tg_api_call(bot_token, "getFile", {"file_id": spec["file_id"]}, timeout=20)
    if not isinstance(file_info, dict) or not file_info.get("file_path"):
        raise RuntimeError("Telegram getFile did not return a file_path")

    remote_path = str(file_info["file_path"]).lstrip("/")
    if not remote_path or ".." in remote_path.split("/"):
        raise RuntimeError("Telegram getFile returned an invalid file_path")

    api_size = file_info.get("file_size")
    if api_size is not None and int(api_size) > int(max_bytes):
        raise RuntimeError(
            f"File is too large ({int(api_size) / (1024 * 1024):.1f} MB; limit is {int(max_bytes) // (1024 * 1024)} MB)."
        )

    target_dir = cache_dir or media_cache_dir()
    os.makedirs(target_dir, exist_ok=True)
    kind = str(spec.get("kind") or "document")
    ext = _choose_media_extension(spec, remote_path=remote_path)
    uid_raw = str(spec.get("file_unique_id") or file_info.get("file_unique_id") or spec["file_id"][-12:])
    safe_uid = re.sub(r"[^A-Za-z0-9_-]", "", uid_raw)[:24] or "media"
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    filename = f"{stamp}_{kind}_{safe_uid}{ext}"
    dest_path = os.path.join(target_dir, filename)
    tmp_path = f"{dest_path}.tmp.{os.getpid()}.{threading.get_ident()}"

    dl_url = f"https://api.telegram.org/file/bot{bot_token}/{remote_path}"
    total = 0
    for attempt in range(3):
        total = 0
        try:
            req = urllib.request.Request(dl_url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp_path, "wb") as out_f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > int(max_bytes):
                        raise RuntimeError(f"Download exceeded {int(max_bytes) // (1024 * 1024)} MB limit")
                    out_f.write(chunk)
            os.replace(tmp_path, dest_path)
            if os.name != "nt":
                try:
                    os.chmod(dest_path, 0o600)
                except OSError:
                    pass
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            if attempt + 1 >= 3:
                raise
            time.sleep(0.5 * (2 ** attempt))
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    prune_media_cache(target_dir)
    result = dict(spec)
    result["local_path"] = dest_path
    result["downloaded_bytes"] = total
    if not result.get("mime_type"):
        result["mime_type"] = _KIND_DEFAULT_MIME.get(kind, "application/octet-stream")
    return result


def build_media_prompt(media_items, user_text=""):
    """Format downloaded Telegram media attachment(s) and optional text/caption for Antigravity."""
    lines = []
    for item in media_items or []:
        kind = str(item.get("kind") or "file")
        is_reply = bool(item.get("from_reply"))
        prefix = "Replied-to Telegram" if is_reply else "Telegram"
        label = {
            "voice": "voice message",
            "audio": "audio file",
            "photo": "photo",
            "document": "document",
            "video": "video",
            "video_note": "video note",
        }.get(kind, kind)
        lines.append(f"[{prefix} {label} attached]")
        lines.append(f"- Local file: {item['local_path']}")
        if item.get("mime_type"):
            lines.append(f"- MIME type: {item['mime_type']}")
        if item.get("file_name"):
            lines.append(f"- Original name: {item['file_name']}")
        if item.get("duration") is not None:
            lines.append(f"- Duration: {item['duration']}s")
        size_b = item.get("downloaded_bytes") or item.get("file_size")
        if size_b is not None:
            kb = float(size_b) / 1024.0
            lines.append(f"- Size: {kb:.1f} KB" if kb < 1024 else f"- Size: {kb / 1024.0:.2f} MB")
        if item.get("title") or item.get("performer"):
            meta = " - ".join(x for x in (item.get("performer"), item.get("title")) if x)
            lines.append(f"- Track: {meta}")

    if lines:
        lines.append(
            "Inspect/listen to the local file(s) above using read_file and respond directly to the user's request."
        )

    cleaned_text = str(user_text or "").strip()
    if cleaned_text:
        if lines:
            lines.append("")
            lines.append(f"User message:\n{cleaned_text}")
        else:
            lines.append(cleaned_text)
    return "\n".join(lines).strip()


class SessionStore:
    """Persists Telegram update offset and per-chat Antigravity conversation IDs."""

    def __init__(self, state_path=None, sync_dir=None):
        self.state_path = state_path or os.path.join(openclaw_ctl.state_dir(), "telegram-agy-state.json")
        self.sync_dir = sync_dir or ""
        self.shared_path = os.path.join(self.sync_dir, "openclaw-ha", "telegram-sessions.json") if self.sync_dir else ""
        self._lock = threading.Lock()
        self.data = {"last_update_id": 0, "sessions": {}}
        self._load()

    def _safe_load_json(self, path):
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    def _atomic_write(self, path, obj):
        if not path:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)

    def _load(self):
        local = self._safe_load_json(self.state_path)
        if local:
            self.data["last_update_id"] = int(local.get("last_update_id") or 0)
            if isinstance(local.get("sessions"), dict):
                self.data["sessions"] = dict(local["sessions"])

        if self.sync_dir and self.shared_path:
            try:
                telegram_conv_sync._ensure_sync_dir_mounted(self.sync_dir)
            except Exception:
                pass
        shared = self._safe_load_json(self.shared_path)
        if shared:
            shared_sessions = shared.get("sessions") if isinstance(shared.get("sessions"), dict) else shared
            if isinstance(shared_sessions, dict):
                for cid, entry in shared_sessions.items():
                    if not isinstance(entry, dict) or not entry.get("conversation_id"):
                        continue
                    cur = self.data["sessions"].get(cid)
                    if not cur or float(entry.get("updated_at") or 0.0) > float(cur.get("updated_at") or 0.0):
                        self.data["sessions"][cid] = dict(entry)

    def _save(self, sync_sessions=False):
        self._atomic_write(self.state_path, self.data)
        if sync_sessions and self.shared_path:
            try:
                if self.sync_dir:
                    telegram_conv_sync._ensure_sync_dir_mounted(self.sync_dir)
                self._atomic_write(self.shared_path, {"sessions": self.data["sessions"], "updated_at": time.time()})
            except OSError:
                pass

    def get_offset(self):
        with self._lock:
            return int(self.data.get("last_update_id") or 0)

    def set_offset(self, update_id):
        with self._lock:
            uid = int(update_id)
            if uid > int(self.data.get("last_update_id") or 0):
                self.data["last_update_id"] = uid
                self._save(sync_sessions=False)

    def get_conversation_id(self, chat_id):
        with self._lock:
            entry = (self.data.get("sessions") or {}).get(str(chat_id)) or {}
            return entry.get("conversation_id")

    def set_conversation_id(self, chat_id, conv_id):
        if not conv_id:
            return
        with self._lock:
            self.data.setdefault("sessions", {})[str(chat_id)] = {
                "conversation_id": str(conv_id),
                "updated_at": time.time(),
            }
            self._save(sync_sessions=True)

    def clear_conversation(self, chat_id):
        with self._lock:
            removed = self.data.setdefault("sessions", {}).pop(str(chat_id), None)
            self._save(sync_sessions=True)
            return removed is not None


def find_agy_bin():
    cands = [
        os.path.join(os.path.expanduser("~"), ".gemini", "bin", "agy"),
        shutil.which("agy") or "",
    ]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def resolve_default_cwd(cfg=None):
    oc_cfg = ((cfg or {}).get("peer") or {}).get("openclaw") or {}
    raw = str(oc_cfg.get("agy_cwd") or "~").strip()
    if not raw or raw == "~":
        return os.path.expanduser("~")
    expanded = os.path.expanduser(raw)
    return expanded if os.path.isdir(expanded) else os.path.expanduser("~")


def build_agy_command(
    agy_bin,
    prompt,
    conversation_id=None,
    autonomous=True,
    model=None,
    mode=None,
    app_data_dir=telegram_conv_sync.APP_DATA_DIR_NAME,
    project_id=telegram_conv_sync.TELEGRAM_PROJECT_ID,
):
    cmd = [agy_bin]
    if app_data_dir:
        cmd.append(f"--app_data_dir={app_data_dir}")
    if project_id:
        cmd.extend(["--project", str(project_id)])
    cmd.extend(["-p", prompt, "--output-format", "json"])
    if autonomous:
        cmd.append("--dangerously-skip-permissions")
    if mode and str(mode).strip().lower() not in ("", "auto", "default"):
        cmd.extend(["--mode", str(mode).strip()])
    if conversation_id:
        cmd.extend(["--conversation", str(conversation_id)])
    if model:
        cmd.extend(["--model", str(model)])
    return cmd


def parse_agy_output(stdout, stderr="", returncode=0):
    raw_out = (stdout or "").strip()
    raw_err = (stderr or "").strip()
    parsed = None
    if raw_out:
        try:
            obj = json.loads(raw_out)
            if isinstance(obj, dict):
                parsed = obj
        except Exception:
            for line in reversed(raw_out.splitlines()):
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        parsed = obj
                        break
                except Exception:
                    continue

    conv_id = None
    text = ""
    err_msg = ""
    status = ""
    if isinstance(parsed, dict):
        conv_id = parsed.get("conversation_id") or parsed.get("conversationId") or None
        text = str(parsed.get("response") or parsed.get("result") or parsed.get("text") or "").strip()
        err_msg = str(parsed.get("error") or "").strip()
        status = str(parsed.get("status") or "").upper()
    else:
        text = raw_out

    combined_err = f"{err_msg}\n{raw_err}".strip()
    if "authentication required" in combined_err.lower() or "authentication failed" in combined_err.lower():
        return {
            "ok": False,
            "auth_required": True,
            "text": "",
            "conversation_id": None,
            "error": (
                "Antigravity CLI needs a one-time OAuth login on this node. "
                "Send /login here on Telegram (or run '~/.gemini/bin/agy --app_data_dir=antigravity -p \"hi\"' in WSL) and reply with the authorization code."
            ),
        }

    ok = (returncode == 0) and (status != "ERROR") and not err_msg
    if not ok:
        detail = err_msg or (raw_err.splitlines()[-1] if raw_err else f"agy exited with code {returncode}")
        return {"ok": False, "text": text, "conversation_id": conv_id, "error": detail}
    return {"ok": True, "text": text or "(empty response)", "conversation_id": conv_id, "error": ""}


def build_telegram_prompt(user_text, local_node, is_new_session=True):
    if not is_new_session:
        return user_text
    return (
        f"[Telegram Bridge | Active Node: {local_node} | Context: project-independent]\n"
        "You are Antigravity, the user's primary assistant on Telegram.\n"
        "Cluster mesh nodes on Tailscale (:1236): compute nodes 'torre' (PC) and 'portatil' (Laptop), "
        "plus Linux edge nodes 'raspberrypi' (Raspberry Pi 2 Model B witness) and 'arduq' (Arduino UNO Q dual-processor QRB2210 Linux MPU + STM32U585 MCU).\n"
        "Respond directly and concisely for mobile reading. Do NOT load or call local cluster LM Studio models "
        "unless you decide delegating to cluster tools/subagents (or a peer node via cluster-peer) clearly benefits the request.\n\n"
        f"User message:\n{user_text}"
    )


_OAUTH_ABORT_LINE_RE = re.compile(
    r"^\s*(?:authentication required|waiting for authentication|please authenticate|oauth login required)\b",
    re.IGNORECASE,
)


def _run_agy_subprocess(cmd, work_dir, timeout_s, cancel_event=None, on_proc=None):
    proc = subprocess.Popen(
        cmd,
        cwd=work_dir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=(os.name != "nt"),
    )
    if on_proc is not None:
        try:
            on_proc(proc)
        except Exception:
            pass
    out_chunks = []
    auth_abort = threading.Event()

    def _reader():
        try:
            for ln in proc.stdout:
                out_chunks.append(ln)
                if _OAUTH_ABORT_LINE_RE.search(ln) or _OAUTH_URL_RE.search(ln):
                    auth_abort.set()
        except Exception:
            pass

    rt = threading.Thread(target=_reader, daemon=True, name="agy-subproc-reader")
    rt.start()

    deadline = time.monotonic() + float(timeout_s)
    try:
        while True:
            if auth_abort.is_set():
                _terminate_proc(proc)
                rt.join(timeout=1.0)
                return 1, "".join(out_chunks), "Authentication required", None
            if cancel_event is not None and cancel_event.is_set():
                _terminate_proc(proc)
                rt.join(timeout=1.0)
                return None, "", "", "Cancelled by user (/cancel)"
            if proc.poll() is not None:
                rt.join(timeout=2.0)
                return proc.returncode, "".join(out_chunks), "", None
            rem = deadline - time.monotonic()
            if rem <= 0:
                _terminate_proc(proc)
                rt.join(timeout=1.0)
                return None, "", "", f"Antigravity timed out after {timeout_s}s"
            time.sleep(min(0.15, max(0.02, rem)))
    finally:
        if on_proc is not None:
            try:
                on_proc(None)
            except Exception:
                pass


def _close_proc_pipes(proc):
    for stream in (getattr(proc, "stdout", None), getattr(proc, "stdin", None)):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def _terminate_proc(proc):
    if proc.poll() is not None:
        _close_proc_pipes(proc)
        return
    try:
        if os.name != "nt" and hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        try:
            if os.name != "nt" and hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            pass
    _close_proc_pipes(proc)


def run_antigravity_turn(
    prompt,
    conversation_id=None,
    cwd=None,
    autonomous=True,
    model=None,
    mode=None,
    timeout_s=300,
    agy_bin=None,
    local_node="torre",
    cancel_event=None,
    on_proc=None,
):
    exe = agy_bin or find_agy_bin()
    if not exe:
        return {"ok": False, "text": "", "conversation_id": None, "error": "agy binary not found (~/.gemini/bin/agy)"}

    work_dir = cwd or os.path.expanduser("~")
    if not os.path.isdir(work_dir):
        work_dir = os.path.expanduser("~")

    t_start = time.monotonic()
    framed_prompt = build_telegram_prompt(prompt, local_node=local_node, is_new_session=not bool(conversation_id))
    cmd = build_agy_command(exe, framed_prompt, conversation_id=conversation_id, autonomous=autonomous, model=model, mode=mode)
    try:
        rc, out_s, err_s, abort_err = _run_agy_subprocess(cmd, work_dir, timeout_s, cancel_event=cancel_event, on_proc=on_proc)
        if abort_err:
            return {"ok": False, "text": "", "conversation_id": conversation_id, "error": abort_err}
    except Exception as exc:
        return {"ok": False, "text": "", "conversation_id": conversation_id, "error": str(exc)}

    res = parse_agy_output(out_s, err_s, rc)
    if cancel_event is not None and cancel_event.is_set():
        return res
    if (
        not res["ok"]
        and conversation_id
        and "oauth login" not in res["error"].lower()
        and any(k in res["error"].lower() for k in ("conversation", "session", "not found", "unknown"))
    ):
        rem_timeout = max(10.0, float(timeout_s) - (time.monotonic() - t_start))
        fresh_prompt = build_telegram_prompt(prompt, local_node=local_node, is_new_session=True)
        fresh_cmd = build_agy_command(exe, fresh_prompt, conversation_id=None, autonomous=autonomous, model=model, mode=mode)
        try:
            rc2, out2, err2, abort2 = _run_agy_subprocess(fresh_cmd, work_dir, rem_timeout, cancel_event=cancel_event, on_proc=on_proc)
            if not abort2:
                return parse_agy_output(out2, err2, rc2)
        except Exception:
            pass
    return res


def route_message(text, ctx=None):
    """Extensible inbound router. Defaults to Antigravity; future message/job rules hook in here."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return {"action": "ignore"}

    parts = cleaned.split(None, 1)
    cmd_tok = parts[0].split("@")[0].lower()
    arg_str = parts[1].strip() if len(parts) > 1 else ""
    if cmd_tok in ("/help", "/start"):
        return {
            "action": "reply",
            "text": (
                "Antigravity Telegram Bridge is active (supports text, voice, audio, photos, documents & video).\n"
                "Commands:\n"
                "  /new — Start a fresh Antigravity conversation\n"
                "  /cancel — Abort an in-flight Antigravity turn\n"
                "  /status — Show active leader, responder & peer status\n"
                "  /takeover [node] — Transfer Telegram leadership (default: sibling compute node)\n"
                "  /login — Complete one-time Antigravity OAuth login from Telegram\n"
                "  /help — Show this help"
            ),
        }
    if cmd_tok in ("/new", "/reset"):
        return {"action": "reset", "text": "Started a fresh Antigravity session."}
    if cmd_tok in ("/cancel", "/stop"):
        return {"action": "cancel"}
    if cmd_tok == "/status":
        return {"action": "status"}
    if cmd_tok == "/takeover":
        return {"action": "takeover", "target_node": arg_str.strip().lower()}
    if cmd_tok in ("/login", "/auth"):
        return {"action": "login", "code": arg_str}
    return {"action": "antigravity", "prompt": cleaned}


_OAUTH_URL_RE = re.compile(r"https://accounts\.google\.com/o/oauth2/auth\S+")


class OAuthFlowManager:
    """Manages an interactive Antigravity CLI OAuth login flow over Telegram."""

    def __init__(
        self,
        agy_bin=None,
        cwd=None,
        app_data_dir=telegram_conv_sync.APP_DATA_DIR_NAME,
        project_id=telegram_conv_sync.TELEGRAM_PROJECT_ID,
    ):
        self.agy_bin = agy_bin
        self.cwd = cwd or os.path.expanduser("~")
        self.app_data_dir = app_data_dir
        self.project_id = project_id
        self._lock = threading.Lock()
        self.proc = None
        self.oauth_url = ""
        self.pending_prompt = ""
        self._lines = []
        self._reader_thread = None

    def _build_login_command(self, exe):
        cmd = [exe]
        if self.app_data_dir:
            cmd.append(f"--app_data_dir={self.app_data_dir}")
        if self.project_id:
            cmd.extend(["--project", str(self.project_id)])
        cmd.extend(["-p", "hi"])
        return cmd

    def is_waiting_for_code(self):
        with self._lock:
            return self.proc is not None and self.proc.poll() is None

    def cancel(self):
        with self._lock:
            p = self.proc
            self.proc = None
            self.oauth_url = ""
            self.pending_prompt = ""
            self._reader_thread = None
        if p is not None:
            _terminate_proc(p)

    def start_flow(self, pending_prompt=""):
        self.cancel()
        exe = self.agy_bin or find_agy_bin()
        if not exe:
            return {"ok": False, "error": "agy binary not found (~/.gemini/bin/agy)"}

        try:
            telegram_conv_sync.ensure_app_oauth_token(app_dir_name=self.app_data_dir)
        except Exception:
            pass

        proc = subprocess.Popen(
            self._build_login_command(exe),
            cwd=self.cwd if os.path.isdir(self.cwd) else os.path.expanduser("~"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=(os.name != "nt"),
        )
        lines = []
        url_holder = {"url": ""}
        url_ev = threading.Event()

        def _reader():
            try:
                for ln in proc.stdout:
                    lines.append(ln)
                    m = _OAUTH_URL_RE.search(ln)
                    if m and not url_holder["url"]:
                        url_holder["url"] = m.group(0).strip()
                        url_ev.set()
            except Exception:
                pass
            finally:
                url_ev.set()

        t = threading.Thread(target=_reader, daemon=True, name="agy-oauth-reader")
        t.start()
        url_ev.wait(timeout=8.0)

        if url_holder["url"] and proc.poll() is None:
            with self._lock:
                self.proc = proc
                self.oauth_url = url_holder["url"]
                self.pending_prompt = pending_prompt or ""
                self._lines = lines
                self._reader_thread = t
            return {"ok": True, "already_authenticated": False, "url": url_holder["url"]}

        # Already authenticated or exited early
        try:
            proc.wait(timeout=10.0)
        except Exception:
            _terminate_proc(proc)
        t.join(timeout=2.0)
        out_txt = "".join(lines).strip()
        if proc.returncode == 0 and "authentication required" not in out_txt.lower():
            return {"ok": True, "already_authenticated": True, "output": out_txt}
        return {"ok": False, "error": out_txt or "Failed to start OAuth flow"}

    def submit_code(self, raw_code):
        code = str(raw_code or "").strip()
        if "code=" in code and ("http://" in code or "https://" in code or "?" in code or "&" in code):
            m = re.search(r"[?&]code=([^&\s]+)", code)
            if m:
                import urllib.parse
                code = urllib.parse.unquote(m.group(1))
        with self._lock:
            proc = self.proc
            pending = self.pending_prompt
            lines = self._lines
            reader_t = self._reader_thread
            self.proc = None
            self.oauth_url = ""
            self.pending_prompt = ""
            self._reader_thread = None
        if proc is None or proc.poll() is not None:
            return {"ok": False, "error": "OAuth login session expired (60s timeout). Send /login to get a fresh URL."}
        try:
            proc.stdin.write(code + "\n")
            proc.stdin.flush()
            proc.stdin.close()
        except Exception as exc:
            _terminate_proc(proc)
            return {"ok": False, "error": f"Failed to send authorization code: {exc}"}

        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.25)
        if proc.poll() is None:
            _terminate_proc(proc)
            if reader_t is not None:
                reader_t.join(timeout=1.0)
            return {"ok": False, "error": "Timed out verifying OAuth code. Send /login to try again."}

        if reader_t is not None:
            reader_t.join(timeout=2.0)
        out_txt = "".join(lines).strip()
        low = out_txt.lower()
        if proc.returncode == 0 and "authentication failed" not in low and "error:" not in low:
            return {"ok": True, "pending_prompt": pending}
        return {"ok": False, "error": out_txt[-600:] if out_txt else f"OAuth exited with code {proc.returncode}"}


def _resolve_takeover_target(cfg, local_node, requested_node=""):
    """Resolve /takeover [node] target: empty -> sibling compute node, explicit -> validate non-edge node."""
    nodes = cfg.get("nodes") or {}
    compute_nodes = [
        n for n, nd in nodes.items()
        if not str((nd or {}).get("role") or "").startswith("edge-")
    ]
    req = str(requested_node or "").strip().lower()
    if not req:
        siblings = [n for n in compute_nodes if n != local_node]
        if siblings:
            return siblings[0], None
        if local_node in compute_nodes:
            return local_node, None
        return None, "No compute sibling node configured for Telegram takeover."
    if req not in nodes:
        return None, f"Unknown node {req!r}. Valid compute nodes: {', '.join(compute_nodes) or 'torre, portatil'}."
    if req not in compute_nodes:
        return None, f"Node {req!r} is an edge node and cannot host Telegram leadership. Valid compute nodes: {', '.join(compute_nodes)}."
    return req, None


def _prompt_preview(text, max_len=60):
    collapsed = " ".join(str(text or "").split())
    if not collapsed:
        return "(media/empty)"
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max(1, max_len - 3)].rstrip() + "..."


def format_status_reply(cfg, store, chat_id, active_turn=None, queued_count=0):
    local_node = cfg.get("local_node") or "torre"
    conv_id = store.get_conversation_id(chat_id)
    conv_short = f"{conv_id[:8]}..." if conv_id else "none"
    task_line = "Task: idle"
    if active_turn and (active_turn.get("thread") is None or active_turn["thread"].is_alive()):
        elapsed = int(max(0, time.time() - float(active_turn.get("started_at") or time.time())))
        preview = active_turn.get("prompt_preview") or "(running)"
        cancelling = " (cancelling)" if (active_turn.get("cancel") and active_turn["cancel"].is_set()) else ""
        task_line = f'Task: running ({elapsed}s){cancelling} — "{preview}"'
    peer_lines = []
    try:
        st = peer_ctl.collect_status(cfg)
        for nname, nd in (st.get("nodes") or {}).items():
            state = "online" if nd.get("reachable") else "offline"
            peer_lines.append(f"- {nname}: {state}")
    except Exception as exc:
        peer_lines.append(f"- status check error: {exc}")
    lines = [
        f"Active Leader: {local_node}",
        "Responder: antigravity (full permissions, cwd=~)",
        f"Session: {conv_short}",
        task_line,
    ]
    if queued_count > 0:
        lines.append(f"Queued: {int(queued_count)}")
    lines.append("Peers:\n" + "\n".join(peer_lines))
    return "\n".join(lines)


def run_daemon(repo_root=REPO_ROOT, poll_timeout=25):
    cfg = cluster_lib.load_cluster_config(repo_root)
    local_node = cfg.get("local_node") or "torre"
    oc_cfg = ((cfg.get("peer") or {}).get("openclaw") or {})
    autonomous = bool(oc_cfg.get("agy_autonomous", True))
    model = (oc_cfg.get("agy_model") or "").strip() or None
    mode = (oc_cfg.get("agy_mode") or "").strip() or None
    timeout_s = int(oc_cfg.get("agy_timeout_s") or 300)
    cwd = resolve_default_cwd(cfg)
    sync_dir = openclaw_ctl.resolve_sync_dir(cfg)

    tg_cfg = load_telegram_settings()
    bot_token = tg_cfg["bot_token"]
    allow_from = tg_cfg["allow_from"]
    store = SessionStore(sync_dir=sync_dir)
    try:
        telegram_conv_sync.ensure_telegram_project()
        telegram_conv_sync.ensure_app_oauth_token()
    except Exception as exc:
        print(f"[telegram-agy] project init warning: {exc}", flush=True)

    stop_event = threading.Event()

    def _on_signal(signum, _frame):
        print(f"[telegram-agy] received signal {signum}; shutting down", flush=True)
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    print(
        f"[telegram-agy] started node={local_node} cwd={cwd} autonomous={autonomous} allow_count={len(allow_from)}",
        flush=True,
    )

    MAX_PENDING_PER_CHAT = 10
    active_turns = {}
    pending_turns = {}
    turns_lock = threading.Lock()
    oauth_mgr = OAuthFlowManager(cwd=cwd)

    def _send_oauth_prompt(chat_id, pending_prompt=""):
        flow = oauth_mgr.start_flow(pending_prompt=pending_prompt)
        if flow.get("already_authenticated"):
            send_message(bot_token, chat_id, f"Antigravity CLI on {local_node} is already authenticated!")
            return True
        if flow.get("ok") and flow.get("url"):
            msg_txt = (
                f"🔐 Antigravity CLI on '{local_node}' needs a one-time OAuth sign-in:\n\n"
                f"1. Open this link in your browser:\n{flow['url']}\n\n"
                "2. Sign in and copy the authorization code.\n"
                "3. Reply here with the code (within 60s) — I will complete the login automatically."
            )
            send_message(bot_token, chat_id, msg_txt)
            return True
        send_message(bot_token, chat_id, f"Could not start OAuth login on {local_node}: {flow.get('error')}")
        return False

    def _run_single_turn(chat_id, turn_state, prompt_text, media_jobs=None):
        conv_id = store.get_conversation_id(chat_id)
        t_stop, t_thread = start_typing_loop(bot_token, chat_id)
        effective_prompt = str(prompt_text or "").strip()
        cancel_ev = turn_state["cancel"]
        res = None
        try:
            if media_jobs:
                downloaded = []
                reply_errors = []
                for spec, is_reply in media_jobs:
                    try:
                        info = download_telegram_media(bot_token, spec)
                        info["from_reply"] = bool(is_reply)
                        downloaded.append(info)
                    except Exception as exc:
                        kind_lbl = spec.get("kind") or "media"
                        print(f"[telegram-agy] media download error ({kind_lbl}): {exc}", flush=True)
                        if not is_reply:
                            try:
                                send_message(bot_token, chat_id, f"Could not download Telegram {kind_lbl}: {exc}")
                            except Exception:
                                pass
                            return
                        reply_errors.append(f"(Note: could not download replied-to {kind_lbl}: {exc})")
                if downloaded:
                    effective_prompt = build_media_prompt(downloaded, user_text=effective_prompt)
                if reply_errors:
                    effective_prompt = (effective_prompt + "\n\n" + "\n".join(reply_errors)).strip()
                if not effective_prompt:
                    return

            if conv_id and sync_dir:
                try:
                    telegram_conv_sync.sync_conversation_bidirectional(conv_id, sync_dir, local_node=local_node)
                except Exception as exc:
                    print(f"[telegram-agy] pre-turn conv sync warning: {exc}", flush=True)

            try:
                telegram_conv_sync.ensure_app_oauth_token()
            except Exception as exc:
                print(f"[telegram-agy] oauth token warning: {exc}", flush=True)

            def _on_proc(p):
                with turns_lock:
                    if active_turns.get(chat_id) is turn_state:
                        turn_state["proc"] = p

            res = run_antigravity_turn(
                effective_prompt,
                conversation_id=conv_id,
                cwd=cwd,
                autonomous=autonomous,
                model=model,
                mode=mode,
                timeout_s=timeout_s,
                local_node=local_node,
                cancel_event=cancel_ev,
                on_proc=_on_proc,
            )
        except Exception as exc:
            print(f"[telegram-agy] turn error: {exc}", flush=True)
            res = {"ok": False, "text": "", "conversation_id": conv_id, "error": str(exc)}
        finally:
            t_stop.set()
            t_thread.join(timeout=1.0)
            with turns_lock:
                if active_turns.get(chat_id) is turn_state:
                    turn_state["proc"] = None

        if res is None:
            return
        if res.get("auth_required"):
            try:
                _send_oauth_prompt(chat_id, pending_prompt=effective_prompt)
            except Exception as exc:
                print(f"[telegram-agy] oauth prompt error: {exc}", flush=True)
            return

        final_conv_id = res.get("conversation_id") or conv_id
        if res.get("conversation_id"):
            store.set_conversation_id(chat_id, res["conversation_id"])
        reply_text = res["text"] if res.get("ok") else f"Antigravity error: {res.get('error') or 'unknown error'}"
        try:
            send_message(bot_token, chat_id, reply_text)
        except Exception as exc:
            print(f"[telegram-agy] reply send error: {exc}", flush=True)
        if final_conv_id and sync_dir:
            def _post_sync(cid=final_conv_id):
                try:
                    sres = telegram_conv_sync.sync_conversation_bidirectional(cid, sync_dir, local_node=local_node)
                    if sres.get("action") == "pushed":
                        sib, _ = _resolve_takeover_target(cfg, local_node, "")
                        if sib and openclaw_ctl._probe_node_peer(cfg, sib, timeout=1.5):
                            peer_ctl.exec_command(
                                cfg,
                                sib,
                                "cluster-telegram sync-conv",
                                target_os="wsl",
                                timeout_s=30,
                                wait_s=0.0,
                                queue_if_offline=False,
                            )
                except Exception as exc:
                    print(f"[telegram-agy] post-turn conv sync warning: {exc}", flush=True)

            threading.Thread(target=_post_sync, daemon=True, name="tg-conv-sync").start()

    def _start_async_turn(chat_id, prompt_text, media_jobs=None):
        turn_state = {
            "thread": None,
            "cancel": threading.Event(),
            "started_at": time.time(),
            "prompt_preview": _prompt_preview(prompt_text),
            "proc": None,
            "cancelled_at": None,
        }

        def _worker():
            cur_prompt = prompt_text
            cur_media = media_jobs
            try:
                while not stop_event.is_set():
                    _run_single_turn(chat_id, turn_state, cur_prompt, media_jobs=cur_media)
                    if stop_event.is_set():
                        break
                    with turns_lock:
                        if active_turns.get(chat_id) is not turn_state:
                            break
                        q = pending_turns.get(chat_id)
                        if not q:
                            active_turns.pop(chat_id, None)
                            break
                        nxt = q.pop(0)
                        if not q:
                            pending_turns.pop(chat_id, None)
                        turn_state["cancel"] = threading.Event()
                        turn_state["started_at"] = time.time()
                        turn_state["prompt_preview"] = _prompt_preview(nxt.get("prompt"))
                        turn_state["proc"] = None
                        turn_state["cancelled_at"] = None
                        cur_prompt = nxt.get("prompt") or ""
                        cur_media = nxt.get("media_jobs")
            finally:
                with turns_lock:
                    if active_turns.get(chat_id) is turn_state:
                        active_turns.pop(chat_id, None)

        th = threading.Thread(target=_worker, daemon=True, name=f"tg-agy-{chat_id}")
        turn_state["thread"] = th
        with turns_lock:
            active_turns[chat_id] = turn_state
        th.start()

    def _abort_chat_turns(chat_id):
        with turns_lock:
            cur_turn = active_turns.get(chat_id)
            dropped = len(pending_turns.pop(chat_id, []))
            proc = cur_turn.get("proc") if cur_turn else None
            is_alive = bool(cur_turn and cur_turn["thread"] and cur_turn["thread"].is_alive())
            if is_alive:
                cur_turn["cancel"].set()
                prev_cancelled_at = cur_turn.get("cancelled_at")
                if prev_cancelled_at is not None and (time.time() - prev_cancelled_at) > 5.0:
                    active_turns.pop(chat_id, None)
                elif prev_cancelled_at is None:
                    cur_turn["cancelled_at"] = time.time()
            else:
                active_turns.pop(chat_id, None)
        if is_alive and proc is not None:
            _terminate_proc(proc)
        return is_alive, dropped

    while not stop_event.is_set():
        offset = store.get_offset()
        req_payload = {
            "timeout": int(poll_timeout),
            "allowed_updates": ["message"],
        }
        if offset > 0:
            req_payload["offset"] = offset + 1

        try:
            updates = tg_api_call(bot_token, "getUpdates", req_payload, timeout=int(poll_timeout) + 10) or []
        except TelegramConflictError as exc:
            print(f"[telegram-agy] {exc}; releasing lease and stopping poller", flush=True)
            try:
                openclaw_ctl.get_lease_store(cfg).release(local_node)
            except Exception:
                pass
            return 49
        except Exception as exc:
            print(f"[telegram-agy] poll error: {exc}", flush=True)
            stop_event.wait(3.0)
            continue

        for upd in updates:
            if stop_event.is_set():
                break
            if not isinstance(upd, dict):
                continue
            uid = upd.get("update_id")
            if uid is not None:
                store.set_offset(uid)

            msg = upd.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
            user_id = str((msg.get("from") or {}).get("id") or "").strip()
            if not chat_id:
                continue
            if not is_authorized_sender(chat_id, user_id, allow_from):
                print("[telegram-agy] ignored message from unauthorized sender", flush=True)
                continue

            text = (msg.get("text") or msg.get("caption") or "").strip()
            direct_media = extract_media_spec(msg)
            reply_media = extract_media_spec(msg.get("reply_to_message") or {})
            route = route_message(text, ctx={"chat_id": chat_id, "local_node": local_node})
            act = route.get("action")
            if act == "ignore" and direct_media is None:
                continue
            if direct_media is not None and act == "ignore":
                act = "antigravity"
                route = {"action": "antigravity", "prompt": text}
            if act == "reply":
                try:
                    send_message(bot_token, chat_id, route["text"])
                except Exception as exc:
                    print(f"[telegram-agy] send error: {exc}", flush=True)
                continue
            if act == "cancel":
                oauth_mgr.cancel()
                is_alive, dropped = _abort_chat_turns(chat_id)
                if is_alive:
                    msg_txt = "Cancelling active Antigravity task..." + (f" (cleared {dropped} queued)" if dropped > 0 else "")
                elif dropped > 0:
                    msg_txt = f"Cleared {dropped} queued task(s)."
                else:
                    msg_txt = "No active task to cancel."
                try:
                    send_message(bot_token, chat_id, msg_txt)
                except Exception as exc:
                    print(f"[telegram-agy] cancel send error: {exc}", flush=True)
                continue
            if act == "login":
                code_arg = route.get("code") or ""
                if code_arg and oauth_mgr.is_waiting_for_code():
                    res_auth = oauth_mgr.submit_code(code_arg)
                    if res_auth.get("ok"):
                        send_message(bot_token, chat_id, f"✅ Antigravity CLI authenticated on {local_node}!")
                        if res_auth.get("pending_prompt"):
                            _start_async_turn(chat_id, res_auth["pending_prompt"])
                    else:
                        send_message(bot_token, chat_id, f"OAuth login failed: {res_auth.get('error')}")
                else:
                    _send_oauth_prompt(chat_id)
                continue
            if act == "reset":
                oauth_mgr.cancel()
                _abort_chat_turns(chat_id)
                store.clear_conversation(chat_id)
                try:
                    send_message(bot_token, chat_id, route["text"])
                except Exception as exc:
                    print(f"[telegram-agy] send error: {exc}", flush=True)
                continue
            if act == "status":
                with turns_lock:
                    cur = active_turns.get(chat_id)
                    cur_alive = dict(cur) if (cur and cur.get("thread") and cur["thread"].is_alive()) else None
                    q_cnt = len(pending_turns.get(chat_id) or [])
                try:
                    send_message(bot_token, chat_id, format_status_reply(cfg, store, chat_id, active_turn=cur_alive, queued_count=q_cnt))
                except Exception as exc:
                    print(f"[telegram-agy] status send error: {exc}", flush=True)
                continue
            if act == "takeover":
                target, err_msg = _resolve_takeover_target(cfg, local_node, route.get("target_node") or "")
                if err_msg:
                    try:
                        send_message(bot_token, chat_id, err_msg)
                    except Exception as exc:
                        print(f"[telegram-agy] takeover error send failed: {exc}", flush=True)
                    continue
                try:
                    if target == local_node:
                        tk = openclaw_ctl.cmd_takeover(cfg)
                        send_message(bot_token, chat_id, f"Takeover on {local_node}: ok={tk.get('ok')}")
                    else:
                        send_message(bot_token, chat_id, f"Transferring active Telegram leadership from {local_node} to {target}...")
                        tk = peer_ctl.remote_openclaw_control(cfg, "takeover", target_node=target)
                        if not tk.get("ok"):
                            send_message(bot_token, chat_id, f"Takeover to {target} failed: {tk.get('error') or tk}")
                except Exception as exc:
                    print(f"[telegram-agy] takeover error: {exc}", flush=True)
                    try:
                        send_message(bot_token, chat_id, f"Takeover to {target} failed: {exc}")
                    except Exception:
                        pass
                continue
            if act == "antigravity":
                if direct_media is None and oauth_mgr.is_waiting_for_code():
                    res_auth = oauth_mgr.submit_code(route["prompt"])
                    if res_auth.get("ok"):
                        send_message(bot_token, chat_id, f"✅ Antigravity CLI authenticated on {local_node}!")
                        if res_auth.get("pending_prompt"):
                            _start_async_turn(chat_id, res_auth["pending_prompt"])
                    else:
                        send_message(bot_token, chat_id, f"OAuth login failed: {res_auth.get('error')}")
                    continue
                media_jobs = []
                if direct_media is not None:
                    media_jobs.append((direct_media, False))
                if reply_media is not None:
                    media_jobs.append((reply_media, True))
                queued_notice = None
                start_now = False
                with turns_lock:
                    cur_turn = active_turns.get(chat_id)
                    if cur_turn and not (cur_turn.get("thread") and cur_turn["thread"].is_alive()):
                        active_turns.pop(chat_id, None)
                        cur_turn = None
                    if cur_turn is not None:
                        q = pending_turns.setdefault(chat_id, [])
                        if len(q) < MAX_PENDING_PER_CHAT:
                            q.append({"prompt": route["prompt"], "media_jobs": media_jobs or None})
                            q_len = len(q)
                            elapsed = int(max(0, time.time() - float(cur_turn.get("started_at") or time.time())))
                            preview = cur_turn.get("prompt_preview") or "(running)"
                            queued_notice = (
                                f"Queued (#{q_len}) — running previous task ({elapsed}s: {preview}). "
                                "Will run automatically next (send /cancel to abort)."
                            )
                        else:
                            queued_notice = (
                                f"Queue is full ({MAX_PENDING_PER_CHAT} pending). "
                                "Send /status to check or /cancel to abort."
                            )
                    else:
                        start_now = True
                if queued_notice is not None:
                    try:
                        send_message(bot_token, chat_id, queued_notice)
                    except Exception:
                        pass
                    continue
                if start_now:
                    _start_async_turn(chat_id, route["prompt"], media_jobs=media_jobs or None)

    print("[telegram-agy] stopped cleanly", flush=True)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Active-Standby Telegram -> Antigravity responder daemon")
    ap.add_argument("--repo-root", default=REPO_ROOT)
    ap.add_argument("--poll-timeout", type=int, default=25)
    args = ap.parse_args(argv)
    return run_daemon(repo_root=os.path.abspath(args.repo_root), poll_timeout=args.poll_timeout)


if __name__ == "__main__":
    raise SystemExit(main())
