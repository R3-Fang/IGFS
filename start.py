#!/usr/bin/env python3
"""run_all.py — launch the IGFS web server and watcher together."""

import os
import sys
import threading
import time

import server
from watcher import main as watcher_main


def start_watcher() -> None:
    try:
        watcher_main()
    except Exception as e:
        print(f"\n[Watcher] Error: {e}", file=sys.stderr)


if __name__ == "__main__":
    try:
        print("Starting watcher in background thread...")
        watcher_thread = threading.Thread(target=start_watcher, daemon=True)
        watcher_thread.start()

        print("Launching IGFS web server at http://127.0.0.1:5000")
        # Run Flask server
        server.app.run(host="127.0.0.1", port=5000, debug=False)

    except KeyboardInterrupt:
        print("\n[!] Ctrl+C detected. Shutting down IGFS vault cleanly...")
        
        # os._exit(0) forces the entire process and all child threads to terminate 
        # instantly without waiting for Python's thread cleanup to hang.
        try:
            sys.exit(0)
        except SystemExit:
            os._exit(0)