"""
watcher.py — Folder watcher + periodic change detector for IGFS

Behaviours:
  1. On start: upload any file in watch/ not yet in index
  2. On new file dropped: upload immediately
  3. Every 30 min: hash-check all tracked files still in watch/;
     if changed → delete old posts → re-upload → update index
  4. Files are NEVER deleted from watch/ (backup mode)
"""

import hashlib
import json
import time
import shutil
import logging
import tempfile
import threading
from pathlib import Path

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from codec import encode
from igcrypto import encrypt
from ig_errors import (
    IGErrorHandler,
    load_credentials,
    make_client,
    prompt_new_session,
)

# ── Paths ─────────────────────────────────────────────────────────────────────
WATCH_DIR    = Path("/home/albus/Documents/ObsidianVault/Cyber Security/1. Journey")
STAGING_DIR  = Path(".staging")
INDEX_FILE   = Path("index.json")
INDEX_BACKUP = Path("index.backup.json")

# ── Tuning ────────────────────────────────────────────────────────────────────
DELAY_BETWEEN_CHUNKS = 45
DELAY_BETWEEN_FILES  = 90
SYNC_INTERVAL        = 30 * 60

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ── Index ─────────────────────────────────────────────────────────────────────
def load_index() -> dict:
    if INDEX_FILE.exists():
        return json.loads(INDEX_FILE.read_text())
    return {}


def save_index(index: dict):
    INDEX_BACKUP.write_text(json.dumps(index, indent=2))
    INDEX_FILE.write_text(json.dumps(index, indent=2))


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── Core upload ───────────────────────────────────────────────────────────────
def upload_file(filepath: Path, rel_path: str, ig: IGErrorHandler, password: str) -> dict | None:
    name = filepath.name
    log.info(f"[{rel_path}] Uploading...")

    staging = Path(tempfile.mkdtemp(dir=STAGING_DIR))
    try:
        raw     = filepath.read_bytes()
        tmp_enc = staging / f"{filepath.stem}.enc"
        tmp_enc.write_bytes(encrypt(raw, password))
        log.info(f"[{rel_path}] Encrypted ({len(raw):,} → {tmp_enc.stat().st_size:,} bytes)")

        chunks = encode(tmp_enc, staging / "chunks")
        log.info(f"[{rel_path}] Encoded → {len(chunks)} chunk(s)")

        post_ids = []
        for i, chunk in enumerate(chunks):
            caption = json.dumps({"igfs": 1, "n": name, "i": i, "t": len(chunks)})
            try:
                media = ig.call(ig.cl.photo_upload, chunk, caption=caption)
                post_ids.append(str(media.pk))
                ig.cl.dump_settings(Path(".insta_session.json"))
                log.info(f"[{rel_path}] Chunk {i+1}/{len(chunks)} → post {media.pk}")
            except Exception as e:
                log.error(f"[{rel_path}] Chunk {i+1} permanently failed: {e}. Cleaning up...")
                for pid in post_ids:
                    try: ig.cl.media_delete(pid)
                    except Exception: pass
                return None

            if i < len(chunks) - 1:
                time.sleep(DELAY_BETWEEN_CHUNKS)

        return {
            "name":     name,
            "path":     rel_path,
            "size":     len(raw),
            "chunks":   len(chunks),
            "post_ids": post_ids,
            "hash":     file_hash(filepath),
            "uploaded": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    except Exception as e:
        log.error(f"[{name}] Pipeline error: {e}")
        return None
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def delete_posts(post_ids: list[str], ig: IGErrorHandler):
    for pid in post_ids:
        try:
            ig.call(ig.cl.media_delete, pid)
        except Exception as e:
            log.warning(f"Could not delete post {pid}: {e}")


# ── Watcher ───────────────────────────────────────────────────────────────────
class UploadHandler(FileSystemEventHandler):
    def __init__(self, session_id: str, password: str):
        self.password = password
        self.session_id = session_id
        cl = make_client(session_id, password)
        self.ig    = IGErrorHandler(cl, session_id, password)
        self.index = load_index()
        self._lock = threading.Lock()
        log.info(f"Logged in as : {self.ig.cl.username}")
        log.info(f"Watching     : {WATCH_DIR.resolve()}")
        log.info(f"Tracked files: {len(self.index)}")

    def _do_upload(self, path: Path):
        rel_path = str(path.relative_to(WATCH_DIR)).replace("\\", "/")
        with self._lock:
            if rel_path in self.index:
                return
            entry = upload_file(path, rel_path, self.ig, self.password)
            if entry:
                self.index[rel_path] = entry
                save_index(self.index)
                log.info(f"[{rel_path}] ✅ Done.")
                time.sleep(DELAY_BETWEEN_FILES)
            else:
                log.error(f"[{rel_path}] ❌ Upload failed. Will retry on next sync.")

    def on_created(self, event):
        if event.is_directory:
            return
        path = Path(event.src_path)
        if path.name.startswith(".") or path.suffix in (".tmp", ".part"):
            return
        time.sleep(2)
        if not path.exists():
            return
        threading.Thread(target=self._do_upload, args=(path,), daemon=True).start()

    def sync_changed_files(self):
        with self._lock:
            index   = load_index()
            changed = []
            for rel_path, entry in index.items():
                path = WATCH_DIR / rel_path
                if not path.exists():
                    continue
                if file_hash(path) != entry.get("hash"):
                    changed.append((rel_path, path, entry))

        if not changed:
            log.info("[sync] No changes detected.")
            return

        log.info(f"[sync] {len(changed)} file(s) changed — re-uploading...")
        for rel_path, path, old_entry in changed:
            new_entry = upload_file(path, rel_path, self.ig, self.password)
            if new_entry:
                delete_posts(old_entry["post_ids"], self.ig)
                cache_file = Path(".cache") / rel_path
                cache_file.unlink(missing_ok=True)
                with self._lock:
                    index = load_index()
                    index[rel_path] = new_entry
                    save_index(index)
                    self.index = index
                log.info(f"[sync] ✅ {rel_path} updated.")
                time.sleep(DELAY_BETWEEN_FILES)

    def initial_sync(self):
        index   = load_index()
        pending = []
        for p in WATCH_DIR.rglob("*"):
            if p.is_file() and not any(part.startswith(".") for part in p.parts):
                rel_path = str(p.relative_to(WATCH_DIR)).replace("\\", "/")
                if rel_path not in index:
                    pending.append(p)
        if not pending:
            log.info("[init] All files already tracked.")
            return
        log.info(f"[init] {len(pending)} new file(s) to upload...")
        for path in pending:
            self._do_upload(path)


def sync_loop(handler: UploadHandler):
    while True:
        time.sleep(SYNC_INTERVAL)
        log.info("[sync] Running 30-minute hash check...")
        try:
            handler.sync_changed_files()
        except Exception as e:
            log.error(f"[sync] Error: {e}")


def main():
    WATCH_DIR.mkdir(exist_ok=True)
    STAGING_DIR.mkdir(exist_ok=True)

    session_id, password = load_credentials()
    if not session_id:
        session_id, password = prompt_new_session(password)

    handler = UploadHandler(session_id, password)

    handler.initial_sync()

    t = threading.Thread(target=sync_loop, args=(handler,), daemon=True)
    t.start()
    log.info(f"[sync] Hash check every {SYNC_INTERVAL//60} min.")

    observer = Observer()
    observer.schedule(handler, str(WATCH_DIR), recursive=True)
    observer.start()
    log.info("Watcher running. Press Ctrl+C to stop.")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
        log.info("Watcher stopped.")
    observer.join()


if __name__ == "__main__":
    main()