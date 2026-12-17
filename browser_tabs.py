"""Finds the YouTube playlists open in your browsers' tabs.

Two sources are combined:
  1. Running browsers, through the small extension in skald-tabs-extension/ (load it once via
     opera://extensions or chrome://extensions -> Developer mode -> Load unpacked, in each
     browser you use). This opens a local page in every running browser that has the extension
     (or the default browser if none is found); the extension sees it, sends back the URL of
     every open tab, and closes the page. Browsers lock their session files while running, so
     the extension is the only way to read live tabs.
  2. Only if no extension answers: browsers that are closed, from the SNSS session file they
     leave in the profile's Sessions folder (Chrome, Edge, Opera, Opera GX, Brave, Vivaldi).

Run on its own to see what would be picked up:
    python browser_tabs.py
"""

import glob
import json
import os
import struct
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

COLLECT_PORT = 8765      # must match skald-tabs-extension/background.js
COLLECT_TIMEOUT = 10.0   # seconds to wait for the extension to answer
STRAGGLER_TIMEOUT = 3.0  # after the first browser answers, how long to wait for the others
EXTENSION_FOLDER = "skald-tabs-extension"

_LOCAL = os.environ.get("LOCALAPPDATA", "")
_ROAMING = os.environ.get("APPDATA", "")
_PROGRAMS = [os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), _LOCAL]

# Folders that hold a browser's profiles (or a profile itself, for Opera).
BROWSER_DIRS = {
    "Chrome": os.path.join(_LOCAL, "Google", "Chrome", "User Data"),
    "Edge": os.path.join(_LOCAL, "Microsoft", "Edge", "User Data"),
    "Brave": os.path.join(_LOCAL, "BraveSoftware", "Brave-Browser", "User Data"),
    "Vivaldi": os.path.join(_LOCAL, "Vivaldi", "User Data"),
    "Opera": os.path.join(_ROAMING, "Opera Software", "Opera Stable"),
    "Opera GX": os.path.join(_ROAMING, "Opera Software", "Opera GX Stable"),
}

# Each browser's process name and where its .exe is installed (relative to _PROGRAMS).
BROWSER_EXES = {
    "Chrome": ("chrome.exe", [r"Google\Chrome\Application\chrome.exe"]),
    "Edge": ("msedge.exe", [r"Microsoft\Edge\Application\msedge.exe"]),
    "Brave": ("brave.exe", [r"BraveSoftware\Brave-Browser\Application\brave.exe"]),
    "Vivaldi": ("vivaldi.exe", [r"Vivaldi\Application\vivaldi.exe"]),
    "Opera": ("opera.exe", [r"Programs\Opera\opera.exe", r"Opera\opera.exe"]),
    "Opera GX": ("opera.exe", [r"Programs\Opera GX\opera.exe", r"Opera GX\opera.exe"]),
}

# SNSS command ids (components/sessions/core/session_service_commands.cc)
_SET_TAB_WINDOW = 0
_UPDATE_TAB_NAVIGATION = 6
_SET_SELECTED_NAVIGATION_INDEX = 7
_TAB_CLOSED = 16
_WINDOW_CLOSED = 17

# Playlists yt-dlp can't load without signing in, or that YouTube generates on the fly.
_SKIPPED_LISTS = ("WL", "LL", "RD")  # Watch Later, Liked, Mixes (RD...)


def _session_files():
    """Newest Session_* file in each browser profile found on this machine."""
    for browser, root in BROWSER_DIRS.items():
        if not root or not os.path.isdir(root):
            continue
        for sessions_dir in glob.glob(os.path.join(root, "*", "Sessions")) + [os.path.join(root, "Sessions")]:
            files = glob.glob(os.path.join(sessions_dir, "Session_*"))
            if files:
                yield browser, max(files, key=os.path.getmtime)


def _read_pickle_url(payload):
    """Extracts the URL from an UpdateTabNavigation payload (a base::Pickle)."""
    # uint32 pickle size, int32 tab id, int32 navigation index, int32 url length, url bytes
    tab_id, index, length = struct.unpack_from("<iii", payload, 4)
    url = payload[16:16 + length].decode("utf-8", "replace")
    return tab_id, index, url


def open_tab_urls(path):
    """URLs currently shown in the open tabs of one SNSS session file."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"SNSS":
        return []

    navigations = {}  # tab id -> {navigation index: url}
    selected = {}     # tab id -> selected navigation index
    tab_window = {}   # tab id -> window id
    closed_tabs, closed_windows = set(), set()

    pos = 8  # "SNSS" + int32 version
    while pos + 2 <= len(data):
        (size,) = struct.unpack_from("<H", data, pos)
        pos += 2
        record = data[pos:pos + size]
        pos += size
        if len(record) < size or size == 0:
            break
        command, payload = record[0], record[1:]
        try:
            if command == _UPDATE_TAB_NAVIGATION:
                tab_id, index, url = _read_pickle_url(payload)
                navigations.setdefault(tab_id, {})[index] = url
                closed_tabs.discard(tab_id)
            elif command == _SET_SELECTED_NAVIGATION_INDEX:
                tab_id, index = struct.unpack_from("<ii", payload)
                selected[tab_id] = index
            elif command == _SET_TAB_WINDOW:
                window_id, tab_id = struct.unpack_from("<ii", payload)
                tab_window[tab_id] = window_id
            elif command == _TAB_CLOSED:
                closed_tabs.add(struct.unpack_from("<i", payload)[0])
            elif command == _WINDOW_CLOSED:
                closed_windows.add(struct.unpack_from("<i", payload)[0])
        except struct.error:
            continue  # truncated or unfamiliar record; skip it

    urls = []
    for tab_id, navs in navigations.items():
        if tab_id in closed_tabs or tab_window.get(tab_id) in closed_windows:
            continue
        index = selected.get(tab_id, max(navs))
        url = navs.get(index) or navs[max(navs)]
        urls.append(url)
    return urls


def playlist_id(url):
    """The YouTube playlist id in a URL, or None."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not (host == "youtube.com" or host.endswith(".youtube.com") or host == "youtu.be"):
        return None
    ids = parse_qs(parsed.query).get("list")
    if not ids or ids[0].startswith(_SKIPPED_LISTS):
        return None
    return ids[0]


def _has_extension(browser):
    """True if some profile of `browser` has the Skald Tabs extension loaded."""
    root = BROWSER_DIRS[browser]
    for name in ("Preferences", "Secure Preferences"):
        for prefs in glob.glob(os.path.join(root, "*", name)) + [os.path.join(root, name)]:
            try:
                with open(prefs, encoding="utf-8", errors="ignore") as f:
                    if EXTENSION_FOLDER in f.read():
                        return True
            except OSError:
                pass
    return False


def _running_processes():
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout
    except OSError:
        return set()
    return {line.split('","')[0].strip('"').lower() for line in out.splitlines() if line}


def _browser_exe(browser):
    for base in _PROGRAMS:
        for rel in BROWSER_EXES[browser][1]:
            path = os.path.join(base, rel)
            if base and os.path.isfile(path):
                return path
    return None


def _browsers_to_ask():
    """{browser: exe path} for running browsers that have the extension loaded."""
    running = _running_processes()
    targets = {}
    for browser, (process, _) in BROWSER_EXES.items():
        if process in running and _has_extension(browser):
            exe = _browser_exe(browser)
            if exe:
                targets[browser] = exe
    return targets


def extension_tab_urls(timeout=COLLECT_TIMEOUT, verbose=True):
    """Asks the Skald Tabs extension in each running browser for every open tab's URL.
    Returns None if no extension answered in time."""
    answers = []  # one list of URLs per browser that answered
    answered = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<title>Skald</title><p>Collecting open tabs for Skald... this tab closes itself.</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                answers.append(json.loads(self.rfile.read(length)).get("urls", []))
            except ValueError:
                pass
            self.send_response(204)
            self.end_headers()
            answered.set()

        def log_message(self, *args):
            pass  # keep the console quiet

    server = HTTPServer(("127.0.0.1", COLLECT_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://127.0.0.1:{}/skald-collect".format(COLLECT_PORT)
        targets = _browsers_to_ask()
        if targets:
            for browser, exe in targets.items():
                if verbose:
                    print("  asking {}".format(browser))
                subprocess.Popen([exe, url])  # opens a tab in the already-running browser
        else:
            if verbose:
                print("  no running browser with the extension found; asking the default browser")
            webbrowser.open(url)
        if not answered.wait(timeout):
            return None
        # Give the other browsers a moment to answer too.
        deadline = time.time() + STRAGGLER_TIMEOUT
        while len(answers) < len(targets) and time.time() < deadline:
            time.sleep(0.1)
        return [u for urls in answers for u in urls]
    finally:
        server.shutdown()
        server.server_close()


def open_playlist_urls(verbose=True):
    """Playlist URLs (deduplicated, in tab order) of every YouTube playlist open in a browser tab."""
    seen, urls = set(), []

    def add(source, tab_urls):
        found = 0
        for url in tab_urls:
            list_id = playlist_id(url)
            if list_id and list_id not in seen:
                seen.add(list_id)
                urls.append("https://www.youtube.com/playlist?list=" + list_id)
                found += 1
        if verbose:
            print("{}: {} open tabs, {} new playlist(s)".format(source, len(tab_urls), found))

    if verbose:
        print("Asking the Skald Tabs extension for open tabs...")
    try:
        tab_urls = extension_tab_urls(verbose=verbose)
    except OSError as e:
        tab_urls = None
        if verbose:
            print("Could not start the local tab collector on port {}: {}".format(COLLECT_PORT, e))
    if tab_urls is not None:
        add("Running browser (extension)", tab_urls)
        return urls

    if verbose:
        print("No answer from the extension. Is skald-tabs-extension loaded in your default browser?\n"
              "Falling back to the last saved session of browsers that aren't running...")
    for browser, path in _session_files():
        try:
            tab_urls = open_tab_urls(path)
        except OSError:
            continue  # locked: the browser is running, so only the extension can see its tabs
        age_days = (time.time() - os.path.getmtime(path)) / 86400
        add("{} (closed, session saved {:.0f} day(s) ago)".format(browser, age_days), tab_urls)
    return urls


if __name__ == "__main__":
    for u in open_playlist_urls():
        print(u)
