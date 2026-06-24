
# IGFS — Instagram File System

IGFS turns your Instagram account into a private encrypted cloud drive. You upload any PDFs, notes, scripts, zip files  and they get encrypted on your computer, converted into black-and-white images, and posted to Instagram. Nobody can read them, not even Meta. When you want a file back, you open `http://localhost:5000` in your browser, click the file, and it downloads, decodes, and decrypts automatically.

---

## What You Need

- Python 3.11 or newer
- An Instagram account (a secondary account is recommended)
- Your Instagram `sessionid` cookie (explained in Setup)

Install dependencies:

```bash
pip install flask instagrapi cryptography watchdog
```

---

## Setup

**Step 1: Get your Instagram session ID**

This is how the app logs into Instagram on your behalf without needing your password.

1. Open Chrome and log into Instagram
2. Press `F12` to open DevTools
3. Go to **Application** → **Cookies** → `https://www.instagram.com`
4. Find the cookie named `sessionid` and copy its value

**Step 2:  Run the app**

```bash
python3 server.py
```

The first time you run it, it will ask for:

- Your `sessionid` (paste what you copied above)
- An encryption password (choose anything. This is used to encrypt your files)

Both are saved to `.session.json` so you won't be asked again so you can change them in this file if you want.

**Step 3 — Open the UI**

```
http://localhost:5000
```

That's it. You're ready to upload files.

---

## How to Use

### Uploading files

Click **+ upload** in the top right. You can:

- Drag and drop files onto the upload area
- Click to select files from your computer
- Switch to the **Folder** tab to upload an entire folder with its structure preserved

Files go through this process automatically:

1. Encrypted on your computer using AES-256 (military-grade encryption)
2. Converted into black-and-white PNG images that carry the encrypted data
3. Posted to Instagram
4. Recorded in `index.json` so the app can find them later

### Browsing and downloading

The UI works like Google Drive, you see folders and files, click folders to go inside them, and click files to open or download them. The first time you open a file it fetches it from Instagram (takes a few seconds). After that it opens instantly from local cache.

### Creating folders

Click **+ folder** to create a new folder in the current location. Folders are virtual, they exist as path prefixes, not actual Instagram posts.

### Deleting

Click the **✕** button next to any file or folder. This removes it from the UI and local cache. The Instagram posts stay up (they're just encrypted noise anyway) — this avoids triggering Instagram's rate limits or spam detection.

---

## The Watcher: Automatic Background Sync

The watcher (`watcher.py`) is a background process that monitors a folder on your computer and automatically uploads anything new or changed files to Instagram. It is like a sync client, similar to how Dropbox watches a folder.

**What it does:**

- When you start it, it scans the `watch/` folder and uploads any files not already in Instagram
- While it's running, any new file you drop into `watch/` gets uploaded automatically within a few seconds
- Every 30 minutes it checks if any file in `watch/` has been modified (by comparing file hashes). If a file changed, it re-uploads the new version and updates the index
- Files are **never deleted** from `watch/` — it's a backup tool, not a sync tool
- You can change `watch/` and point is to any other directory you want to backup

**How to use it:**

Drop files into the `watch/` folder and start the watcher:

```bash
python3 watcher.py
```

Or run both the web UI and watcher together:

```bash
python3 start.py
```

**Pointing it at your custom folder:**

If you want to back up a folder other than `watch/`, change this line in `watcher.py`:

```python
WATCH_DIR = Path("watch")
```

to:

```python
WATCH_DIR = Path("<Full path to your desired folder>")
```

The watcher will preserve your full folder structure in the UI.

**Rate limiting:**

Instagram doesn't like rapid automated posting. The watcher waits 45 seconds between chunk uploads and 90 seconds between files. Don't reduce these, it risks getting your account temporarily blocked.

---

## File Structure

```
igfs/
├── server.py          # Web UI and backend API
├── watcher.py         # Folder watcher and auto-sync
├── start.py           # Starts both server and watcher together
├── codec.py           # Converts files to/from B&W PNG images
├── igcrypto.py        # Handles encryption and decryption
├── ig_errors.py       # Handles Instagram login errors, captchas, rate limits
├── index.json         # Maps your files to their Instagram post IDs
├── index.backup.json  # Auto-backup of the index
├── .session.json      # Your credentials (keep this private)
├── .insta_session.json # Instagram device session (auto-managed)
├── .cache/            # Local cache of downloaded files
├── .staging/          # Temporary folder used during uploads
└── watch/             # Drop files here to auto-upload via watcher
```

---

## How the Encryption Works

Your files never leave your computer unencrypted. Here's the exact order of operations:

**Upload:** file → encrypt with your password → encode as B&W PNG → post to Instagram

**Download:** Instagram post → decode PNG → decrypt with your password → file

The encryption uses AES-256-GCM. Without your password, the downloaded image is just random noise. Meta cannot read your files.

---

## Troubleshooting

**"Session expired" or login error** Replace session id in `.session.json` with new session id  and restart. You'll be prompted for a new session ID.

**Instagram shows a captcha or verification** The app will open your browser automatically and wait for you to complete it, then continue.

**File won't open in the UI** Check the terminal for error messages. The most common cause is a session expiry mid-download.

**Upload keeps failing** Instagram may have temporarily rate-limited your account. Wait 30–60 minutes before trying again.

**I lost my `index.json`** Your files are still on Instagram but the app can't find them without the index. Always keep a backup of `index.json` and `.session.json` somewhere safe.

---

## Important Notes

- Use a secondary Instagram account. Repeated automated posting has a small risk of triggering account restrictions.
- Keep `.session.json` private. It contains your session ID and encryption password.
- Keep your encryption password safe. If you lose it, your files cannot be decrypted.
- This project is for personal use and experimentation. It uses Instagram's private API which violates their Terms of Service.

## License

MIT License

Copyright (c) 2026 Hamza Hashim 

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software to use, copy, modify, and distribute it for personal and
educational purposes, subject to the following conditions:

This software is provided "as is", without warranty of any kind. The authors
are not responsible for any account restrictions, data loss, or other consequences
resulting from its use.

**This tool uses Instagram's session id and violates Instagram's Terms of Service.
Use it only on accounts you own. The authors do not encourage or endorse any
unauthorized use of third-party platforms.**