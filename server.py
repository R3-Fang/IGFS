"""
server.py — IGFS local web UI

Run: python3 server.py
Open: http://localhost:5000
"""

import io
import json
import mimetypes
import tempfile
import shutil
import hashlib
import logging
import threading
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, send_file, abort, request
from instagrapi import Client

from codec import encode, decode
from igcrypto import encrypt, decrypt
from ig_errors import (
    IGErrorHandler,
    load_credentials,
    make_client,
    prompt_new_session,
)

# ── Paths ─────────────────────────────────────────────────────────────────────
INDEX_FILE   = Path("index.json")
INDEX_BACKUP = Path("index.backup.json")
CACHE_DIR    = Path(".cache")
STAGING_DIR  = Path(".staging")
CACHE_MAX_MB = 500

CACHE_DIR.mkdir(exist_ok=True)
STAGING_DIR.mkdir(exist_ok=True)

DELAY_BETWEEN_CHUNKS = 45
MAX_RETRIES          = 3
RETRY_BACKOFF        = 60

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger(__name__)

# ── Init credentials ──────────────────────────────────────────────────────────
SESSION_ID, PASSWORD = load_credentials()
if not SESSION_ID:
    SESSION_ID, PASSWORD = prompt_new_session("")

app      = Flask(__name__)
_ig      = None
_ig_lock = threading.Lock()


def get_ig() -> IGErrorHandler:
    global _ig
    with _ig_lock:
        if _ig is None:
            cl  = make_client(SESSION_ID, PASSWORD)
            _ig = IGErrorHandler(cl, SESSION_ID, PASSWORD)
    return _ig


# ── Index ─────────────────────────────────────────────────────────────────────
def load_index() -> dict:
    if INDEX_FILE.exists():
        idx = json.loads(INDEX_FILE.read_text())
        needs_save = False
        for key, entry in idx.items():
            if "path" not in entry:
                entry["path"] = key
                needs_save = True
        if needs_save:
            save_index(idx)
        return idx
    return {}


def save_index(index: dict):
    INDEX_BACKUP.write_text(json.dumps(index, indent=2))
    INDEX_FILE.write_text(json.dumps(index, indent=2))


# ── Cache ─────────────────────────────────────────────────────────────────────
def cache_path(rel_path: str) -> Path:
    p = CACHE_DIR / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def evict_cache():
    total = sum(f.stat().st_size for f in CACHE_DIR.rglob("*") if f.is_file())
    if total < CACHE_MAX_MB * 1024 * 1024:
        return
    for f in sorted(CACHE_DIR.rglob("*"), key=lambda f: f.stat().st_atime):
        size = f.stat().st_size
        f.unlink(missing_ok=True)
        total -= size
        if total < CACHE_MAX_MB * 1024 * 1024 * 0.8:
            break


# ── Download ──────────────────────────────────────────────────────────────────
def fetch_file(filename: str) -> bytes:
    cached = cache_path(filename)
    if cached.exists():
        return cached.read_bytes()

    index = load_index()
    if filename not in index:
        raise FileNotFoundError(filename)

    post_ids = index[filename]["post_ids"]
    ig       = get_ig()
    tmp      = Path(tempfile.mkdtemp())

    try:
        def dl(args):
            i, pid = args
            path = ig.call(ig.cl.photo_download, int(pid), folder=tmp)
            return i, path

        chunk_paths = []
        with ThreadPoolExecutor(max_workers=min(4, len(post_ids))) as ex:
            for i, path in ex.map(dl, enumerate(post_ids)):
                chunk_paths.append((i, path))

        chunk_paths.sort(key=lambda x: x[0])
        decoded    = decode([p for _, p in chunk_paths], tmp)
        file_bytes = decrypt(decoded.read_bytes(), PASSWORD)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    evict_cache()
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(file_bytes)
    return file_bytes


# ── Upload ────────────────────────────────────────────────────────────────────
def upload_bytes(name: str, rel_path: str, raw: bytes, ig: IGErrorHandler) -> dict:
    staging = Path(tempfile.mkdtemp(dir=STAGING_DIR))
    try:
        tmp_enc = staging / f"{name}.enc"
        tmp_enc.parent.mkdir(parents=True, exist_ok=True)
        tmp_enc.write_bytes(encrypt(raw, PASSWORD))
        chunks = encode(tmp_enc, staging / "chunks")

        post_ids = []
        for i, chunk in enumerate(chunks):
            caption = json.dumps({"igfs": 1, "n": name, "i": i, "t": len(chunks)})
            media = ig.call(ig.cl.photo_upload, chunk, caption=caption)
            post_ids.append(str(media.pk))
            ig.cl.dump_settings(Path(".insta_session.json"))
            if i < len(chunks) - 1:
                time.sleep(DELAY_BETWEEN_CHUNKS)

        return {
            "name":     name,
            "path":     rel_path,
            "size":     len(raw),
            "chunks":   len(chunks),
            "post_ids": post_ids,
            "hash":     hashlib.sha256(raw).hexdigest(),
            "uploaded": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ── Path listing ──────────────────────────────────────────────────────────────
def list_path(prefix: str, index: dict) -> dict:
    prefix = prefix.strip("/")
    files   = []
    folders = set()

    for key, entry in index.items():
        if prefix:
            if not key.startswith(prefix + "/"):
                continue
            remainder = key[len(prefix) + 1:]
        else:
            remainder = key

        parts = remainder.split("/")
        if len(parts) == 1:
            entry_copy = dict(entry)
            if "path" not in entry_copy:
                entry_copy["path"] = key
            files.append(entry_copy)
        else:
            folders.add(parts[0])

    return {"files": files, "folders": sorted(folders)}


# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return HTML_UI


@app.route("/api/files")
def list_files():
    path   = request.args.get("path", "").strip()
    idx    = load_index()
    result = list_path(path, idx)
    for f in result["files"]:
        f["cached"] = cache_path(f["path"]).exists()
    result["files"].sort(key=lambda f: f["uploaded"], reverse=True)
    return jsonify(result)


@app.route("/api/file/<path:filename>")
def serve_file(filename):
    try:
        file_bytes = fetch_file(filename)
    except FileNotFoundError:
        abort(404)
    except Exception as e:
        log.error(f"serve {filename}: {e}")
        return jsonify({"error": str(e)}), 500

    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return send_file(io.BytesIO(file_bytes), mimetype=mime,
                     as_attachment=False, download_name=filename)


@app.route("/api/upload", methods=["POST"])
def upload_file_api():
    if "file" not in request.files:
        return jsonify({"error": "no file"}), 400

    f        = request.files["file"]
    folder   = request.form.get("folder", "").strip("/")
    name     = Path(f.filename).name   # strip any path the browser may send
    raw      = f.read()

    if not name or not raw:
        return jsonify({"error": "empty file"}), 400

    # folder is the full parent path already computed by the UI
    rel_path = f"{folder}/{name}" if folder else name

    idx = load_index()
    ig  = get_ig()

    try:
        if rel_path in idx:
            for pid in idx[rel_path]["post_ids"]:
                try: ig.call(ig.cl.media_delete, pid)
                except Exception: pass
            cache_path(rel_path).unlink(missing_ok=True)

        entry         = upload_bytes(name, rel_path, raw, ig)
        idx[rel_path] = entry
        save_index(idx)
        return jsonify({"ok": True, "entry": entry})

    except Exception as e:
        log.error(f"upload {rel_path}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/delete/<path:filename>", methods=["DELETE"])
def delete_file(filename):
    idx = load_index()
    if filename not in idx:
        abort(404)

    cache_path(filename).unlink(missing_ok=True)
    del idx[filename]
    save_index(idx)
    return jsonify({"ok": True})


@app.route("/api/folder/<path:folder_path>", methods=["DELETE"])
def delete_folder(folder_path):
    folder_path    = folder_path.strip("/")
    idx            = load_index()
    keys_to_delete = [k for k in idx if k.startswith(folder_path + "/") or k == folder_path]

    for key in keys_to_delete:
        cache_path(key).unlink(missing_ok=True)
        del idx[key]

    save_index(idx)
    return jsonify({"ok": True, "deleted": keys_to_delete})

@app.route("/api/cache/clear", methods=["DELETE"])
def clear_cache():
    shutil.rmtree(CACHE_DIR, ignore_errors=True)
    CACHE_DIR.mkdir()
    return jsonify({"ok": True})


# ── UI ────────────────────────────────────────────────────────────────────────
HTML_UI = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>IGFS - Secure Vault</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Orbitron:wght@400;700;900&display=swap" rel="stylesheet">
<style>
:root {
  --bg:          #1C1D1F;
  --surface:     #18191A;
  --surface-2:   #212326;
  --border:      #212326;
  --border-light:#2A2B2F;
  --accent:      #E03E3E;
  --accent-dim:  rgba(224, 62, 62, 0.08);
  --accent-mid:  rgba(224, 62, 62, 0.16);
  --accent-muted:#5A2323;
  --text:        #E4E6EB;
  --text-bright: #E4E6EB;
  --muted:       #90949C;
  --muted-2:     #6B6F78;
  --danger:      #E03E3E;
  --green:       #51cf66;
  --blue:        #74c0fc;
  --purple:      #da77f2;
  --ui-sans:     'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Oxygen', 'Ubuntu', 'Cantarell', 'Fira Sans', 'Helvetica Neue', sans-serif;
  --tech-heading:'Orbitron', 'Inter', monospace;
  --mono:        -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Roboto', 'Oxygen', 'Ubuntu', 'Cantarell', 'Fira Sans', 'Droid Sans', 'Helvetica Neue', monospace;
}

*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

body {
  font-family: var(--ui-sans);
  background: var(--bg);
  color: var(--text);
  min-height: 100vh;
  font-size: 15px;
  padding-bottom: 42px;
  /* remove transform and width from here */
}

.scale-wrap {
  transform: scale(1.33);
  transform-origin: top left;
  width: 75.1%;
}

/* ── Scrollbar ── */
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: #404040; border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: #505050; }

.container {
  max-width: 1440px;
  width: 96%;
  margin: 0 auto;
  padding: 22px 0;
}

/* ── Header ── */
.app-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding-bottom: 20px;
  margin-bottom: 24px;
  border-bottom: 1px solid var(--border);
}

.logo-wrap { display: flex; align-items: center; gap: 10px; }
.logo-mark {
  width: 28px; height: 28px;
  background: var(--accent);
  border-radius: 3px;
  display: flex; align-items: center; justify-content: center;
  font-size: 11px; font-weight: 700; color: #fff;
  letter-spacing: 0.02em;
  flex-shrink: 0;
}
.logo {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-bright);
  letter-spacing: 0.08em;
  font-family: var(--tech-heading);
}
.logo span { color: var(--muted); font-weight: 400; margin-left: 6px; font-size: 13px; }

.top-icons { display: flex; gap: 4px; align-items: center; }
.top-icon-btn {
  background: none;
  border: 1px solid transparent;
  border-radius: 4px;
  color: var(--muted);
  cursor: pointer;
  width: 32px; height: 32px;
  display: flex; align-items: center; justify-content: center;
  transition: all 0.15s;
}
.top-icon-btn:hover {
  color: var(--text);
  border-color: var(--border-light);
  background: var(--surface-2);
}
.top-icon-btn svg { width: 16px; height: 16px; fill: currentColor; }

/* ── Toolbar ── */
.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
}

.toolbar-left { display: flex; align-items: center; gap: 8px; }
.toolbar-right { display: flex; align-items: center; gap: 8px; }

/* Breadcrumb */
.breadcrumb {
  display: flex;
  align-items: center;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 0 4px;
  height: 36px;
  gap: 0;
}
.bc-root {
  font-size: 11px;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  padding: 0 8px;
  font-weight: 600;
  background: none;
  border: none;
  cursor: pointer;
  transition: all 0.1s;
  border-radius: 3px;
}
.bc-root:hover { background: var(--surface-2); color: var(--accent); }
.bc-btn {
  background: none;
  border: none;
  color: var(--text);
  font-family: var(--mono);
  font-size: 14px;
  cursor: pointer;
  padding: 0 10px;
  height: 100%;
  border-radius: 3px;
  transition: all 0.1s;
}
.bc-btn:hover { background: var(--surface-2); color: var(--accent); }
.bc-sep { color: var(--muted-2); font-size: 12px; }

/* Search */
.search-wrap { position: relative; }
.search-icon {
  position: absolute;
  left: 10px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--muted-2);
  font-size: 13px;
  pointer-events: none;
}
#search {
  background: rgba(0, 0, 0, 0.2);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 0 10px 0 32px;
  color: var(--text-bright);
  font-family: var(--mono);
  font-size: 14px;
  width: 240px;
  height: 36px;
  outline: none;
  transition: border-color 0.15s;
}
#search:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-dim); }
#search::placeholder { color: var(--muted-2); }

/* ── Buttons ── */
.btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 0 16px;
  height: 36px;
  border-radius: 4px;
  border: 1px solid var(--border-light);
  background: transparent;
  color: var(--text);
  font-family: var(--mono);
  font-size: 14px;
  cursor: pointer;
  transition: all 0.12s;
  white-space: nowrap;
}
.btn:hover { border-color: var(--border-light); color: var(--text-bright); background: var(--surface-2); }
.btn-ghost { border-color: var(--border); color: var(--text); background: var(--surface); }
.btn-ghost:hover { border-color: var(--accent); color: var(--text-bright); background: rgba(224, 62, 62, 0.08); }
.btn-primary { border-color: var(--accent); color: var(--accent); background: transparent; }
.btn-primary:hover { background: var(--accent); color: var(--text-bright); }

/* ── Panel ── */
.results-box {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 4px;
  overflow: hidden;
}
.results-box-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 0 16px;
  height: 48px;
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
}
.results-box-title {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--muted);
  text-transform: uppercase;
}
.file-actions { display: flex; gap: 6px; }

/* ── Table ── */
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; }

th {
  padding: 10px 16px;
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
  text-align: left;
  border-bottom: 1px solid var(--border);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  background: rgba(255,255,255,0.01);
  user-select: none;
}
td {
  padding: 0 16px;
  height: 48px;
  border-bottom: 1px solid #1c1c1c;
  vertical-align: middle;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
tbody tr:last-child td { border-bottom: none; }
tbody tr { cursor: pointer; transition: background 0.08s; }
tbody tr:hover { background: rgba(255, 102, 102, 0.05); }
tbody tr:hover td { border-bottom-color: transparent; }

/* ── File cells ── */
.file-cell { display: flex; align-items: center; gap: 10px; overflow: hidden; }

.ficon {
  width: 42px;
  height: 28px;
  border-radius: 3px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 20px;
  font-weight: 400;
  flex-shrink: 0;
  letter-spacing: 0.03em;
  background: transparent;
  border: none;
  color: currentColor;
}

.ficon svg {
  width: 100%;
  height: 100%;
  stroke-width: 1.5;
}
.ficon.folder {
  color: var(--accent);
}
.ficon.ext-pdf  { color: #ff6666; }
.ficon.ext-md,
.ficon.ext-txt  { color: #74c0fc; }
.ficon.ext-png,
.ficon.ext-jpg,
.ficon.ext-jpeg,
.ficon.ext-gif,
.ficon.ext-svg { color: #da77f2; }
.ficon.ext-json { color: #ffd43b; }
.ficon.ext-zip,
.ficon.ext-tar,
.ficon.ext-rar { color: #51cf66; }
.ficon.ext-xlsx,
.ficon.ext-xls,
.ficon.ext-csv,
.ficon.ext-ppt,
.ficon.ext-pptx { color: #ffd43b; }
.ficon.ext-doc,
.ficon.ext-docx { color: #4299ff; }
.ficon.ext-mp4 { color: #ff6666; }
.ficon.ext-mp3,
.ficon.ext-wav { color: #a78bfa; }
.ficon.ext-html { color: #ff8c42; }
.ficon.ext-css { color: #4299ff; }
.ficon.ext-js { color: #ffd43b; }
.ficon.ext-ts { color: #4299ff; }
.ficon.ext-py { color: #4299ff; }
.ficon.ext-sql { color: #51cf66; }
.ficon.ext-sh { color: #e0e0e0; }

/* fallback for unknown extensions */
.ficon:not(.folder):not([class*="ext-"]) {
  color: var(--text-bright);
}

.fname { font-size: 15px; color: var(--text-bright); overflow: hidden; text-overflow: ellipsis; font-weight: 500; }
.fname-sub { font-size: 11px; color: var(--muted); margin-top: 1px; }

.cached-badge {
  font-size: 10px;
  padding: 1px 5px;
  border-radius: 2px;
  background: rgba(255, 102, 102, 0.25);
  color: #ffaaaa;
  border: 1px solid rgba(255, 102, 102, 0.5);
  margin-left: 7px;
  vertical-align: middle;
}

.meta { color: var(--muted); font-size: 14px; }

.del-btn-cell { text-align: right; width: 48px; }
.del-btn {
  background: none;
  border: none;
  color: var(--muted-2);
  cursor: pointer;
  font-size: 15px;
  padding: 8px 10px;
  border-radius: 3px;
  transition: all 0.1s;
  line-height: 1;
}
.del-btn:hover { color: var(--danger); background: rgba(255, 68, 68, 0.08); }

/* ── Empty / loading states ── */
.state-row td {
  text-align: center;
  padding: 40px 0;
  color: var(--muted);
  font-size: 12px;
}
.state-label { color: var(--muted); margin-bottom: 4px; }
.state-hint  { color: var(--muted-2); font-size: 11px; }

/* ── Statusbar ── */
.statusbar {
  position: fixed; bottom: 0; left: 0; width: 100%;
  padding: 0 20px;
  height: 30px;
  font-size: 11px;
  color: var(--muted);
  background: #1a1a1a;
  border-top: 1px solid var(--border);
  display: flex; align-items: center; gap: 8px;
  z-index: 50;
  letter-spacing: 0.02em;
}
.dot {
  width: 6px; height: 6px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 6px var(--accent);
  flex-shrink: 0;
}
.dot.offline { background: var(--muted-2); box-shadow: none; }

/* ── Modal ── */
.overlay {
  display: none;
  position: fixed;
  top: 0;
  left: 0;
  width: 100vw;
  height: 100vh;
  background: rgba(0,0,0,0.6);
  backdrop-filter: blur(8px);
  z-index: 100;
  align-items: center;
  justify-content: center;
}
.overlay.open { display: flex; }

.dialog-backdrop {
  display: none;
  position: fixed;
  top: 0;
  left: 0;
  width: 100vw;
  height: 100vh;
  background: rgba(0,0,0,0.65);
  backdrop-filter: blur(10px);
  z-index: 110;
  align-items: center;
  justify-content: center;
}
.dialog-backdrop.open { display: flex; }

.dialog-box {
  width: 420px;
  max-width: 90vw;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: 0 18px 50px rgba(0,0,0,0.45);
  overflow: hidden;
}
.dialog-header {
  padding: 18px 20px 14px;
  background: var(--surface-2);
  border-bottom: 1px solid var(--border);
}
.dialog-title {
  margin: 0;
  color: var(--text-bright);
  font-family: var(--tech-heading);
  font-size: 13px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}
.dialog-body {
  padding: 18px 20px;
  color: var(--text);
  font-family: var(--mono);
  font-size: 14px;
  line-height: 1.5;
}
.dialog-message {
  margin-bottom: 14px;
  color: var(--text);
}
.dialog-input {
  width: 100%;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text-bright);
  border-radius: 6px;
  padding: 10px 12px;
  font-family: var(--mono);
  font-size: 14px;
  outline: none;
}
.dialog-actions {
  display: flex;
  gap: 10px;
  padding: 12px 20px 18px;
  background: var(--surface);
  justify-content: flex-end;
}
.dialog-actions .btn {
  min-width: 92px;
}
.dialog-actions .btn-secondary {
  color: var(--muted);
  border-color: var(--border);
  background: var(--surface);
}
.dialog-actions .btn-secondary:hover {
  color: var(--text-bright);
  border-color: var(--border-light);
  background: var(--surface-2);
}
.dialog-actions .btn-danger {
  color: var(--accent);
  border-color: var(--accent);
  background: transparent;
}
.dialog-actions .btn-danger:hover {
  color: var(--text-bright);
  background: var(--accent);
}

.modal {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  width: 500px;
  max-width: 95vw;
  max-width: 95vw;
  overflow: hidden;
  box-shadow: 0 10px 40px rgba(0, 0, 0, 0.4);
}
.modal-header {
  padding: 16px 20px;
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.modal-title {
  font-size: 14px;
  color: var(--text-bright);
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  font-family: var(--tech-heading);
}
.modal-body { padding: 20px; }

.tabs {
  display: flex;
  gap: 4px;
  margin-bottom: 16px;
  background: rgba(255, 51, 51, 0.03);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 3px;
}
.tab {
  flex: 1;
  padding: 8px 12px;
  font-size: 14px;
  color: var(--muted);
  background: none;
  border: none;
  border-radius: 4px;
  cursor: pointer;
  font-family: var(--mono);
  transition: all 0.12s;
  text-align: center;
}
.tab.active { color: var(--text-bright); background: var(--surface); border: 1px solid var(--border); }
.tab:not(.active):hover { color: var(--text); }

.panel { display: none; }
.panel.active { display: block; }

.field-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 6px; display: block; }
.field-input {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: rgba(0, 0, 0, 0.3);
  color: var(--text-bright);
  font-family: var(--mono);
  font-size: 14px;
  outline: none;
  margin-bottom: 14px;
  transition: border-color 0.15s;
}
.field-input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-dim); }

.drop-zone {
  border: 2px dashed var(--border-light);
  border-radius: 6px;
  padding: 32px 20px;
  text-align: center;
  cursor: pointer;
  color: var(--muted);
  font-size: 15px;
  transition: all 0.15s;
  background: rgba(255, 102, 102, 0.03);
}
.drop-zone:hover, .drop-zone.drag {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-dim);
}
.drop-icon { font-size: 20px; margin-bottom: 6px; }
.drop-hint { font-size: 11px; color: var(--muted-2); margin-top: 4px; }

.queue {
  margin-top: 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 180px;
  overflow-y: auto;
}
.qi {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  background: rgba(255, 102, 102, 0.03);
  border: 1px solid var(--border);
  border-radius: 4px;
  font-size: 14px;
}
.qi-name { flex: 1; color: var(--text-bright); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.qi-path { font-size: 11px; color: var(--muted); max-width: 130px; overflow: hidden; text-overflow: ellipsis; }
.qi-status { font-size: 11px; color: var(--muted); flex-shrink: 0; }
.qi-status.done     { color: var(--green); }
.qi-status.error    { color: var(--danger); }
.qi-status.uploading{ color: #ffb300; }

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
}

/* ── Spinner ── */
@keyframes spin { to { transform: rotate(360deg); } }
.spin {
  display: inline-block;
  width: 11px; height: 11px;
  border: 1.5px solid #3a4f6f;
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.65s linear infinite;
  vertical-align: middle;
}
 </style>
 </head>
 <body>

<div class="scale-wrap">
  <div class="container">
    <header class="app-header">
      <div class="logo-wrap">
        <div class="logo-mark">IG</div>
        <div class="logo">IGFS <span>// SECURE VAULT</span></div>
      </div>
    <div class="top-icons">
    </div>
  </header>

  <div class="toolbar">
    <div class="toolbar-left">
      <div class="breadcrumb" id="breadcrumb"></div>
    </div>
    <div class="toolbar-right">
      <div class="search-wrap">
        <span class="search-icon">⌕</span>
        <input id="search" type="text" placeholder="filter targets..." oninput="filterItems()">
      </div>
      <button class="btn btn-ghost" onclick="newFolder()">+ folder</button>
      <button class="btn btn-ghost" onclick="clearCache()">↻ cache</button>
      <button class="btn btn-primary" onclick="openUpload()">↑ upload</button>
    </div>
  </div>

  <div class="results-box">
    <div class="results-box-header">
      <div class="results-box-title">File Explorer</div>
      <div class="file-actions" id="header-counts"></div>
    </div>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th style="width:50%">name</th>
            <th style="width:14%">size</th>
            <th style="width:11%">chunks</th>
            <th style="width:20%">uploaded</th>
            <th style="width:48px"></th>
          </tr>
        </thead>
        <tbody id="list">
          <tr class="state-row">
            <td colspan="5">
              <div class="state-label"><span class="spin"></span>&nbsp; mapping active directory...</div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
    </div>
    </div>
  </div>
  <div class="statusbar">
    <span class="dot" id="dot"></span>
    <span id="status">connecting to cluster...</span>
  </div>

<div class="overlay" id="overlay" onclick="overlayClick(event)">
  <div class="modal">
    <div class="modal-header">
      <div class="modal-title">Upload Files & Folders</div>
    </div>
    <div class="modal-body">
      <div class="tabs">
        <button class="tab active" onclick="switchTab('files', this)">Files</button>
        <button class="tab" onclick="switchTab('folder', this)">Folder</button>
      </div>

      <div class="panel active" id="panel-files">
        <div class="drop-zone" id="dz-files"
             onclick="document.getElementById('fi-files').click()"
             ondragover="dzOver(event,this)" ondragleave="dzLeave(this)" ondrop="dzDropFiles(event)">
          <div class="drop-icon">⤒</div>
          Drop raw files here
          <div class="drop-hint">Multiple selections supported</div>
        </div>
        <input type="file" id="fi-files" multiple onchange="queueFiles(this.files)" style="display:none">
      </div>

      <div class="panel" id="panel-folder">
        <label class="field-label">Target Directory Name</label>
        <input class="field-input" type="text" id="vault-folder-name" placeholder="Leave blank to preserve local naming">
        <div class="drop-zone" id="dz-folder"
             onclick="document.getElementById('fi-folder').click()"
             ondragover="dzOver(event,this)" ondragleave="dzLeave(this)" ondrop="dzDropFolder(event)">
          <div class="drop-icon">📁</div>
          Select directory
          <div class="drop-hint">Preserves entire parent tree recursively</div>
        </div>
        <input type="file" id="fi-folder" webkitdirectory multiple onchange="queueFolderFiles(this.files)" style="display:none">
      </div>

      <div class="queue" id="queue"></div>

      <div class="modal-actions">
        <button class="btn btn-ghost" onclick="closeUpload()">abort</button>
        <button class="btn btn-primary" id="start-btn" onclick="startUpload()" style="display:none">execute pipeline</button>
      </div>
    </div>
  </div>
</div>

<div class="dialog-backdrop" id="dialogBackdrop" onclick="if (event.target === this) closeDialog()">
  <div class="dialog-box" role="dialog" aria-modal="true" aria-labelledby="dialogTitle">
    <div class="dialog-header"><div class="dialog-title" id="dialogTitle">Confirm</div></div>
    <div class="dialog-body">
      <div class="dialog-message" id="dialogMessage"></div>
      <input class="dialog-input" id="dialogInput" type="text" style="display:none" />
    </div>
    <div class="dialog-actions">
      <button class="btn btn-secondary" onclick="closeDialog()">Cancel</button>
      <button class="btn btn-danger" id="dialogConfirmBtn">Confirm</button>
    </div>
  </div>
</div>

<script>
let allFiles = [], allFolders = [], queue = [], uploading = false;
let currentPath = '';

function extClass(name) {
  return 'ext-' + (name.split('.').pop() || 'file').toLowerCase();
}
function getFileIcon(name) {
  const ext = name.split('.').pop()?.toLowerCase() || 'file';
  const svgMap = {
    'pdf': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="pdfGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ff6b6b;stop-opacity:1" /><stop offset="100%" style="stop-color:#ff5252;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#pdfGrad)"/><text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" font-size="8" font-weight="700" fill="white">PDF</text></svg>',
    'txt': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="txtGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#txtGrad)"/><line x1="7" y1="10" x2="17" y2="10" stroke="white" stroke-width="1"/><line x1="7" y1="13" x2="17" y2="13" stroke="white" stroke-width="1"/><line x1="7" y1="16" x2="14" y2="16" stroke="white" stroke-width="1"/></svg>',
    'md': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="mdGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#mdGrad)"/><path d="M8 13l2 2 4-4" stroke="white" stroke-width="1.5" fill="none" stroke-linecap="round"/></svg>',
    'png': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="imgGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#da77f2;stop-opacity:1" /><stop offset="100%" style="stop-color:#c858e8;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#imgGrad)"/><circle cx="8" cy="10" r="1.5" fill="white"/><path d="M21 18l-5-5-7 7" stroke="white" stroke-width="1.5" fill="none"/></svg>',
    'jpg': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="jpgGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#da77f2;stop-opacity:1" /><stop offset="100%" style="stop-color:#c858e8;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#jpgGrad)"/><circle cx="8" cy="10" r="1.5" fill="white"/><path d="M21 18l-5-5-7 7" stroke="white" stroke-width="1.5" fill="none"/></svg>',
    'jpeg': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="jpegGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#da77f2;stop-opacity:1" /><stop offset="100%" style="stop-color:#c858e8;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#jpegGrad)"/><circle cx="8" cy="10" r="1.5" fill="white"/><path d="M21 18l-5-5-7 7" stroke="white" stroke-width="1.5" fill="none"/></svg>',
    'gif': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="gifGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#da77f2;stop-opacity:1" /><stop offset="100%" style="stop-color:#c858e8;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#gifGrad)"/><circle cx="8" cy="10" r="1.5" fill="white"/><path d="M21 18l-5-5-7 7" stroke="white" stroke-width="1.5" fill="none"/></svg>',
    'svg': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="svgGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#da77f2;stop-opacity:1" /><stop offset="100%" style="stop-color:#c858e8;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#svgGrad)"/><circle cx="8" cy="10" r="1.5" fill="white"/><path d="M21 18l-5-5-7 7" stroke="white" stroke-width="1.5" fill="none"/></svg>',
    'json': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="jsonGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ffd43b;stop-opacity:1" /><stop offset="100%" style="stop-color:#ffb81c;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#jsonGrad)"/><text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" font-size="8" font-weight="700" fill="white">{}</text></svg>',
    'zip': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="zipGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#51cf66;stop-opacity:1" /><stop offset="100%" style="stop-color:#37b24d;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#zipGrad)"/><rect x="8" y="9" width="8" height="10" fill="none" stroke="white" stroke-width="1.5" rx="1"/><line x1="10" y1="11" x2="10" y2="17" stroke="white" stroke-width="1"/><line x1="12" y1="11" x2="12" y2="17" stroke="white" stroke-width="1"/><line x1="14" y1="11" x2="14" y2="17" stroke="white" stroke-width="1"/></svg>',
    'tar': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="tarGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#51cf66;stop-opacity:1" /><stop offset="100%" style="stop-color:#37b24d;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#tarGrad)"/><rect x="8" y="9" width="8" height="10" fill="none" stroke="white" stroke-width="1.5" rx="1"/><line x1="10" y1="11" x2="10" y2="17" stroke="white" stroke-width="1"/><line x1="12" y1="11" x2="12" y2="17" stroke="white" stroke-width="1"/><line x1="14" y1="11" x2="14" y2="17" stroke="white" stroke-width="1"/></svg>',
    'csv': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="csvGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ffd43b;stop-opacity:1" /><stop offset="100%" style="stop-color:#ffb81c;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#csvGrad)"/><line x1="8" y1="10" x2="16" y2="10" stroke="white" stroke-width="1"/><line x1="8" y1="13" x2="16" y2="13" stroke="white" stroke-width="1"/><line x1="8" y1="16" x2="13" y2="16" stroke="white" stroke-width="1"/></svg>',
    'xlsx': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="xlsxGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#51cf66;stop-opacity:1" /><stop offset="100%" style="stop-color:#37b24d;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#xlsxGrad)"/><rect x="7" y="10" width="10" height="8" fill="none" stroke="white" stroke-width="1"/><line x1="10" y1="10" x2="10" y2="18" stroke="white" stroke-width="0.5"/><line x1="13" y1="10" x2="13" y2="18" stroke="white" stroke-width="0.5"/><line x1="7" y1="13" x2="17" y2="13" stroke="white" stroke-width="0.5"/></svg>',
    'xls': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="xlsGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#51cf66;stop-opacity:1" /><stop offset="100%" style="stop-color:#37b24d;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#xlsGrad)"/><rect x="7" y="10" width="10" height="8" fill="none" stroke="white" stroke-width="1"/><line x1="10" y1="10" x2="10" y2="18" stroke="white" stroke-width="0.5"/><line x1="13" y1="10" x2="13" y2="18" stroke="white" stroke-width="0.5"/><line x1="7" y1="13" x2="17" y2="13" stroke="white" stroke-width="0.5"/></svg>',
    'ppt': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="pptGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ff8c42;stop-opacity:1" /><stop offset="100%" style="stop-color:#ff6b35;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#pptGrad)"/><rect x="8" y="11" width="8" height="6" fill="none" stroke="white" stroke-width="1.5" rx="0.5"/></svg>',
    'pptx': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="pptxGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ff8c42;stop-opacity:1" /><stop offset="100%" style="stop-color:#ff6b35;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#pptxGrad)"/><rect x="8" y="11" width="8" height="6" fill="none" stroke="white" stroke-width="1.5" rx="0.5"/></svg>',
    'doc': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="docGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#docGrad)"/><line x1="8" y1="10" x2="16" y2="10" stroke="white" stroke-width="1"/><line x1="8" y1="13" x2="16" y2="13" stroke="white" stroke-width="1"/><line x1="8" y1="16" x2="14" y2="16" stroke="white" stroke-width="1"/></svg>',
    'docx': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="docxGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#docxGrad)"/><line x1="8" y1="10" x2="16" y2="10" stroke="white" stroke-width="1"/><line x1="8" y1="13" x2="16" y2="13" stroke="white" stroke-width="1"/><line x1="8" y1="16" x2="14" y2="16" stroke="white" stroke-width="1"/></svg>',
    'mp4': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="mp4Grad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ff6b6b;stop-opacity:1" /><stop offset="100%" style="stop-color:#ff5252;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#mp4Grad)"/><polygon points="9,11 9,17 15,14" fill="white"/></svg>',
    'mp3': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="mp3Grad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#a78bfa;stop-opacity:1" /><stop offset="100%" style="stop-color:#9370db;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#mp3Grad)"/><path d="M12 10c1.66 0 3 1.34 3 3s-1.34 3-3 3-3-1.34-3-3 1.34-3 3-3z" fill="white"/></svg>',
    'wav': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="wavGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#a78bfa;stop-opacity:1" /><stop offset="100%" style="stop-color:#9370db;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#wavGrad)"/><path d="M8 14l2-4 2 6 2-4 2 4" stroke="white" stroke-width="1.5" fill="none" stroke-linecap="round"/></svg>',
    'html': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="htmlGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ff8c42;stop-opacity:1" /><stop offset="100%" style="stop-color:#ff6b35;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#htmlGrad)"/><text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" font-size="7" font-weight="700" fill="white">&lt;&gt;</text></svg>',
    'css': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="cssGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#cssGrad)"/><path d="M8 12h8M8 15h5" stroke="white" stroke-width="1" stroke-linecap="round"/></svg>',
    'js': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="jsGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#ffd43b;stop-opacity:1" /><stop offset="100%" style="stop-color:#ffb81c;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#jsGrad)"/><text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" font-size="7" font-weight="700" fill="white">JS</text></svg>',
    'ts': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="tsGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#tsGrad)"/><text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" font-size="7" font-weight="700" fill="white">TS</text></svg>',
    'py': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="pyGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#4da6ff;stop-opacity:1" /><stop offset="100%" style="stop-color:#0080ff;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#pyGrad)"/><path d="M12 10c1.1 0 2 .9 2 2s-.9 2-2 2-2-.9-2-2 .9-2 2-2z" fill="white"/></svg>',
    'sql': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="sqlGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#51cf66;stop-opacity:1" /><stop offset="100%" style="stop-color:#37b24d;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#sqlGrad)"/><path d="M12 9c2.2 0 4 1 4 2.2v3.6c0 1.2-1.8 2.2-4 2.2s-4-1-4-2.2v-3.6C8 10 9.8 9 12 9z" fill="none" stroke="white" stroke-width="0.8"/></svg>',
    'sh': '<svg viewBox="0 0 24 24" fill="currentColor"><defs><linearGradient id="shGrad" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" style="stop-color:#e0e0e0;stop-opacity:1" /><stop offset="100%" style="stop-color:#c0c0c0;stop-opacity:1" /></linearGradient></defs><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="url(#shGrad)"/><path d="M8 14l2-2 2 2M10 12v4" stroke="white" stroke-width="1.2" fill="none" stroke-linecap="round"/></svg>',
  };
  return svgMap[ext] || '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V7l-5-4z" fill="#999"/></svg>';
}
function fmtSize(b) {
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
  return (b / 1048576).toFixed(1) + ' MB';
}
function fmtDate(iso) {
  const d = new Date(iso);
  return d.toLocaleDateString('en-CA') + ' ' + d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
}
function esc(s) { return s.replace(/\\/g, '\\\\').replace(/'/g, "\\'"); }

function renderBreadcrumb() {
  const parts = currentPath ? currentPath.split('/') : [];
  let html = `<button class="bc-root" onclick="navigateTo('')">vault</button>`;
  parts.forEach((p, i) => {
    const path = parts.slice(0, i + 1).join('/');
    html += `<span class="bc-sep">/</span><button class="bc-btn" onclick="navigateTo('${esc(path)}')">${p}</button>`;
  });
  document.getElementById('breadcrumb').innerHTML = html;
}

function navigateTo(path) {
  currentPath = path;
  renderBreadcrumb();
  loadItems();
}


function renderItems(files, folders) {
  const tbody = document.getElementById('list');

  if (!files.length && !folders.length) {
    tbody.innerHTML = `<tr class="state-row"><td colspan="5">
      <div class="state-label">Directory is empty</div>
      <div class="state-hint">Please add some files now or this directory will be deleted automatically.</div>
    </td></tr>`;
    return;
  }

  let html = '';

  folders.forEach(name => {
    const fullPath = currentPath ? currentPath + '/' + name : name;
    html += `<tr onclick="navigateTo('${esc(fullPath)}')">
      <td><div class="file-cell">
        <div class="ficon folder">
          <svg viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.7">
            <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>
          </svg>
        </div>
        <span class="fname">${name}</span>
      </div></td>
      <td class="meta">—</td>
      <td class="meta">DIR</td>
      <td class="meta">—</td>
      <td class="del-btn-cell"><button class="del-btn" onclick="deleteFolder('${esc(fullPath)}',event)" title="Purge">✕</button></td>
    </tr>`;
  });

  files.forEach(f => {

    const p = esc(f.path);
    html += `<tr onclick="openFile('${p}',this)">
      <td><div class="file-cell">
        <div class="ficon ${extClass(f.name)}">${getFileIcon(f.name)}</div>
        <span class="fname">${f.name}${f.cached ? '<span class="cached-badge">cached</span>' : ''}</span>
      </div></td>
      <td class="meta">${fmtSize(f.size)}</td>
      <td class="meta">${f.chunks}</td>
      <td class="meta">${fmtDate(f.uploaded)}</td>
      <td class="del-btn-cell"><button class="del-btn" onclick="deleteFile('${p}',event)" title="Purge">✕</button></td>
    </tr>`;
  });

  tbody.innerHTML = html;
}

function filterItems() {
  const q = document.getElementById('search').value.toLowerCase();
  renderItems(
    allFiles.filter(f => f.name.toLowerCase().includes(q)),
    allFolders.filter(f => f.toLowerCase().includes(q))
  );
}

async function loadItems() {
  try {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    
    const res = await fetch('/api/files?path=' + encodeURIComponent(currentPath), { signal: controller.signal });
    clearTimeout(timeout);
    
    if (!res.ok) throw new Error();
    const data = await res.json();
    allFiles   = data.files   || [];
    allFolders = data.folders || [];
    const cached = allFiles.filter(f => f.cached).length;

    document.getElementById('status').textContent =
      'STATUS: nominal  |  objects: ' + allFiles.length +
      (allFolders.length ? '  |  trees: ' + allFolders.length : '') +
      (cached ? '  |  cached: ' + cached : '');

    const dot = document.getElementById('dot');
    dot.style.background = 'var(--accent)';
    dot.style.boxShadow  = '0 0 6px var(--accent)';
    dot.classList.remove('offline');

    document.getElementById('header-counts').innerHTML =
      `<span style="font-size:11px;color:var(--muted)">${allFolders.length} dirs &nbsp;·&nbsp; ${allFiles.length} files</span>`;

    filterItems();
  } catch (e) {
    const errorMsg = e.name === 'AbortError' ? 'STATUS: request timeout' : 'STATUS: cluster connection failure';
    document.getElementById('status').textContent = errorMsg;
    const dot = document.getElementById('dot');
    dot.classList.add('offline');
  }
}

function openFile(path, row) {
  const el = row.querySelector('.fname'), orig = el.innerHTML;
  el.innerHTML = orig + ' <span class="spin"></span>';
  window.open('/api/file/' + encodeURIComponent(path), '_blank');
  setTimeout(() => { el.innerHTML = orig; }, 4000);
}

async function deleteFile(path, e) {
  e.stopPropagation();
  const name = path.split('/').pop();
  showConfirm('Purge mapping for: "' + name + '"?', async () => {
    const res = await fetch('/api/delete/' + encodeURIComponent(path), { method: 'DELETE' });
    if (res.ok) loadItems(); else showAlert('Purge failed: command dropped.');
  });
}

async function deleteFolder(path, e) {
  e.stopPropagation();
  const name = path.split('/').pop();
  showConfirm('Recursively wipe tree "' + name + '" and all nested nodes?', async () => {
    const res = await fetch('/api/folder/' + encodeURIComponent(path), { method: 'DELETE' });
    if (res.ok) loadItems(); else showAlert('Purge failed: command dropped.');
  });
}

function newFolder() {
  showPrompt('Directory name:', name => {
    if (!name || !name.trim()) return;
    const clean = name.trim().replace(/[/\\]/g, '-');
    navigateTo(currentPath ? currentPath + '/' + clean : clean);
  });
}

async function clearCache() {
  showConfirm('Clear the cache layers now?', async () => {
    document.getElementById('status').textContent = 'purging cache layers...';
    await fetch('/api/cache/clear', { method: 'DELETE' });
    loadItems();
  });
}

function openUpload()  { document.getElementById('overlay').classList.add('open'); }
function closeUpload() {
  if (uploading) return;
  document.getElementById('overlay').classList.remove('open');
  queue = [];
  document.getElementById('queue').innerHTML = '';
  document.getElementById('start-btn').style.display = 'none';
  document.getElementById('fi-files').value  = '';
  document.getElementById('fi-folder').value = '';
  document.getElementById('vault-folder-name').value = '';
}

function showDialog(title, message, withInput = false, confirmText = 'Confirm', callback = null) {
  const backdrop = document.getElementById('dialogBackdrop');
  const dialogTitle = document.getElementById('dialogTitle');
  const dialogMessage = document.getElementById('dialogMessage');
  const dialogInput = document.getElementById('dialogInput');
  const confirmBtn = document.getElementById('dialogConfirmBtn');
  dialogTitle.textContent = title;
  dialogMessage.textContent = message;
  dialogInput.style.display = withInput ? 'block' : 'none';
  dialogInput.value = '';
  confirmBtn.textContent = confirmText;
  confirmBtn.onclick = async () => {
    const value = withInput ? dialogInput.value.trim() : null;
    closeDialog();
    if (callback) await callback(value);
  };
  backdrop.classList.add('open');
  if (withInput) dialogInput.focus();
}

function closeDialog() {
  const backdrop = document.getElementById('dialogBackdrop');
  backdrop.classList.remove('open');
}

function showConfirm(message, callback) {
  showDialog('Confirm', message, false, 'Confirm', callback);
}

function showPrompt(message, callback) {
  showDialog('New Folder', message, true, 'Create', value => {
    if (!value || !value.trim()) return;
    callback(value);
  });
}

function showAlert(message) {
  showDialog('Notice', message, false, 'OK', async () => {});
}

function overlayClick(e) { if (e.target === e.currentTarget) closeUpload(); }

function switchTab(tab, el) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('panel-' + tab).classList.add('active');
}

function dzOver(e, el)   { e.preventDefault(); el.classList.add('drag'); }
function dzLeave(el)     { el.classList.remove('drag'); }
function dzDropFiles(e)  { e.preventDefault(); dzLeave(document.getElementById('dz-files'));  queueFiles(e.dataTransfer.files); }
function dzDropFolder(e) { e.preventDefault(); dzLeave(document.getElementById('dz-folder')); queueFolderFiles(e.dataTransfer.files); }

function queueFiles(files) {
  for (const f of files) {
    const key = 'file:' + f.name;
    if (!queue.find(q => q.key === key)) queue.push({ key, file: f, uploadPath: null });
  }
  renderQueue();
  document.getElementById('start-btn').style.display = queue.length ? '' : 'none';
}

function queueFolderFiles(files) {
  for (const f of files) {
    const key = 'folder:' + f.webkitRelativePath;
    if (!queue.find(q => q.key === key)) queue.push({ key, file: f, webkitRelativePath: f.webkitRelativePath });
  }
  renderQueue();
  document.getElementById('start-btn').style.display = queue.length ? '' : 'none';
}

function renderQueue() {
  document.getElementById('queue').innerHTML = queue.map(item => {
    const status = item.status || 'pending';
    const statusHtml =
      status === 'uploading' ? '<span class="spin"></span>' :
      status === 'done'      ? '✓ ready' :
      status === 'error'     ? '✕ drop' :
      fmtSize(item.file.size);
    const pathHint = item.webkitRelativePath
      ? `<span class="qi-path" title="${item.webkitRelativePath}">${item.webkitRelativePath}</span>`
      : '';
    return `<div class="qi">
      <div style="flex:1;overflow:hidden">
        <div class="qi-name">${item.file.name}</div>
        ${pathHint}
      </div>
      <span class="qi-status ${status}">${statusHtml}</span>
    </div>`;
  }).join('');
}

async function startUpload() {
  if (uploading) return;
  uploading = true;
  document.getElementById('start-btn').style.display = 'none';
  const vaultFolderName = document.getElementById('vault-folder-name').value.trim();

  for (const item of queue) {
    if (item.status === 'done') continue;
    item.status = 'uploading';
    renderQueue();

    const fd = new FormData();
    fd.append('file', item.file);
    let uploadFolder;

    if (item.webkitRelativePath) {
      const parts      = item.webkitRelativePath.split('/');
      const topFolder  = vaultFolderName || parts[0];
      const subParts   = parts.slice(1, -1);
      const parentPath = (subParts.length > 0 ? [topFolder, ...subParts] : [topFolder]).join('/');
      uploadFolder = currentPath ? currentPath + '/' + parentPath : parentPath;
    } else {
      uploadFolder = currentPath;
    }

    fd.append('folder', uploadFolder);

    try {
      const res = await fetch('/api/upload', { method: 'POST', body: fd });
      item.status = res.ok ? 'done' : 'error';
    } catch {
      item.status = 'error';
    }
    renderQueue();
  }

  uploading = false;
  loadItems();
  setTimeout(closeUpload, 1200);
}

renderBreadcrumb();
loadItems();
setInterval(loadItems, 12000);
</script>
</body>
</html>"""

if __name__ == "__main__":
    print("IGFS server → http://localhost:5000")
    import logging
    log = logging.getLogger('werkzeug')
    app.run(host="127.0.0.1", port=5000, debug=False)