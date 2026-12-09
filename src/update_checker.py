import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib

GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/MinduLabs/klipr/releases/latest"
DOWNLOAD_PAGE_URL = "https://mindulabs.github.io/klipr/#install"

CACHE_DIR = Path.home() / ".cache" / "klipr"
CACHE_FILE = CACHE_DIR / "update_check.json"
CACHE_TTL_SECONDS = 24 * 60 * 60
REQUEST_TIMEOUT_SECONDS = 5

_VERSION_CORE_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")


def is_snap():
    """Return True when running inside a Snap package (snapd handles auto-updates)."""
    return bool(os.environ.get("SNAP"))


def parse_version(version_str):
    """Parse a semantic version string (e.g. 'v1.2.10', '1.3.0-rc1') into an int tuple."""
    if not isinstance(version_str, str):
        return ()
    match = _VERSION_CORE_RE.match(version_str.strip())
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer_version(latest, current):
    """Return True if `latest` is strictly newer than `current`."""
    latest_parts = parse_version(latest)
    current_parts = parse_version(current)
    if not latest_parts or not current_parts:
        return False
    max_len = max(len(latest_parts), len(current_parts))
    latest_padded = latest_parts + (0,) * (max_len - len(latest_parts))
    current_padded = current_parts + (0,) * (max_len - len(current_parts))
    return latest_padded > current_padded


def _read_cache(cache_file=None, ttl=CACHE_TTL_SECONDS, now=None):
    path = cache_file or CACHE_FILE
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

    checked_at = data.get("checked_at")
    latest_version = data.get("latest_version")
    if not isinstance(checked_at, (int, float)) or not isinstance(latest_version, str):
        return None

    current_time = time.time() if now is None else now
    if current_time - checked_at > ttl:
        return None
    return latest_version


def _write_cache(latest_version, cache_file=None, now=None):
    path = cache_file or CACHE_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "checked_at": time.time() if now is None else now,
            "latest_version": latest_version,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except OSError:
        pass


def fetch_latest_version(current_version="", timeout=REQUEST_TIMEOUT_SECONDS):
    """Query GitHub's latest release API and return the tag version without leading 'v'."""
    user_agent = f"Klipr/{current_version}" if current_version else "Klipr"
    req = urllib.request.Request(
        GITHUB_LATEST_RELEASE_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": user_agent,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None

    tag_name = payload.get("tag_name")
    if not isinstance(tag_name, str) or not tag_name.strip():
        return None
    return tag_name.strip().lstrip("vV")


def check_for_update(current_version, force=False, cache_file=None):
    """Check whether a newer Klipr release exists.

    Returns a dict `{"version": "<latest>", "url": DOWNLOAD_PAGE_URL}` when an
    update is available, or `None` when up to date, offline, or running in Snap.
    """
    if is_snap():
        return None

    latest = None if force else _read_cache(cache_file=cache_file)
    if latest is None:
        latest = fetch_latest_version(current_version=current_version)
        if latest:
            _write_cache(latest, cache_file=cache_file)

    if latest and is_newer_version(latest, current_version):
        return {
            "version": latest,
            "url": DOWNLOAD_PAGE_URL,
        }
    return None


def check_for_update_async(current_version, on_update_available, force=False):
    """Run `check_for_update` in a daemon thread and deliver results on the GTK main loop."""
    if is_snap():
        return

    def _worker():
        result = check_for_update(current_version, force=force)
        if result:
            GLib.idle_add(on_update_available, result)

    threading.Thread(target=_worker, daemon=True, name="klipr-update-check").start()


def open_download_page(url=DOWNLOAD_PAGE_URL):
    """Open the Klipr download/install page in the user's default browser."""
    try:
        Gio.AppInfo.launch_default_for_uri(url, None)
        return True
    except Exception:
        try:
            return bool(webbrowser.open(url))
        except Exception:
            return False

