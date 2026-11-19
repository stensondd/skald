import math
import os
import sys
import threading
import time
import urllib.request
import vlc
import yt_dlp
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
from PIL import Image, ImageDraw, ImageFont

# Usage:
#   python bard.py <youtube playlist url>
#   python bard.py                          (uses DEFAULT_SONGS below)

# Folder location of image assets. Downloaded thumbnails are cached here as <id>-MQ.jpg.
ASSETS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Assets")
VOLUME = 30
CROSSFADE_SECONDS = 6.0  # how long a new song takes to fade in over the old one (0 = instant cut)
FADE_STEP = 0.1          # seconds between volume adjustments during a fade

# DirectSound gives each player its own volume. The Windows default (mmdevice) shares one
# volume across all players in this program, which makes crossfades fight and sound choppy.
instance = vlc.Instance("--aout=directsound")
player = instance.media_player_new()
player.audio_set_volume(VOLUME)
_fading_out = []         # players still fading out from earlier song switches
_fade_lock = threading.Lock()
_fade_generation = 0     # bumped on every new song so stale fades stop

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

songs = []      # list of {"id", "title"}
page = 0        # current page when the playlist has more songs than keys
_image_cache = {}


# ---------------------------------------------------------------------------
# Playlist / thumbnail loading
# ---------------------------------------------------------------------------

def load_playlist(url):
    """Returns a list of {"id", "title"} for every playable video in a YouTube playlist."""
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

    print("Loaded {} songs from playlist '{}'".format(len(result), info.get('title', url)))
    return result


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

def song_slots(deck):
    """Number of keys available for songs (last key is exit, second-to-last is 'next page' if needed)."""
    slots = deck.key_count() - 1
    if len(songs) > slots:
        slots -= 1
    return slots


def page_count(deck):
    slots = song_slots(deck)
    return max(1, (len(songs) + slots - 1) // slots)


# Returns styling information for a key based on its position and the current page.
def get_key_style(deck, key, state):
    exit_key_index = deck.key_count() - 1
    slots = song_slots(deck)

    if key == exit_key_index:
        return {"name": "exit", "label": "Exit"}

    if key == slots and page_count(deck) > 1:
        return {"name": "next", "label": "Page\n{}/{}".format(page + 1, page_count(deck))}

    index = page * slots + key
    if key < slots and index < len(songs):
        song = songs[index]
        return {"name": "song", "song": song, "icon": thumbnail_path(song["id"])}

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


def render_key_image(deck, icon_filename):
    key = (deck.id(), icon_filename)
    if key not in _image_cache:
        key_width, key_height = deck.key_image_format()['size']
        image = Image.open(icon_filename).convert("RGB")
        image = crop_to_square(image).resize((key_width, key_height))
        _image_cache[key] = PILHelper.to_native_format(deck, image)
    return _image_cache[key]


def render_text_key(deck, text):
    image = PILHelper.create_key_image(deck)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("arial.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
    left, top, right, bottom = draw.multiline_textbbox((0, 0), text, font=font, align="center")
    x = (image.width - (right - left)) / 2 - left
    y = (image.height - (bottom - top)) / 2 - top
    draw.multiline_text((x, y), text, font=font, align="center", fill="white")
    return PILHelper.to_native_format(deck, image)


# Creates a new key image based on the key index and updates the image on the StreamDeck.
def update_key_image(deck, key, state):
    key_style = get_key_style(deck, key, state)
    if "label" in key_style:
        image = render_text_key(deck, key_style["label"])
    else:
        image = render_key_image(deck, key_style["icon"])
    with deck:
        deck.set_key_image(key, image)


def draw_page(deck):
    for key in range(deck.key_count()):
        update_key_image(deck, key, False)


# ---------------------------------------------------------------------------
# Input / playback
# ---------------------------------------------------------------------------

def key_change_callback(deck, key, state):
    global page
    print("Deck {} Key {} = {}".format(deck.id(), key, state), flush=True)

    if not state:
        return

    key_style = get_key_style(deck, key, state)

    if key_style["name"] == "exit":
        stop_all()
        with deck:
            deck.reset()
            deck.close()
    elif key_style["name"] == "next":
        page = (page + 1) % page_count(deck)
        draw_page(deck)
    elif key_style["name"] == "song":
        song = key_style["song"]
        print("Playing: {} ({})".format(song["title"], song["id"]), flush=True)
        play_youtube_audio(song["id"])


def play_youtube_audio(url):
    """
    Plays the audio stream of a given YouTube URL or video id.
    """
    ydl_opts = {
        'format': 'bestaudio/best',
        'noplaylist': True,
        'quiet': True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if 'entries' in info:  # Handle playlists
            info = info['entries'][0]
        audio_url = info['url']

    # Start the new track silently, wait until it's actually playing,
    # then crossfade it in over the old track(s).
    global player, _fade_generation
    media = instance.media_new(audio_url)
    new_player = instance.media_player_new()
    new_player.set_media(media)
    new_player.audio_set_volume(0)
    new_player.play()

    for _ in range(40):  # wait up to ~10s
        if new_player.is_playing():
            break
        time.sleep(.25)

    with _fade_lock:
        # Everything currently audible (the current song plus anything still
        # fading out from an earlier switch) fades out under the new song.
        outgoing = [player] + [p for p in _fading_out if p is not player]
        _fading_out[:] = outgoing
        player = new_player
        _fade_generation += 1
        generation = _fade_generation

    threading.Thread(target=crossfade, args=(new_player, outgoing, generation), daemon=True).start()


def crossfade(new_player, outgoing, generation):
    """Equal-power crossfade: new_player rises to VOLUME while outgoing players fall to 0."""
    start_volumes = [max(0, p.audio_get_volume()) for p in outgoing]
    steps = max(1, int(CROSSFADE_SECONDS / FADE_STEP))

    for i in range(1, steps + 1):
        if generation != _fade_generation:
            # Another song was picked mid-fade; that newer fade now owns these players.
            return
        t = i / steps
        new_player.audio_set_volume(int(round(VOLUME * math.sin(t * math.pi / 2))))
        for p, v in zip(outgoing, start_volumes):
            p.audio_set_volume(int(round(v * math.cos(t * math.pi / 2))))
        time.sleep(FADE_STEP)

    with _fade_lock:
        if generation != _fade_generation:
            return
        for p in outgoing:
            p.stop()
            p.release()
        _fading_out.clear()


def stop_all():
    global _fade_generation
    with _fade_lock:
        _fade_generation += 1  # cancel any running fade
        for p in [player] + _fading_out:
            p.stop()
        _fading_out.clear()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        songs = load_playlist(sys.argv[1])
    else:
        songs = DEFAULT_SONGS

    if not songs:
        print("No playable songs found.")
        sys.exit(1)

    for i, song in enumerate(songs):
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

    # Wait until all application threads have terminated (when all deck handles are closed).
    for t in threading.enumerate():
        if t is threading.current_thread():
            continue
        if t.is_alive():
            t.join()
