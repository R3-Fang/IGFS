"""
ig_errors.py — Centralised Instagram error handling for IGFS

Covers:
  - Session expiry / login required
  - Challenge / captcha (anti-spam)
  - Rate limiting / throttling
  - Network errors
  - Generic fallbacks

Both watcher.py and server.py import from here.
"""

import getpass
import json
import logging
import time
import webbrowser
from pathlib import Path

from instagrapi import Client
from instagrapi.exceptions import (
    BadCredentials,
    CaptchaChallengeRequired,
    ChallengeRequired,
    ChallengeSelfieCaptcha,
    ClientConnectionError,
    ClientIncompleteReadError,
    ClientLoginRequired,
    ClientRequestTimeout,
    ClientThrottledError,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
    RecaptchaChallengeForm,
    ReloginAttemptExceeded,
    SentryBlock,
    TwoFactorRequired,
)

log = logging.getLogger(__name__)

CREDENTIALS_FILE = Path(".session.json")
CLIENT_SETTINGS  = Path(".insta_session.json")

# ── Credential helpers ────────────────────────────────────────────────────────

def load_credentials() -> tuple[str, str]:
    """Load session_id and password from .session.json."""
    if not CREDENTIALS_FILE.exists():
        return "", ""
    try:
        data = json.loads(CREDENTIALS_FILE.read_text())
        return data.get("session_id", ""), data.get("password", "")
    except Exception:
        return "", ""


def save_credentials(session_id: str, password: str):
    CREDENTIALS_FILE.write_text(
        json.dumps({"session_id": session_id, "password": password}, indent=2)
    )


def prompt_new_session(password: str) -> tuple[str, str]:
    """Ask user for a fresh session ID. Returns (new_session_id, password)."""
    print("\n" + "─" * 60)
    print("  Instagram session expired or invalid.")
    print("  To get a new session ID:")
    print("  1. Open Instagram in Chrome and log in")
    print("  2. Press F12 → Application → Cookies → instagram.com")
    print("  3. Copy the value of 'sessionid'")
    print("─" * 60)
    new_id = input("  Paste new session ID: ").strip()
    if not password:
        password = getpass.getpass("  Encryption password: ")
    save_credentials(new_id, password)
    return new_id, password


def prompt_challenge(cl: Client, error: Exception) -> bool:
    """
    Handle Instagram challenge (captcha, selfie, suspicious login).
    Opens Instagram in browser and waits for user to resolve it.
    Returns True if user confirms resolution, False to abort.
    """
    print("\n" + "─" * 60)
    print("  ⚠  Instagram requires manual verification.")
    print()

    if isinstance(error, (CaptchaChallengeRequired, RecaptchaChallengeForm)):
        print("  Instagram has flagged this as suspicious activity.")
        print("  You need to complete a CAPTCHA.")
    elif isinstance(error, ChallengeSelfieCaptcha):
        print("  Instagram is asking for a selfie verification.")
    elif isinstance(error, SentryBlock):
        print("  Your account has been temporarily blocked by Instagram.")
        print("  This usually clears within a few hours.")
    elif isinstance(error, TwoFactorRequired):
        print("  Two-factor authentication is required.")
    else:
        print(f"  Challenge type: {type(error).__name__}")

    print()
    print("  Opening Instagram in your browser...")
    print("  Complete any verification Instagram shows you, then come back here.")
    print("─" * 60)

    webbrowser.open("https://www.instagram.com/challenge/")

    answer = input("\n  Press Enter once you've resolved it (or type 'skip' to abort): ").strip().lower()
    return answer != "skip"


# ── Client factory with error recovery ───────────────────────────────────────

def make_client(session_id: str, password: str) -> Client:
    """
    Create and return an authenticated Instagram client.
    Handles expired sessions and challenges automatically.
    """
    cl = Client()

    # Try loading saved instagrapi session first (device fingerprint etc.)
    if CLIENT_SETTINGS.exists():
        try:
            cl.load_settings(CLIENT_SETTINGS)
            log.info("Loaded saved instagrapi session.")
        except Exception:
            cl = Client()

    # Attempt login
    for attempt in range(3):
        try:
            cl.login_by_sessionid(session_id)
            cl.dump_settings(CLIENT_SETTINGS)
            log.info(f"Logged in as: {cl.username}")
            return cl

        except (LoginRequired, ClientLoginRequired, BadCredentials, ReloginAttemptExceeded):
            log.warning("Session expired or invalid.")
            session_id, password = prompt_new_session(password)
            cl = Client()

        except (ChallengeRequired, CaptchaChallengeRequired,
                RecaptchaChallengeForm, ChallengeSelfieCaptcha):
            e = Exception("Challenge required during login")
            resolved = prompt_challenge(cl, e)
            if not resolved:
                raise RuntimeError("Login aborted by user.")
            # After resolving, try again with fresh session ID
            session_id, password = prompt_new_session(password)
            cl = Client()

        except TwoFactorRequired:
            print("\n  Two-factor authentication required.")
            print("  Please disable 2FA temporarily or use a session ID from")
            print("  a browser that already has 2FA verified.")
            raise

        except (ClientConnectionError, ClientIncompleteReadError, ClientRequestTimeout) as e:
            if attempt < 2:
                log.warning(f"Network error during login: {e}. Retrying in 5s...")
                time.sleep(5)
            else:
                raise RuntimeError(f"Network error after 3 attempts: {e}")

    raise RuntimeError("Could not log in after 3 attempts.")


# ── Per-request error handler ─────────────────────────────────────────────────

class IGErrorHandler:
    """
    Wraps upload/download calls with full error recovery.

    Usage:
        handler = IGErrorHandler(cl, session_id, password)
        result  = handler.call(cl.photo_upload, chunk, caption=caption)
    """

    def __init__(self, cl: Client, session_id: str, password: str,
                 max_retries: int = 3, base_backoff: int = 60):
        self.cl          = cl
        self.session_id  = session_id
        self.password    = password
        self.max_retries = max_retries
        self.base_backoff = base_backoff

    def call(self, fn, *args, **kwargs):
        """
        Call fn(*args, **kwargs) with full retry + error recovery.
        Returns the result or raises after exhausting retries.
        """
        for attempt in range(self.max_retries):
            try:
                return fn(*args, **kwargs)

            # ── Rate limiting ──────────────────────────────────────────────
            except (RateLimitError, ClientThrottledError, PleaseWaitFewMinutes) as e:
                wait = self.base_backoff * (2 ** attempt)
                log.warning(f"Rate limited ({type(e).__name__}). Waiting {wait}s...")
                time.sleep(wait)

            # ── Session expired ────────────────────────────────────────────
            except (LoginRequired, ClientLoginRequired, BadCredentials) as e:
                log.warning(f"Session expired: {e}")
                if attempt < self.max_retries - 1:
                    self.session_id, self.password = prompt_new_session(self.password)
                    self.cl = make_client(self.session_id, self.password)
                else:
                    raise

            # ── Challenge / captcha ────────────────────────────────────────
            except (ChallengeRequired, CaptchaChallengeRequired,
                    RecaptchaChallengeForm, ChallengeSelfieCaptcha, SentryBlock) as e:
                log.warning(f"Instagram challenge: {type(e).__name__}")
                resolved = prompt_challenge(self.cl, e)
                if not resolved:
                    raise RuntimeError("Aborted by user during challenge.")
                # After resolving, refresh session
                self.session_id, self.password = prompt_new_session(self.password)
                self.cl = make_client(self.session_id, self.password)

            # ── Network errors ─────────────────────────────────────────────
            except (ClientConnectionError, ClientIncompleteReadError,
                    ClientRequestTimeout) as e:
                wait = min(30 * (attempt + 1), 120)
                log.warning(f"Network error: {e}. Retrying in {wait}s...")
                time.sleep(wait)

            # ── Unknown / unrecoverable ────────────────────────────────────
            except Exception as e:
                log.error(f"Unexpected error ({type(e).__name__}): {e}")
                if attempt < self.max_retries - 1:
                    time.sleep(10)
                else:
                    raise

        raise RuntimeError(f"Failed after {self.max_retries} attempts.")