import math
import os
import sys
import textwrap
import threading
import time
import urllib.request
import vlc
import yt_dlp
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

# Usage:
#   python bard.py <playlist url> [<playlist url> ...]
#   python bard.py playlists.txt            (one URL per line; blank lines and # comments ignored)
#   python bard.py --browser                (every YouTube playlist open in your browser tabs;
#                                            needs skald-tabs-extension loaded, see browser_tabs.py)
#   python bard.py                          (uses DEFAULT_SONGS below)
#
# The deck opens on a home screen with one key per playlist:
#   tap  a playlist -> open it to see its songs (the last key becomes Back)
#   hold a playlist -> play the whole playlist on repeat as the new baseline
#                      (hold it again to stop it)
#
# Inside a playlist, song keys work like this:
#   tap   a song that isn't playing -> fade it in as a layer on top of whatever is already playing
#   hold  a song that isn't playing -> crossfade to it as the new baseline (every other track fades out)
#   press a song that is playing    -> fade out just that song

# Folder location of image assets. Downloaded thumbnails are cached here as <id>-MQ.jpg.
ASSETS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Assets")
VOLUME = 30
CROSSFADE_SECONDS = 6.0  # how long a song takes to fade in or out (0 = instant cut)
FADE_STEP = 0.1          # seconds between volume adjustments during a fade
HOLD_SECONDS = 0.5       # how long a key must be held to count as a hold instead of a tap
PRELOAD_SECONDS = 30.0   # a repeating playlist looks up its next song this long before the current one ends
HIGHLIGHT_WIDTH = 6      # border thickness (pixels) on keys whose song/playlist is playing or loading
HIGHLIGHT_COLORS = {
    "playing": (0, 220, 90),    # green
    "loading": (255, 170, 0),   # amber: fetching from YouTube, not audible yet
}

# DirectSound gives each player its own volume. The Windows default (mmdevice) shares one
# volume across all players in this program, which makes crossfades fight and sound choppy.
instance = vlc.Instance("--aout=directsound")

#STAR WARS LIST (fallback when no playlist URL is given)
DEFAULT_SONGS = [
    {"id": "qMFH8K0dhC8", "title": "Taris Apartments (Calm)"},
    {"id": "cz2wR2CFtrU", "title": "Taris Hideout (Calm)"},
    {"id": "1XE5OuJmPuo", "title": "Dantooine Hideout (Calm)"},
    {"id": "Zxp4XNPiYsU", "title": "Dantooine Outback (Calm)"},
    {"id": "GM5NnpFujf0", "title": "Citadel Station (Calm Spooky)"},
    {"id": "01e3zqWkSHQ", "title": "Jungle Landing (Suspicious Exploration)"},
    {"id": "JcS6VezinNg", "title": "Ravager (Tension Spooky)"},
    {"id": "IPT0jXvonyQ", "title": "Stealing the Shuttle (Action)"},
    {"id": "wuGf1_e-btU", "title": "Mandalorian Honor (Action Duel)"},
    {"id": "SsG8vowl8cE", "title": "Sith Fleet (Tense)"},
    {"id": "f089GGNtQYM", "title": "Infiltration (Tension)"},
    {"id": "VhfmLIozp8k", "title": "Andor (Tension)"},
    {"id": "YhkreSzRQts", "title": "Hyperspace"},
]

playlists = []  # list of {"title", "songs": [{"id", "title"}, ...]}
view = None     # None = home screen, otherwise the index of the open playlist
home_page = 0   # page of the home screen, when there are more playlists than keys
song_page = 0   # page of the open playlist, when it has more songs than keys
_image_cache = {}
_decks = []     # open decks, so playback changes can redraw highlights
_drawn = {}     # (deck id, key) -> (what the key shows, status) last drawn, to redraw only what changed


# ---------------------------------------------------------------------------
# Playlist / thumbnail loading
# ---------------------------------------------------------------------------

def read_playlist_args(args):
    """Expands command-line arguments into a list of URLs; a .txt argument is read one URL per line,
    and --browser adds every YouTube playlist open in a browser tab."""
    urls = []
    for arg in args:
        if arg.lower() in ("--browser", "-b"):
            import browser_tabs
            found = browser_tabs.open_playlist_urls()
            if not found:
                print("No YouTube playlists found in your open browser tabs.")
            urls.extend(u for u in found if u not in urls)
        elif arg.lower().endswith(".txt"):
            with open(arg, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        urls.append(line)
        else:
            urls.append(arg)
    return urls


def load_playlist(url):
    """Returns {"title", "songs"} where songs is every playable video in a YouTube playlist."""
    ydl_opts = {
        'quiet': True,
        'extract_flat': 'in_playlist',  # only list entries, don't resolve each video
        'skip_download': True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if info.get('_type') == 'playlist':
        entries = list(info.get('entries') or [])
        if not entries:
            print("yt-dlp found no videos in this playlist. YouTube may have changed its page format;\n"
                  "try updating yt-dlp:  python -m pip install -U --pre \"yt-dlp[default]\"")
    else:
        entries = [info]  # a single video URL
    result = []
    for entry in entries:
        if not entry or not entry.get('id'):
            continue
        title = entry.get('title') or entry['id']
        if title in ('[Private video]', '[Deleted video]'):
            continue
        result.append({"id": entry['id'], "title": title})

    title = info.get('title') or url
    print("Loaded {} songs from playlist '{}'".format(len(result), title))
    return {"title": title, "songs": result}


def thumbnail_path(video_id):
    """Returns the local path to the video's thumbnail, downloading it if it isn't cached yet."""
    path = os.path.join(ASSETS_PATH, "{}-MQ.jpg".format(video_id))
    if not os.path.exists(path):
        thumb_url = "https://i.ytimg.com/vi/{}/mqdefault.jpg".format(video_id)
        try:
            urllib.request.urlretrieve(thumb_url, path)
        except Exception as e:
            print("Could not download thumbnail for {}: {}".format(video_id, e))
            return os.path.join(ASSETS_PATH, "Released.png")
    return path


# ---------------------------------------------------------------------------
# Key layout
# ---------------------------------------------------------------------------
#
# The last key is always Exit (home screen) or Back (inside a playlist). If the items on
# screen don't fit, the key before it becomes a page key and the rest hold items.

def current_items():
    return playlists if view is None else playlists[view]["songs"]


def item_slots(deck):
    """Number of keys available for playlists/songs on the current screen."""
    slots = deck.key_count() - 1
    if len(current_items()) > slots:
        slots -= 1
    return slots


def page_count(deck):
    slots = item_slots(deck)
    return max(1, (len(current_items()) + slots - 1) // slots)


def current_page(deck):
    return (home_page if view is None else song_page) % page_count(deck)


def page_key_label(deck):
    pages = "{}/{} >".format(current_page(deck) + 1, page_count(deck))
    if view is None:
        return "Page\n" + pages
    # Inside a playlist, show its name so it's clear which one is open.
    return "\n".join(textwrap.wrap(playlists[view]["title"], 9)[:3] + [pages])


# Returns styling information for a key based on its position and the current screen.
def get_key_style(deck, key, state):
    last_key = deck.key_count() - 1
    if key == last_key:
        return {"name": "exit", "label": "Exit"} if view is None else {"name": "back", "label": "< Back"}

    slots = item_slots(deck)
    if key == slots:
        return {"name": "next", "label": page_key_label(deck)}

    items = current_items()
    index = current_page(deck) * slots + key
    if key < slots and index < len(items):
        if view is None:
            playlist = items[index]
            icon = thumbnail_path(playlist["songs"][0]["id"]) if playlist["songs"] else None
            return {"name": "playlist", "index": index, "playlist": playlist, "icon": icon,
                    "title": playlist["title"], "status": playlist_status(index),
                    "drawn": ("playlist", index)}
        song = items[index]
        return {"name": "song", "song": song, "icon": thumbnail_path(song["id"]),
                "status": song_status(song["id"]), "drawn": ("song", song["id"])}

    return {"name": "", "label": ""}  # empty key: plain black


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def crop_to_square(image):
    """Center-crops an image to a square so 16:9 thumbnails aren't squashed."""
    w, h = image.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    return image.crop((left, top, left + side, top + side))


def load_font(size):
    try:
        return ImageFont.truetype("arial.ttf", size)
    except OSError:
        return ImageFont.load_default()


def draw_centered_text(image, text, size):
    draw = ImageDraw.Draw(image)
    font = load_font(size)
    left, top, right, bottom = draw.multiline_textbbox((0, 0), text, font=font, align="center")
    x = (image.width - (right - left)) / 2 - left
    y = (image.height - (bottom - top)) / 2 - top
    draw.multiline_text((x, y), text, font=font, align="center", fill="white",
                        stroke_width=2, stroke_fill="black")


def draw_highlight(image, status):
    if status in HIGHLIGHT_COLORS:
        ImageDraw.Draw(image).rectangle(
            (0, 0, image.width - 1, image.height - 1),
            outline=HIGHLIGHT_COLORS[status], width=HIGHLIGHT_WIDTH)


def render_key_image(deck, icon_filename, status=None, title=None):
    """Renders a thumbnail key, with a colored border if it's playing or loading.

    With a title (playlist keys), the thumbnail is darkened and the title written over it.
    """
    key = (deck.id(), icon_filename, status, title)
    if key not in _image_cache:
        key_width, key_height = deck.key_image_format()['size']
        if icon_filename:
            image = Image.open(icon_filename).convert("RGB")
            image = crop_to_square(image).resize((key_width, key_height))
        else:
            image = PILHelper.create_key_image(deck)
        if title is not None:
            image = ImageEnhance.Brightness(image).enhance(0.45)
            draw_centered_text(image, "\n".join(textwrap.wrap(title, 9)[:4]), 13)
        draw_highlight(image, status)
        _image_cache[key] = PILHelper.to_native_format(deck, image)
    return _image_cache[key]


def render_text_key(deck, text):
    image = PILHelper.create_key_image(deck)
    draw_centered_text(image, text, 14)
    return PILHelper.to_native_format(deck, image)


# Creates a new key image based on the key index and updates the image on the StreamDeck.
def update_key_image(deck, key, state):
    key_style = get_key_style(deck, key, state)
    if "label" in key_style:
        image = render_text_key(deck, key_style["label"])
    else:
        image = render_key_image(deck, key_style["icon"], key_style["status"], key_style.get("title"))
    with deck:
        deck.set_key_image(key, image)
    _drawn[(deck.id(), key)] = (key_style["drawn"], key_style["status"]) if "drawn" in key_style else None


def draw_page(deck):
    for key in range(deck.key_count()):
        update_key_image(deck, key, False)


def draw_all():
    for deck in list(_decks):
        draw_page(deck)


def refresh_highlights():
    """Redraws any song/playlist key whose playing/loading state no longer matches what's on the deck."""
    for deck in list(_decks):
        try:
            for key in range(deck.key_count()):
                key_style = get_key_style(deck, key, False)
                if "drawn" not in key_style:
                    continue
                if _drawn.get((deck.id(), key)) != (key_style["drawn"], key_style["status"]):
                    update_key_image(deck, key, False)
        except Exception as e:  # e.g. the deck was closed or unplugged mid-redraw
            print("Could not refresh deck {}: {}".format(deck.id(), e), flush=True)
            if deck in _decks:
                _decks.remove(deck)


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

_held_keys = {}  # (deck id, key) -> {"style", "timer"} for song/playlist keys currently held down


def key_change_callback(deck, key, state):
    global view, home_page, song_page
    print("Deck {} Key {} = {}".format(deck.id(), key, state), flush=True)

    if not state:
        on_key_released(deck, key)
        return

    key_style = get_key_style(deck, key, state)
    name = key_style["name"]

    if name == "exit":
        stop_all()
        with deck:
            deck.reset()
            deck.close()
    elif name == "back":
        view = None
        draw_all()
    elif name == "next":
        if view is None:
            home_page = (home_page + 1) % page_count(deck)
        else:
            song_page = (song_page + 1) % page_count(deck)
        draw_all()
    elif name == "song" and stop_song(key_style["song"]["id"]):
        # Pressing a song that's already playing (or still loading) stops just that song.
        song = key_style["song"]
        print("Stopping: {} ({})".format(song["title"], song["id"]), flush=True)
    elif name in ("song", "playlist"):
        # Wait to see whether this is a tap or a hold. The timer fires only if the key is
        # still down after HOLD_SECONDS; releasing earlier cancels it (see on_key_released).
        timer = threading.Timer(HOLD_SECONDS, on_key_held, args=(deck.id(), key))
        timer.daemon = True
        with _lock:
            _held_keys[(deck.id(), key)] = {"style": key_style, "timer": timer}
        timer.start()


def on_key_held(deck_id, key):
    with _lock:
        held = _held_keys.pop((deck_id, key), None)
    if not held:
        return
    key_style = held["style"]
    if key_style["name"] == "song":
        song = key_style["song"]
        print("New baseline: {} ({})".format(song["title"], song["id"]), flush=True)
        start_song(song["id"], layer=False)
    elif key_style["name"] == "playlist":
        toggle_repeat(key_style["index"])


def on_key_released(deck, key):
    global view, song_page
    with _lock:
        held = _held_keys.pop((deck.id(), key), None)
    if not held:  # not a song/playlist key, or the hold already fired
        return
    held["timer"].cancel()  # released before the hold timer fired -> it was a tap
    key_style = held["style"]
    if key_style["name"] == "song":
        song = key_style["song"]
        print("Layering: {} ({})".format(song["title"], song["id"]), flush=True)
        start_song(song["id"], layer=True)
    elif key_style["name"] == "playlist":
        view = key_style["index"]
        song_page = 0
        draw_all()


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------

class Track:
    """One song's VLC player plus where it sits in its fade (level 0..1) and where it's heading."""

    def __init__(self, song_id, player):
        self.song_id = song_id
        self.player = player
        self.level = 0.0
        self.target = 1.0


_tracks = []        # every Track with a live player, including ones fading out
_loading = {}       # song id -> threading.Event; set the event to cancel that load
_lock = threading.RLock()
_shutdown = threading.Event()  # stops the fader thread so the program can exit

# The playlist playing on repeat, or None. Keys:
#   playlist  index into playlists
#   index     position in the playlist of the current song (-1 before the first one starts)
#   track     the Track currently playing for it (None until the first song starts)
#   next      {"index", "url"} for the song queued up next; url is None while it's being looked up
#   starting  True while the queued song is loading into a player
#   fails     songs in a row that couldn't be played (stops the playlist if all of them fail)
#   gen       identifies this run, so stale lookups from an earlier run are ignored
_repeat = None
_repeat_gen = 0
_resume = {}  # playlist index -> {"index", "ms"}: where to pick up when it's held again (this session only)


def is_active(track):
    return track.target > 0


def song_status(song_id):
    """"playing" if the song is audible (and not fading out), "loading" if it's being fetched, else None."""
    with _lock:
        if any(t.song_id == song_id and is_active(t) for t in _tracks):
            return "playing"
        cancel = _loading.get(song_id)
        if cancel is not None and not cancel.is_set():
            return "loading"
        return None


def playlist_status(index):
    with _lock:
        if _repeat is None or _repeat["playlist"] != index:
            return None
        return "playing" if _repeat["track"] is not None else "loading"


def stop_song(song_id):
    """Fades out (or cancels the load of) one song. Returns True if it was playing or loading.

    If it's the song a repeating playlist is on, the playlist stops too.
    """
    global _repeat
    with _lock:
        found = False
        if song_id in _loading:
            _loading[song_id].set()
            found = True
        for t in _tracks:
            if t.song_id == song_id and is_active(t):
                t.target = 0.0
                found = True
        if found and _repeat is not None and song_id in _repeat_song_ids():
            _end_repeat()
        return found


def _repeat_song_ids():
    """Ids of the repeating playlist's current song and the one it's starting, if any."""
    ids = set()
    if _repeat["track"] is not None:
        ids.add(_repeat["track"].song_id)
    if _repeat["starting"]:
        ids.add(playlists[_repeat["playlist"]]["songs"][_repeat["next"]["index"]]["id"])
    return ids


def toggle_repeat(index):
    """Starts playlist `index` on repeat as the new baseline, or stops it if it's already repeating."""
    global _repeat, _repeat_gen
    playlist = playlists[index]
    with _lock:
        if _repeat is not None and _repeat["playlist"] == index:
            print("Stopping playlist: {}".format(playlist["title"]), flush=True)
            stop_repeat()
            return
        _end_repeat()  # remember where the playlist we're switching away from was (its song fades out below)
        resume = _resume.get(index, {"index": 0, "ms": 0})
        print("Repeating playlist: {} from song {} at {}:{:02}".format(
            playlist["title"], resume["index"] + 1, resume["ms"] // 60000, resume["ms"] // 1000 % 60), flush=True)
        _repeat_gen += 1
        _repeat = {"playlist": index, "index": resume["index"] - 1, "track": None,
                   "next": {"index": resume["index"], "url": None},
                   "starting": True, "fails": 0, "gen": _repeat_gen}
        if not start_song(playlist["songs"][resume["index"]]["id"], layer=False, repeat_gen=_repeat_gen,
                          start_ms=resume["ms"]):
            _repeat_failed(_repeat_gen)


def stop_repeat():
    """Fades out the repeating playlist's song and stops the playlist."""
    global _repeat
    with _lock:
        if _repeat is None:
            return
        for song_id in _repeat_song_ids():
            if song_id in _loading:
                _loading[song_id].set()
        if _repeat["track"] is not None:
            _repeat["track"].target = 0.0
        _end_repeat()


def _end_repeat():
    """Stops the repeating playlist (leaving its tracks to whoever called this), remembering where
    it was so holding the playlist again resumes there. Call with _lock held."""
    global _repeat
    r = _repeat
    if r is None:
        return
    _repeat = None
    t = r["track"]
    if t is None:
        return  # its first song never started; keep whatever resume point it already had
    songs = playlists[r["playlist"]]["songs"]
    resume = {"index": (r["index"] + 1) % len(songs), "ms": 0}  # default: the start of the next song
    if t in _tracks:
        length, position = t.player.get_length(), t.player.get_time()
        # Too close to the end to be worth resuming mid-song? Then the next song it is.
        if length > 0 and position >= 0 and length - position > (CROSSFADE_SECONDS + 2) * 1000:
            resume = {"index": r["index"], "ms": position}
    _resume[r["playlist"]] = resume


def _repeat_failed(gen):
    """The queued song couldn't be looked up or played: skip it, and give up if every song failed."""
    global _repeat
    with _lock:
        if _repeat is None or _repeat["gen"] != gen:
            return
        _repeat["fails"] += 1
        playlist = playlists[_repeat["playlist"]]
        if _repeat["fails"] >= len(playlist["songs"]):
            print("Stopping playlist {}: none of its songs could be played".format(playlist["title"]), flush=True)
            stop_repeat()
            return
        # Treat the failed song as played so the next tick queues the one after it.
        _repeat["index"] = _repeat["next"]["index"]
        _repeat["starting"] = False
        _repeat["next"] = None


def _tick_repeat():
    """Called every fader tick (under _lock): looks up the next song ahead of time and starts its
    crossfade so it finishes just as the current song ends."""
    r = _repeat
    if r is None or r["starting"]:
        return
    songs = playlists[r["playlist"]]["songs"]

    t = r["track"]
    if t is not None and t in _tracks and is_active(t):
        length, position = t.player.get_length(), t.player.get_time()
        if length <= 0 or position < 0:
            return  # VLC doesn't know the duration yet
        remaining = (length - position) / 1000.0
    else:
        remaining = 0.0  # the song ended (or never started): move on now

    if r["next"] is None and remaining <= PRELOAD_SECONDS:
        next_index = (r["index"] + 1) % len(songs)
        r["next"] = {"index": next_index, "url": None}
        threading.Thread(target=_lookup_next, args=(r["gen"], songs[next_index]["id"]), daemon=True).start()

    if r["next"] is not None and r["next"]["url"] and remaining <= CROSSFADE_SECONDS:
        r["starting"] = True
        if not start_song(songs[r["next"]["index"]]["id"], layer=True, repeat_gen=r["gen"],
                          audio_url=r["next"]["url"]):
            _repeat_failed(r["gen"])


def _lookup_next(gen, song_id):
    try:
        url = resolve_audio_url(song_id)
    except Exception as e:
        print("Could not look up {}: {}".format(song_id, e), flush=True)
        _repeat_failed(gen)
        return
    with _lock:
        if _repeat is not None and _repeat["gen"] == gen and _repeat["next"] is not None:
            _repeat["next"]["url"] = url


def start_song(song_id, layer, repeat_gen=None, audio_url=None, start_ms=0):
    """Loads and fades in a song on a worker thread so the deck stays responsive.

    layer=False fades every other track out (a crossfade); layer=True leaves them playing.
    repeat_gen marks the song as the repeating playlist's next song; start_ms starts it
    partway through. Returns False if the song is already loading.
    """
    global _repeat
    with _lock:
        if song_id in _loading:
            return False
        cancel = threading.Event()
        _loading[song_id] = cancel
        if not layer:
            # A new baseline replaces everything: anything still loading is abandoned too,
            # and a repeating playlist stops unless this song is the playlist starting.
            for other_id, other_cancel in _loading.items():
                if other_id != song_id:
                    other_cancel.set()
            if _repeat is not None and _repeat["gen"] != repeat_gen:
                _end_repeat()
    threading.Thread(target=_load_and_play, args=(song_id, layer, cancel, repeat_gen, audio_url, start_ms),
                     daemon=True).start()
    return True


def _load_and_play(song_id, layer, cancel, repeat_gen, audio_url, start_ms):
    global _repeat
    new_player = None
    started = False
    try:
        if audio_url is None:
            audio_url = resolve_audio_url(song_id)
        if cancel.is_set():
            return

        # Start the new track silently and wait until it's actually playing before fading it in.
        new_player = instance.media_player_new()
        new_player.set_media(instance.media_new(audio_url))
        new_player.audio_set_volume(0)
        new_player.play()
        for _ in range(40):  # wait up to ~10s
            if new_player.is_playing() or cancel.is_set():
                break
            time.sleep(.25)
        if start_ms > 0:
            new_player.set_time(int(start_ms))  # still silent, so the jump isn't heard

        with _lock:
            repeating = _repeat is not None and _repeat["gen"] == repeat_gen
            if cancel.is_set() or (repeat_gen is not None and not repeating):
                return
            if not layer:
                for t in _tracks:
                    t.target = 0.0
            track = Track(song_id, new_player)
            _tracks.append(track)
            new_player = None  # the fader owns it now
            started = True
            if repeating:
                # Crossfade from the playlist's previous song to this one.
                if _repeat["track"] is not None:
                    _repeat["track"].target = 0.0
                _repeat.update(track=track, index=_repeat["next"]["index"], next=None,
                               starting=False, fails=0)
    except Exception as e:
        print("Could not play {}: {}".format(song_id, e), flush=True)
    finally:
        with _lock:
            if _loading.get(song_id) is cancel:
                del _loading[song_id]
        if new_player is not None:
            new_player.stop()
            new_player.release()
        if repeat_gen is not None and not started:
            _repeat_failed(repeat_gen)


def resolve_audio_url(url):
    """Returns the direct audio stream URL for a YouTube URL or video id."""
    ydl_opts = {
        'format': 'bestaudio/best',
        'noplaylist': True,
        'quiet': True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if 'entries' in info:  # Handle playlists
            info = info['entries'][0]
        return info['url']


def _fader():
    """Every FADE_STEP, moves each track's volume toward its target along an equal-power curve,
    releases tracks that have faded out or finished on their own, and advances a repeating playlist."""
    finished = (vlc.State.Ended, vlc.State.Error, vlc.State.Stopped)
    while not _shutdown.wait(FADE_STEP):
        step = FADE_STEP / CROSSFADE_SECONDS if CROSSFADE_SECONDS > 0 else 1.0
        with _lock:
            for t in list(_tracks):
                if t.level < t.target:
                    t.level = min(t.target, t.level + step)
                elif t.level > t.target:
                    t.level = max(t.target, t.level - step)
                t.player.audio_set_volume(int(round(VOLUME * math.sin(t.level * math.pi / 2))))

                if (t.target == 0 and t.level == 0) or t.player.get_state() in finished:
                    t.player.stop()
                    t.player.release()
                    _tracks.remove(t)

            _tick_repeat()

        # Drawn outside the lock so a slow USB write never holds up key presses.
        refresh_highlights()


threading.Thread(target=_fader, daemon=True).start()


def stop_all():
    global _repeat
    _shutdown.set()
    _decks.clear()
    with _lock:
        _end_repeat()
        for cancel in _loading.values():
            cancel.set()
        for held in _held_keys.values():
            held["timer"].cancel()
        _held_keys.clear()
        for t in _tracks:
            t.player.stop()
            t.player.release()
        _tracks.clear()


if __name__ == "__main__":
    urls = read_playlist_args(sys.argv[1:])
    if urls:
        for url in urls:
            try:
                playlist = load_playlist(url)
            except Exception as e:
                print("Could not load playlist {}: {}".format(url, e))
                continue
            if playlist["songs"]:
                playlists.append(playlist)
    else:
        playlists.append({"title": "Star Wars", "songs": DEFAULT_SONGS})

    if not playlists:
        print("No playable songs found.")
        sys.exit(1)

    for playlist in playlists:
        print("\n{}:".format(playlist["title"]))
        for i, song in enumerate(playlist["songs"]):
            print("  {:2}: {}".format(i, song["title"]))

    streamdecks = DeviceManager().enumerate()

    print("Found {} Stream Deck(s).\n".format(len(streamdecks)))

    for index, deck in enumerate(streamdecks):
        deck.open()

        print("Opened '{}' device (serial number: '{}')".format(deck.deck_type(), deck.get_serial_number()))

        # Set initial screen brightness to 30%.
        deck.set_brightness(30)

        print("Downloading thumbnails...")
        draw_page(deck)

        # Register callback function for when a key state changes.
        deck.set_key_callback(key_change_callback)
        _decks.append(deck)

    # Wait until all application threads have terminated (when all deck handles are closed).
    for t in threading.enumerate():
        if t is threading.current_thread():
            continue
        if t.is_alive():
            t.join()
