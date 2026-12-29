#!/usr/bin/env python3
"""
SoundCloud Vault
  Module 1 - Unreleased Finder: search SoundCloud for an artist's unreleased songs,
             group duplicate uploads, and pick the best version of each song.
  Module 2 - Link -> MP3: paste SoundCloud links and save tagged MP3s (with cover art)
             straight into your Spotify Local Files folder.

Run:  python app.py      (opens http://127.0.0.1:8765 in your browser)
Needs: pip install -U yt-dlp imageio-ffmpeg
"""
import base64
import collections
import json
import math
import os
import functools
import re
import shutil
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import yt_dlp
except ImportError:  # pragma: no cover
    print("\n  yt-dlp is not installed. Run:  pip install -U yt-dlp imageio-ffmpeg\n")
    sys.exit(1)


JS_RUNTIME = {}  # {"path": deno executable} once available


_JS_ENSURE_LOCK = threading.Lock()


def ensure_js_runtime():
    """YouTube now requires yt-dlp to run a small JavaScript challenge; without a JS runtime some
    videos' audio links are refused or cut off. Use Deno if installed, otherwise fetch the official
    Deno build once from PyPI (checksum-verified) into the app's data folder.
    Now lazy: called the first time yt-dlp actually runs (search no longer uses YouTube, so
    startup no longer downloads ~90 MB or warms YouTube up for nothing)."""
    with _JS_ENSURE_LOCK:
        if JS_RUNTIME.get("path"):
            return JS_RUNTIME["path"]   # already set up
        import zipfile, io, hashlib, platform
        try:
            import yt_dlp_ejs  # noqa: F401  (the challenge solver scripts; bundled with yt-dlp[default])
            JS_RUNTIME["ejs_bundled"] = True
        except Exception:
            pass
        exe = "deno.exe" if sys.platform.startswith("win") else "deno"
        found = shutil.which("deno")
        home = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Unreleased Vault" / "deno"
        if not found and (home / exe).is_file():
            found = str(home / exe)
        if not found:
            try:
                tag = {"win32": "win_amd64", "darwin": "macosx_11_0_arm64" if platform.machine() == "arm64" else "macosx_10_12_x86_64"}.get(
                    sys.platform, "manylinux_2_27_aarch64" if platform.machine() in ("aarch64", "arm64") else "manylinux_2_27_x86_64")
                meta = json.loads(_get("https://pypi.org/pypi/deno/json", timeout=20,
                                       headers={"User-Agent": UA, "Accept": "application/json"}))
                wheel = next(f for f in meta["urls"] if f["filename"].endswith(tag + ".whl"))
                print(f"  getting the YouTube helper (Deno {meta['info']['version']}, {wheel['size'] // 2**20} MB), one time only…")
                req = urllib.request.Request(wheel["url"], headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=300) as r:
                    data = r.read()
                if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
                    raise RuntimeError("download didn't match its checksum")
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    member = next(n for n in z.namelist() if n.replace("\\", "/").split("/")[-1] == exe)
                    home.mkdir(parents=True, exist_ok=True)
                    tmp = home / (exe + ".part")
                    tmp.write_bytes(z.read(member))
                    if not sys.platform.startswith("win"):
                        tmp.chmod(0o755)
                    os.replace(tmp, home / exe)
                found = str(home / exe)
            except Exception as exc:
                print("  couldn't get the YouTube helper (Deno):", exc)
                return None
        else:
            print("  YouTube helper ready:", found)
        JS_RUNTIME["path"] = found
    with _PRELOAD_LOCK:
        for u in [u for u, s in _PRELOAD.items() if s == "failed" and "youtu" in u]:
            _PRELOAD.pop(u, None)
    with _SRC_LOCK:  # YouTube lookups made without it may hold refused links
        for u in [u for u in _SRC if "youtu" in u]:
            _SRC.pop(u, None)
    print("  YouTube helper ready:", found)
    return found


def _use_system_certificates():
    """Make yt-dlp trust the same certificates Windows does. Its own bundled list (certifi) doesn't
    include ones added by antivirus HTTPS scanning (e.g. Avast), so every YouTube/SoundCloud request
    failed with CERTIFICATE_VERIFY_FAILED in the packaged app."""
    cls = yt_dlp.YoutubeDL
    if getattr(cls, "_uv_system_certs", False):
        return
    orig = cls.__init__

    def init(self, params=None, *args, **kwargs):
        params = dict(params or {})
        params["compat_opts"] = set(params.get("compat_opts") or ()) | {"no-certifi"}
        if not JS_RUNTIME.get("path") and time.time() - JS_RUNTIME.get("last_try", 0) > 600:
            # first real yt-dlp use: fetch the YouTube helper now if it's missing (one-time)
            JS_RUNTIME["last_try"] = time.time()
            try:
                ensure_js_runtime()
            except Exception:
                pass
        if JS_RUNTIME.get("path") and "js_runtimes" not in params:
            # YouTube needs a JavaScript runtime to unlock audio links (see ensure_js_runtime)
            params["js_runtimes"] = {"deno": {"path": JS_RUNTIME["path"]}}
            if not JS_RUNTIME.get("ejs_bundled"):
                params.setdefault("remote_components", ["ejs:github"])
        orig(self, params, *args, **kwargs)
    cls.__init__ = init
    cls._uv_system_certs = True


_use_system_certificates()

VERSION = "4.49"
HOST, PORT = "127.0.0.1", int(os.environ.get("SCV_PORT", "8765"))
CONFIG_PATH = Path.home() / ".soundcloud_vault.json"
DEFAULT_FOLDER = str(Path.home() / "Music" / "Spotify Local Files")
# Spotify's "Music Library" source reads everything under ~/Music, sub-folders included,
# so spare copies (trimmer originals, moved duplicates) must live somewhere else.
SAFE_ROOT = Path.home() / "Unreleased Vault Backups"
DEFAULT_BACKUP = str(SAFE_ROOT / "Silence Trimmer Originals")
DEFAULT_DUPES = str(SAFE_ROOT / "Duplicates")
OLD_SPARE_DIRS = [(Path.home() / "Music" / "SoundCloud Vault Originals", DEFAULT_BACKUP),
                  (Path.home() / "Music" / "Unreleased Vault Duplicates", DEFAULT_DUPES)]


# ----------------------------------------------------------------------------- config
def load_config():
    cfg = {"folder": DEFAULT_FOLDER, "bitrate": "320", "subfolder_per_artist": False,
           "min_pause": 4.0, "silence_db": -45, "keep_gap": 0.8, "auto_trim": False,
           "backup_folder": DEFAULT_BACKUP, "duplicates_folder": DEFAULT_DUPES,
           "save_to": ["spotify"], "apple_folder": ""}
    try:
        saved = json.loads(CONFIG_PATH.read_text())
        if saved.get("settings_version", 1) < 2:
            saved["subfolder_per_artist"] = False  # Spotify may not scan sub-folders
        cfg.update(saved)
    except Exception:
        pass
    cfg["settings_version"] = 3
    for key, default in (("backup_folder", DEFAULT_BACKUP), ("duplicates_folder", DEFAULT_DUPES)):
        if not cfg.get(key) or spotify_can_see(cfg[key], cfg.get("folder")):
            cfg[key] = default
    return cfg


def spotify_can_see(path, save_folder=None):
    """True if Spotify would list files in `path` (inside ~/Music, ~/Downloads or the save folder)."""
    try:
        p = Path(path).expanduser().resolve()
        roots = [Path.home() / "Music", Path.home() / "Downloads"]
        if save_folder:
            roots.append(Path(save_folder).expanduser())
        return any(p == r.resolve() or r.resolve() in p.parents for r in roots)
    except Exception:
        return False


def relocate_old_spares():
    """Move spare copies out of folders Spotify reads (older versions kept them under ~/Music)."""
    moved = 0
    sources = list(OLD_SPARE_DIRS)
    for name in ("_to_delete", "_trash"):
        sources.append((Path(CONFIG["folder"]).expanduser() / name, str(SAFE_ROOT / "Old leftovers")))
    for old, new in sources:
        if not old.is_dir():
            continue
        for f in sorted(old.rglob("*")):
            if not f.is_file():
                continue
            dest = Path(new) / f.relative_to(old)
            if dest.exists():
                dest = dest.with_name(f"{dest.stem} ({int(time.time())}){dest.suffix}")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(dest))
                moved += 1
            except Exception as exc:
                print(f"  couldn't move {f}: {exc}")
        for d in sorted((p for p in old.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)) + [old]:
            try:
                d.rmdir()
            except OSError:
                pass
    if moved:
        print(f"  moved {moved} spare copies out of Spotify's folders into {SAFE_ROOT}")
    return moved


def save_config(cfg):
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.replace(tmp, CONFIG_PATH)   # never leaves a half-written config behind
    except Exception as exc:
        print(f"  couldn't save settings: {exc}")


CONFIG = load_config()
save_config(CONFIG)  # keep the file in step with settings that were updated on load


# ----------------------------------------------------------------------------- license / trial
import license as licensing


def license_gate():
    try:
        return licensing.status()
    except Exception:
        return {"mode": "licensed"}   # never lock the app because the lock itself broke


LICENSE_EXEMPT = ("/api/ping", "/api/license", "/api/config", "/api/diag/source",
                  "/api/artist-image")


def license_locked(path):
    if path.startswith(LICENSE_EXEMPT):
        return False
    st = license_gate()
    return not (st.get("mode") == "licensed" or st.get("seconds_left", 0) > 0)


def license_blocked_answer():
    return {"error": "Your 2-hour free trial has ended. Enter a license key to keep going.",
            "buy_url": licensing.GUMROAD_BUY_URL}


def blocked_recently(name):
    """A site that refused or challenged this connection recently (skip it for a while)."""
    return time.time() < (CONFIG.get("blocked_until") or {}).get(name, 0)


def mark_blocked(name, hours):
    CONFIG.setdefault("blocked_until", {})[name] = time.time() + hours * 3600
    save_config(CONFIG)


def remembered_trackers(artist):
    return list((CONFIG.get("found_trackers") or {}).get(norm(artist), []))


def remember_trackers(artist, sheet_ids):
    if sheet_ids:
        CONFIG.setdefault("found_trackers", {})[norm(artist)] = list(dict.fromkeys(sheet_ids))[:3]
        save_config(CONFIG)
PREVIEW_DIR = Path.home() / ".unreleased_vault_previews"


def ffmpeg_location():
    if shutil.which("ffmpeg"):
        return None  # yt-dlp finds it on PATH
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


# ----------------------------------------------------------------------------- search
SEARCH_TEMPLATES = [
    "{a} unreleased", "{a} leak", "{a} leaked", "{a} unreleased song",
    "{a} snippet", "{a} cdq", "{a} og file", "{a} unreleased 2026",
    "{a} unreleased 2025", "{a} unreleased 2024", "{a} demo", "{a} throwaway",
    "{a} v2", "{a} unreleased hq", "{a} scrapped",
]
DEPTHS = {"quick": (8, 50), "normal": (15, 100), "deep": (15, 400)}  # (queries, results each)

TAG_RULES = [  # (regex, tag, score delta)
    (r"\bsnippet|preview|teaser\b", "snippet", -45),
    (r"sped[\s_-]?up|nightcore|speed up", "sped up", -35),
    (r"slowed|reverb|chopped|screwed", "slowed", -35),
    (r"\b8d\b", "8d", -35),
    (r"\bremix|rmx|flip\b", "remix", -20),
    (r"\binstrumental|inst\.?\b|beat only", "instrumental", -25),
    (r"acapella|a cappella|vocals only", "acapella", -25),
    (r"\bloop(ed)?\b|extended|1 ?hour", "loop/extended", -15),
    (r"\bedit\b|mashup|blend", "edit", -10),
    (r"\bcdq\b|\bhq\b|high quality|mastered|\bog file\b|\bstudio\b|lossless", "HQ", 15),
    (r"\blq\b|low quality|ig live|live rip|\bcam\b|recorded", "LQ", -15),
    (r"\bfull\b|full version|complete", "full", 10),
    (r"\bv\d\b|version \d|alt(ernate)? version", "alt version", 0),
]
EXCLUDE = re.compile(r"type ?beat|reaction|\bcover\b|tutorial|karaoke|podcast|interview|freestyle beat", re.I)
STRIP_BRACKETS = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
STRIP_WORDS = re.compile(
    r"\b(sped[\s_-]?up|speed up|slowed|reverb|nightcore|8d|instrumental|acapella|extended|snippets?|teaser|unreleased|leaked?|leaks|snippet|preview|cdq|hq|lq|og|file|full|version|song|"
    r"official|audio|mastered|demo|throwaway|scrapped|\d{4}|prod\.?.*|ft\.?.*|feat\.?.*|w/.*)\b",
    re.I,
)


def norm(s):
    s = s.lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _has(text, artist_key):
    t = " " + norm(text) + " "
    return f" {artist_key} " in t or artist_key.replace(" ", "") in t.replace(" ", "")


NOT_THE_ARTIST = re.compile(
    r"type ?beat|\bai\b|a\.i\.|ai cover|ai version|\bcover\b|tribute|inspired by|in the style|\bstyle of\b|"
    r"fan ?made|\bconcept\b|\bfake\b|\bparody\b|soundalike|sound ?alike|\bimpression\b|reaction|"
    r"\bkaraoke\b|\btutorial\b|how to make|\bfl studio\b|\bdrum ?kit\b|\bsample pack\b|\bloop kit\b", re.I)
FEAT_RX = re.compile(r"\b(?:feat\.?|ft\.?|featuring|with|w/|x|&|and)\s*$", re.I)


def artist_role(entry, artist):
    """'main' if the searched artist performs the song, 'feature' if they're a guest,
    None if the upload isn't really theirs."""
    title = (entry.get("title") or "").replace("–", "-").replace("—", "-")
    a = norm(artist)
    if not a or NOT_THE_ARTIST.search(title):
        return None
    uploader = entry.get("uploader") or ""
    # strip producer credits: "prod. X" doesn't make X the artist
    title_np = re.sub(r"[\(\[]?\s*\b(prod(uced)?\.?(\s*by)?|beat by)\b[^\)\]]*[\)\]]?", " ", title, flags=re.I)
    parts = [p.strip() for p in re.split(r"\s-\s", title_np, maxsplit=1)]
    if len(parts) == 2:
        left, right = parts
        if _has(left, a):
            # "Carti x Uzi - Song" counts as main; "Uzi - Song (feat. Carti)" handled below
            return "main"
        if _has(right, a):
            # "Song - Playboi Carti" (reversed) vs "Uzi - Song (feat. Playboi Carti)"
            m = re.search(r"[\(\[]?\s*(feat\.?|ft\.?|featuring|with|w/)\s*([^\)\]]*)", right, re.I)
            if m and _has(m.group(2), a):
                return "feature"
            right_wo_song = norm(right)
            if right_wo_song.endswith(a) or right_wo_song.startswith(a):
                return "main"
            return "feature"
        # title names someone else as the artist; only accept if it's clearly a leak account for our artist
        return None
    if _has(title_np, a):
        m = re.search(r"(feat\.?|ft\.?|featuring|w/)\s*([^\)\]]*)", title_np, re.I)
        if m and _has(m.group(2), a) and not _has(title_np[:m.start()], a):
            return "feature"
        return "main"
    # leak accounts often leave the artist out of the title: "Neon (unreleased)" by "carti leaks"
    if _has(uploader, a):
        return "main"
    return None


def mentions_artist(entry, artist):
    hay = norm(" ".join(str(entry.get(k) or "") for k in ("title", "uploader", "description", "genre")))
    tokens = norm(artist).split()
    compact = hay.replace(" ", "")
    return all(t in hay for t in tokens) or norm(artist).replace(" ", "") in compact


def is_official_upload(entry, artist):
    """SoundCloud's own signals that an upload is a distributed/label release."""
    pub = entry.get("publisher") or {}
    if pub.get("isrc") or pub.get("upc_or_ean") or pub.get("p_line") or pub.get("c_line"):
        return True
    if entry.get("policy") in ("SNIP", "MONETIZE") or entry.get("monetization") in ("AD_SUPPORTED", "SUB_HIGH_TIER"):
        return True
    if entry.get("verified") and norm(entry.get("uploader") or "").replace(" ", "") == norm(artist).replace(" ", ""):
        return True
    return False


def nice_case(t):
    if t.islower() or t.isupper():
        return " ".join(w[:1].upper() + w[1:].lower() for w in t.split())
    return t


def song_name(title, artist):
    t = title.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    t = re.sub(r"(?<=\w)[*$@#!]+(?=\w)", lambda m: "" if m.group() == "*" * len(m.group()) else m.group(), t)
    a = norm(artist)
    # "Artist - Song", "Song - Artist", "Other Artist - Song (feat. Artist)"
    parts = [p.strip() for p in re.split(r"\s[-\u2013\u2014]\s", t, maxsplit=1) if p.strip()]
    if len(parts) == 2:
        left, right = parts
        right_nofeat = re.sub(r"[\(\[]?\s*\b(feat\.?|ft\.?|featuring|with|w/)\s.*$", "", right, flags=re.I)
        if _has(left, a):
            t = right
        elif _has(right_nofeat, a) and not _has(left, a):
            t = left
        else:
            t = right
    t = STRIP_BRACKETS.sub(" ", t)
    t = re.sub(re.escape(artist), " ", t, flags=re.I)
    t = STRIP_WORDS.sub(" ", t)
    t = re.sub(r"[^\w\s'&]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -_'")
    return nice_case(t) if t else title.strip()


def classify(entry):
    text = f"{entry.get('title','')} {entry.get('description') or ''}"
    tags, delta = [], 0
    for rx, tag, d in TAG_RULES:
        if re.search(rx, text, re.I):
            tags.append(tag)
            delta += d
    dur = entry.get("duration") or 0
    if dur and dur < 75 and "snippet" not in tags:
        tags.append("snippet")
        delta -= 45
    return tags, delta


def score(entry, delta):
    dur = entry.get("duration") or 0
    plays = entry.get("view_count") or 0
    likes = entry.get("like_count") or 0
    s = delta
    s += min(dur, 210) / 210 * 40 if dur else 10
    s += math.log10(plays + 1) * 5 + math.log10(likes + 1) * 6
    return round(s, 1)


def thumb(entry):
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    th = entry.get("thumbnails") or []
    return th[-1].get("url") if th else None


# --- fast path: talk to SoundCloud's search API directly (one HTTP call per query) ---
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
_CID_LOCK = threading.Lock()
_SEARCH_CACHE = {}
_SEARCH_JOB_CACHE = {}
_PREVIEW_CACHE = {}


def _get(url, timeout=12, headers=None):
    hdrs = headers or {"User-Agent": UA, "Accept": "application/json, text/javascript, */*; q=0.1",
                       "Origin": "https://soundcloud.com", "Referer": "https://soundcloud.com/"}
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and i < 3:
                time.sleep(0.6 * (i + 1))   # was 1.5·(i+1): long retry pauses stalled searches
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i < 3:
                time.sleep(0.25 * (i + 1))
                continue
            raise


def client_id(refresh=False):
    """SoundCloud's public web client_id, scraped from its JS bundle and cached on disk."""
    with _CID_LOCK:
        if CONFIG.get("client_id") and not refresh:
            return CONFIG["client_id"]
        html = _get("https://soundcloud.com/")
        scripts = re.findall(r'<script[^>]+src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"', html)
        for src in reversed(scripts):
            m = re.search(r'client_id\s*[:=]\s*"([0-9a-zA-Z]{32})"', _get(src))
            if m:
                CONFIG["client_id"] = m.group(1)
                save_config(CONFIG)
                return m.group(1)
        raise RuntimeError("couldn't find SoundCloud client_id")


def _api_track_to_entry(t):
    art = t.get("artwork_url") or (t.get("user") or {}).get("avatar_url")
    return {
        "title": t.get("title") or "",
        "webpage_url": t.get("permalink_url"),
        "uploader": (t.get("user") or {}).get("username") or "",
        "description": t.get("description") or "",
        "genre": t.get("genre") or "",
        "duration": (t.get("full_duration") or t.get("duration") or 0) / 1000,
        "view_count": t.get("playback_count") or 0,
        "like_count": t.get("likes_count") or 0,
        "thumbnail": art.replace("-large.", "-t500x500.") if art else None,
        "upload_date": (t.get("created_at") or "")[:10].replace("-", ""),
        "verified": bool((t.get("user") or {}).get("verified")),
        "policy": t.get("policy") or "",
        "monetization": t.get("monetization_model") or "",
        "publisher": t.get("publisher_metadata") or {},
        "drm": is_protected(t),
    }


def is_protected(t):
    """SoundCloud track that can't be downloaded: only encrypted (DRM) streams, or not streamable at all."""
    if t.get("streamable") is False:
        return True
    codings = ((t.get("media") or {}).get("transcodings")) or []
    if not codings:
        return False  # unknown (search results sometimes omit it); let the download decide
    return not any(((c.get("format") or {}).get("protocol") or "") in ("progressive", "hls") for c in codings)


def run_query_api(q, n):
    out, offset, retried = [], 0, False
    while len(out) < n:
        url = "https://api-v2.soundcloud.com/search/tracks?" + urllib.parse.urlencode(
            {"q": q, "client_id": client_id(), "limit": min(200, n - len(out)), "offset": offset})
        try:
            data = json.loads(_get(url))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and not retried:
                client_id(refresh=True); retried = True
                continue
            raise
        coll = data.get("collection") or []
        out += [_api_track_to_entry(t) for t in coll if t.get("kind") == "track"]
        if not coll or not data.get("next_href"):
            break
        offset += len(coll)
    return out


def run_query_ytdlp(q, n):  # slow fallback
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{n}:{q}", download=False)
    return [e for e in (info or {}).get("entries") or [] if e]


def run_query(q, n):
    try:
        return run_query_api(q, n)
    except Exception as exc:
        print(f"  fast search failed for {q!r} ({exc}); falling back to yt-dlp")
        try:
            return run_query_ytdlp(q, n)
        except Exception as exc2:
            print(f"  search failed for {q!r}: {exc2}")
            return []


def search_unreleased(artist, depth="normal", include_variants=True):
    key = (norm(artist), depth, include_variants)
    hit = _SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < 1800:  # 30 min cache
        return hit[1]
    res = _search_uncached(artist, depth, include_variants)
    _SEARCH_CACHE[key] = (time.time(), res)
    return res


def mark_library(res):
    lib = library_index()
    for s_ in res["songs"]:
        s_["file"] = lib_lookup(s_["name"], lib)
        s_["have"] = s_["file"] is not None
    res["have"] = sum(1 for s_ in res["songs"] if s_["have"])
    return res



# ----------------------------------------------------------------------------- official discography
CATALOG_DIR = Path.home() / ".soundcloud_vault_catalog"


def release_key(title):
    t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title)          # (feat. X), [Remastered]
    t = re.split(r"\s-\s(?:.*\b(remix|remaster|version|edit|live|mix|demo)\b.*)$", t, flags=re.I)[0]
    t = re.sub(r"\b(feat\.?|ft\.?|featuring|with)\b.*$", " ", t, flags=re.I)
    return libkey(t)


def _json(url):
    return json.loads(_get(url, timeout=15))


def _deezer_titles(artist):
    titles, a = set(), norm(artist)
    res = _json("https://api.deezer.com/search/artist?" + urllib.parse.urlencode({"q": artist, "limit": 10})).get("data") or []
    if not res:
        return titles
    exact = [r for r in res if norm(r.get("name", "")) == a]
    art = max(exact or res[:1], key=lambda r: r.get("nb_fan") or 0)
    aid = art["id"]
    albums = _json(f"https://api.deezer.com/artist/{aid}/albums?limit=500").get("data") or []

    def album_tracks(al):
        try:
            return [t.get("title") or "" for t in _json(f"https://api.deezer.com/album/{al['id']}/tracks?limit=500").get("data") or []]
        except Exception:
            return []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for tl in pool.map(album_tracks, albums):
            titles.update(tl)
    # features on other artists' records
    for idx in (0, 100, 200):
        try:
            data = _json("https://api.deezer.com/search/track?" + urllib.parse.urlencode(
                {"q": f'artist:"{artist}"', "limit": 100, "index": idx})).get("data") or []
        except Exception:
            break
        titles.update(t.get("title") or "" for t in data)
        if len(data) < 100:
            break
    try:
        titles.update(t.get("title") or "" for t in _json(f"https://api.deezer.com/artist/{aid}/top?limit=100").get("data") or [])
    except Exception:
        pass
    return titles


def _itunes_titles(artist):
    a = norm(artist)
    data = _json("https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": artist, "entity": "song", "attribute": "artistTerm", "limit": 200})).get("results") or []
    return {r.get("trackName") or "" for r in data if a in norm(r.get("artistName") or "")}


def released_catalog(artist):
    """{release_key: official title} for everything the artist has officially put out."""
    CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    f = CATALOG_DIR / (re.sub(r"\W+", "_", norm(artist)) + ".json")
    try:
        cached = json.loads(f.read_text())
        if time.time() - cached["time"] < 7 * 86400 and cached["titles"]:
            return {release_key(t): t for t in cached["titles"] if release_key(t)}
    except Exception:
        pass
    titles = set()
    for fn in (_deezer_titles, _itunes_titles):
        try:
            titles |= fn(artist)
        except Exception as exc:
            print(f"  catalog lookup ({fn.__name__}) failed: {exc}")
    titles = sorted(t for t in titles if t)
    if titles:
        try:
            f.write_text(json.dumps({"time": time.time(), "titles": titles}))
        except Exception:
            pass
    return {release_key(t): t for t in titles if release_key(t)}


def released_match(song, catalog):
    """Official title this song matches, or None. Stricter than library matching."""
    k = libkey(song)
    if not k:
        return None
    if k in catalog:
        return catalog[k]
    for x, title in catalog.items():
        if len(k) >= 5 and abs(len(x) - len(k)) <= 3 and SequenceMatcher(None, k, x).ratio() >= 0.92:
            return title
    return None


def _search_uncached(artist, depth, include_variants):
    nq, n = DEPTHS.get(depth, DEPTHS["normal"])
    queries = [t.format(a=artist) for t in SEARCH_TEMPLATES[:nq]]
    try:
        client_id()  # fetch once up front so parallel queries don't all scrape it
    except Exception:
        pass
    with ThreadPoolExecutor(max_workers=7) as pool:
        cat_future = pool.submit(released_catalog, artist)
        batches = list(pool.map(lambda q: run_query(q, n), queries))
        try:
            catalog = cat_future.result(timeout=40)
        except Exception:
            catalog = {}

    seen, tracks = set(), []
    for batch in batches:
        for e in batch:
            url = e.get("webpage_url") or e.get("url")
            if not url or url in seen:
                continue
            seen.add(url)
            if EXCLUDE.search(e.get("title", "")) or not mentions_artist(e, artist):
                continue
            tags, delta = classify(e)
            tracks.append({
                "title": e.get("title", ""),
                "url": url,
                "uploader": e.get("uploader") or "",
                "duration": e.get("duration") or 0,
                "plays": e.get("view_count") or 0,
                "likes": e.get("like_count") or 0,
                "artwork": thumb(e),
                "uploaded": e.get("upload_date") or "",
                "tags": tags,
                "score": score(e, delta),
                "song": song_name(e.get("title", ""), artist),
                "official": is_official_upload(e, artist),
            })

    # group near-identical song names
    groups = []
    for t in sorted(tracks, key=lambda x: -x["score"]):
        key = norm(t["song"])
        if not key:
            continue
        for g in groups:
            if key == g["key"] or SequenceMatcher(None, key, g["key"]).ratio() >= 0.86:
                g["versions"].append(t)
                break
        else:
            groups.append({"key": key, "name": t["song"], "versions": [t]})

    songs = []
    for g in groups:
        vs = sorted(g["versions"], key=lambda x: -x["score"])
        best = vs[0]
        if not include_variants and set(best["tags"]) & {"snippet", "sped up", "slowed", "8d", "remix", "instrumental"}:
            clean = [v for v in vs if not set(v["tags"]) & {"snippet", "sped up", "slowed", "8d", "remix", "instrumental"}]
            if not clean:
                continue
            best = clean[0]
        rel = released_match(g["name"], catalog)
        if not rel and any(v["official"] for v in vs):
            rel = next(v["title"] for v in vs if v["official"])
        songs.append({
            "name": g["name"],
            "best": best,
            "versions": vs,
            "released": rel,  # official title if this song is already out
            "total_plays": sum(v["plays"] for v in vs),
        })
    songs.sort(key=lambda s: (-s["best"]["score"] - math.log10(s["total_plays"] + 1) * 3))
    return {"artist": artist, "queries": len(queries), "scanned": len(seen),
            "matched": len(tracks), "catalog_size": len(catalog), "songs": songs}


# ----------------------------------------------------------------------------- tracker files
# A tracker row's file is fetched here rather than handed to yt-dlp: it is often a plain
# audio file or a Drive link, which a video downloader handles badly or not at all.
DIRECT_AUDIO = re.compile(r"\.(mp3|m4a|wav|flac|ogg|opus|aac)(\?|#|$)", re.I)
DRIVE_RX = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{20,})")
PXD_RX = re.compile(r"pixeldrain\.com/(?:u|l|api/file)/(?P<id>[\w]+)", re.I)
PILLOW_RX = re.compile(r"(?:pillowcase\.su|pillows\.su|pillow\.link)/(?:f/|api/download/)?(?P<id>[\w-]{4,})", re.I)
MEGA_RX = re.compile(r"mega(?:\.co)?\.nz/(?:file/|#!|#)(?P<handle>[\w-]{8})[#!](?P<key>[\w-]{43})", re.I)
DBREE_RX = re.compile(r"dbree\.(?:org|vg|info)/", re.I)
KRAKEN_RX = re.compile(r"krakenfiles\.com/view/([\w]+)/", re.I)
GOFILE_RX = re.compile(r"gofile\.io/(?:d/|download/)?(?P<id>[\w]{6,})", re.I)
MFIRE_RX = re.compile(r"mediafire\.com/(?:file/)?", re.I)
# any link the app resolves itself (tracker versions + direct playback)
OWN_HOSTS_RX = re.compile(r"(drive\.google\.com/|pixeldrain\.com/|pillows\.su|pillowcase\.su|pillow\.link|"
                          r"mega(?:\.co)?\.nz/|dbree\.(?:org|vg|info)/|krakenfiles\.com/|gofile\.io/|mediafire\.com/|dropbox\.com/)", re.I)


def is_direct_audio(url):
    return bool(DIRECT_AUDIO.search(url or ""))


def own_fetch_worthy(url):
    return is_direct_audio(url) or bool(OWN_HOSTS_RX.search(url or ""))


def _fetch_to(url, dest, jid, opener=None, extra_headers=None):
    """Stream url into dest. Returns (content type, bytes)."""
    open_fn = opener.open if opener else urllib.request.urlopen
    headers = {"User-Agent": UA, "Accept": "*/*"}
    headers.update(extra_headers or {})
    req = urllib.request.Request(url, headers=headers)
    with open_fn(req, timeout=60) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        with open(dest, "wb") as fh:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if total and jid:
                    with JOBS_LOCK:
                        if jid in JOBS:
                            JOBS[jid]["progress"] = min(84, got / total * 84)
        return ctype, got


# ---- per-host resolvers: turn a share link into a direct file link (+ any cookies it needs) ----

def _page_get(opener, url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    with opener.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _curl(args, timeout=40):
    """System curl (ships with Windows 10+, macOS, Linux): some hosts reset connections from
    Python's TLS stack but answer curl fine. Returns the completed process, or None."""
    curl = shutil.which("curl")
    if not curl:
        return None
    flags = 0x08000000 if sys.platform.startswith("win") else 0
    try:
        r = subprocess.run([curl, "-sS", "--max-time", str(timeout // 1)] + args,
                           capture_output=True, timeout=timeout, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode not in (0, 22) or not r.stdout:   # 22 = HTTP error page, still useful
        return None
    return r


def _dbree_resolve(url):
    """DBREE sits behind DDoS-Guard: keep a cookie jar, walk the guard's check, then read the
    direct file URL out of the page's own audio player."""
    import http.cookiejar
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    page = _page_get(opener, url)
    if "ddos-guard" in page.lower():
        try:
            _page_get(opener, "https://check.ddos-guard.net/check.js")
            page = _page_get(opener, url)
        except Exception:
            pass
    m = re.search(r'https?://[^"\']{10,300}?\.(?:mp3|wav|flac|m4a|ogg|opus|aac)(?:\?[^"\']*)?', page, re.I)
    if not m:
        raise RuntimeError("couldn't find the file in the dbree page (site may be showing a challenge)")
    return m.group(0), {}, opener


def _krakenfiles_resolve(url):
    """KrakenFiles: the view page hides a fileHash that is POSTed back for a force-download link.
    The site resets connections from Python's TLS stack, so the page and the POST go through
    system curl when it's there (it is, on Windows 10+/macOS/Linux). Files behind a Turnstile
    captcha can't be fetched and fail gracefully."""
    fid = KRAKEN_RX.search(url).group(1)
    base = ["-A", UA, "-L", "--max-time", "30", "--retry", "2", "--retry-delay", "1", "--retry-connrefused"]
    r = _curl(base + [url])
    if r is not None:
        page = r.stdout.decode("utf-8", "replace")
    else:
        page = _page_get(urllib.request.build_opener(), url)
    hm = re.search(r'name="fileHash"[^>]*value="([^"]+)"', page) or re.search(r'data-file-hash="([^"]+)"', page)
    if not hm:
        raise RuntimeError("krakenfiles is showing a captcha for this file")
    body = json.dumps({"fileHash": hm.group(1)})
    post = _curl(base + ["-H", "Content-Type: application/json", "-H", "X-Requested-With: XMLHttpRequest",
                         "-H", f"Referer: {url}", "-d", body, f"https://krakenfiles.com/download/{fid}"])
    if post is not None:
        try:
            out = json.loads(post.stdout.decode("utf-8", "replace"))
        except ValueError:
            raise RuntimeError("krakenfiles didn't answer the download request")
    else:
        req = urllib.request.Request(f"https://krakenfiles.com/download/{fid}", data=body.encode(), method="POST",
                                     headers={"User-Agent": UA, "Content-Type": "application/json",
                                              "X-Requested-With": "XMLHttpRequest", "Referer": url})
        with urllib.request.urlopen(req, timeout=20) as resp:
            out = json.loads(resp.read().decode())
    link = out.get("url") or (out.get("data") or {}).get("url")
    if not link:
        raise RuntimeError("krakenfiles didn't hand over a download link")
    return urllib.parse.urljoin("https://krakenfiles.com/", link), {}, None


def _gofile_resolve(url):
    """Gofile: make a throwaway guest account, ask the API for the file, fetch with that token."""
    cid = GOFILE_RX.search(url).group("id")
    req = urllib.request.Request("https://api.gofile.io/accounts", data=b"{}", method="POST",
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        token = (json.loads(r.read().decode()).get("data") or {}).get("token")
    if not token:
        raise RuntimeError("gofile didn't issue a download account")
    req = urllib.request.Request(f"https://api.gofile.io/contents/{cid}",
                                 headers={"User-Agent": UA, "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = (json.loads(r.read().decode()).get("data") or {})
    link = data.get("downloadLink") or data.get("link")
    if not link:
        for ch in (data.get("contents") or {}).values():
            if ch.get("downloadLink"):
                link = ch["downloadLink"]
                break
    if not link:
        raise RuntimeError("gofile has no downloadable file at this link")
    return link, {"Cookie": f"accountToken={token}"}, None


def _mediafire_resolve(url):
    """Mediafire: the share page carries the real CDN link in plain HTML."""
    page = _page_get(urllib.request.build_opener(), url)
    m = re.search(r'https?://download\d*\.mediafire\.com/[^"\'\\]+', page)
    if not m:
        raise RuntimeError("couldn't find the file in the mediafire page")
    return m.group(0), {}, None


# ---- mega.nz: files are AES-CTR encrypted; the key rides inside the link itself ----

def _mega_sbox():
    """AES S-box, generated (no giant table literals to get wrong)."""
    sbox = [0] * 256
    p = q = 1
    rot = lambda v: ((v << 1) | (v >> 7)) & 0xFF
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)      # multiply p by 3 in GF(2^8)
        q ^= (q << 1) & 0xFF; q ^= (q << 2) & 0xFF; q ^= (q << 4) & 0xFF   # multiply q by 9
        if q & 0x80:
            q ^= 0x09
        sbox[p] = (q ^ rot(q) ^ rot(rot(q)) ^ rot(rot(rot(q))) ^ rot(rot(rot(rot(q)))) ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return bytes(sbox)


_M_SBOX = _mega_sbox()
_M_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _xt(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1) & 0xFF


def _gmul(a, b):
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        a = _xt(a)
        b >>= 1
    return r & 0xFF


class _MegaAES:
    """Minimal AES-128 forward cipher — CTR mode only ever needs encryption."""

    def __init__(self, key):
        w = [list(key[4 * i:4 * i + 4]) for i in range(4)]
        for i in range(4, 44):
            t = list(w[i - 1])
            if i % 4 == 0:
                t = t[1:] + t[:1]
                t = [_M_SBOX[b] for b in t]
                t[0] ^= _M_RCON[i // 4 - 1]
            w.append([w[i - 4][j] ^ t[j] for j in range(4)])
        self.w = w

    def block(self, b):
        w = self.w
        s = [b[i] ^ w[i // 4][i % 4] for i in range(16)]
        for rnd in range(1, 10):
            s = [_M_SBOX[x] for x in s]
            s = [s[4 * ((c + r) % 4) + r] for c in range(4) for r in range(4)]   # shift rows
            for c in range(4):                                                    # mix columns
                a = s[4 * c:4 * c + 4]
                s[4 * c] = _gmul(a[0], 2) ^ _gmul(a[1], 3) ^ a[2] ^ a[3]
                s[4 * c + 1] = a[0] ^ _gmul(a[1], 2) ^ _gmul(a[2], 3) ^ a[3]
                s[4 * c + 2] = a[0] ^ a[1] ^ _gmul(a[2], 2) ^ _gmul(a[3], 3)
                s[4 * c + 3] = _gmul(a[0], 3) ^ a[1] ^ a[2] ^ _gmul(a[3], 2)
            rk = w[4 * rnd:4 * rnd + 4]
            s = [s[i] ^ rk[i // 4][i % 4] for i in range(16)]
        s = [_M_SBOX[x] for x in s]
        s = [s[4 * ((c + r) % 4) + r] for c in range(4) for r in range(4)]
        rk = w[40:44]
        return bytes(s[i] ^ rk[i // 4][i % 4] for i in range(16))


def _mega_b64dec(s):
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)


def _mega_download(url, tmp, jid=None):
    """Stream a mega.nz public file, decrypting AES-CTR on the fly. The 128-bit key is the
    XOR of the two halves of the key embedded in the link; the counter starts at iv0,iv1,0,0."""
    m = MEGA_RX.search(url or "")
    if not m:
        raise RuntimeError("this mega link is a folder or is missing its key")
    handle, kstr = m.group("handle"), m.group("key")
    key32 = _mega_b64dec(kstr)
    if len(key32) != 32:
        raise RuntimeError("this mega link's key doesn't look right")
    a32 = [int.from_bytes(key32[i:i + 4], "big") for i in range(0, 32, 4)]
    aeskey = b"".join((a32[i] ^ a32[i + 4]).to_bytes(4, "big") for i in range(4))
    iv0, iv1 = a32[4], a32[5]
    body = json.dumps([{"a": "g", "p": handle, "ssl": 2}]).encode()
    req = urllib.request.Request(f"https://api.mega.co.nz/cs?id=0&n={handle}", data=body,
                                 headers={"User-Agent": UA, "Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=20) as r:
        resp = json.loads(r.read().decode())
    first = resp[0] if resp else None
    info = first if isinstance(first, dict) else {}   # a bare negative int (e.g. -9) means the file is gone
    if isinstance(first, int) and first < 0 or info.get("e"):
        raise RuntimeError("mega says this file is gone or the link is wrong")
    size, gurl = info.get("s"), info.get("g")
    if not gurl or not size:
        raise RuntimeError("mega won't serve this file (gone, or the link is a folder)")
    aes = _MegaAES(aeskey)
    counter = ((iv0 << 32) + iv1) << 64
    got = 0
    tail = b""
    with urllib.request.urlopen(gurl, timeout=60) as r, open(tmp, "wb") as fh:
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            got += len(chunk)
            buf = tail + chunk
            n = len(buf) // 16
            if n:
                # Mega's CTR: the 128-bit counter advances by 1 per 16-byte block
                # (same as the mega SDK, megatools and mega.js)
                ks = b"".join(aes.block(((counter + i) % (1 << 128)).to_bytes(16, "big"))
                              for i in range(n))
                fh.write(bytes(x ^ y for x, y in zip(buf[:n * 16], ks)))
                counter = (counter + n) % (1 << 128)
            tail = buf[n * 16:]
            if jid:
                with JOBS_LOCK:
                    if jid in JOBS:
                        JOBS[jid]["progress"] = min(84, got / size * 84)
    if tail:
        ks = aes.block(counter.to_bytes(16, "big"))
        with open(tmp, "ab") as fh:
            fh.write(bytes(x ^ y for x, y in zip(tail, ks)))
    return size


def _own_fetch(url, work, jid=None):
    """Fetch a tracker file and turn it into an MP3. Returns yt-dlp-shaped info."""
    import http.cookiejar
    u = url or ""
    drive = DRIVE_RX.search(u)
    pxd = PXD_RX.search(u)
    pillow_rx = PILLOW_RX.search(u)
    mega = MEGA_RX.search(u)
    tmp = work / "dl.bin"
    opener, target, extra = None, u, {}
    if drive:  # a cookie jar carries Google's download-warning cookie between the two requests
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        target = "https://drive.google.com/uc?export=download&id=" + drive.group(1)
    elif pxd:  # pixeldrain share page -> its direct-download API endpoint
        target = f"https://pixeldrain.com/api/file/{pxd.group('id')}?download"
    elif pillow_rx:  # pillowcase share page -> its download API; a captcha page is rejected below and the
        target = f"https://pillows.su/api/download/{pillow_rx.group('id')}"   # download falls through to the next version
    if pillow_rx:
        # pillowcase resets Python's own HTTP connections (TLS fingerprint blocking) but answers ffmpeg,
        # so the download goes straight through ffmpeg instead of the urllib fetcher below
        ident = uuid.uuid4().hex[:8]
        out = work / (ident + ".mp3")
        r = _run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-rw_timeout", "30000000", "-i", target,
                  "-vn", "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", f"{CONFIG.get('bitrate', '320')}k", str(out)])
        if r.returncode != 0 or not out.exists() or out.stat().st_size < 10000:
            raise RuntimeError("pillowcase didn't hand over the file (gone, or asking for a captcha)")
        if jid:
            update_job(jid, status="tagging", progress=90)
        return {"id": ident, "title": "tracker file", "uploader": "", "webpage_url": url}
    if mega:
        _mega_download(u, tmp, jid)      # decrypts AES-CTR as it streams; content is the original file
        ctype = "mega/decrypted"
    else:
        try:
            if KRAKEN_RX.search(u):
                target, extra, opener = _krakenfiles_resolve(u)
            elif GOFILE_RX.search(u):
                target, extra, opener = _gofile_resolve(u)
            elif MFIRE_RX.search(u) and not re.match(r"https?://download\d+\.mediafire\.com/", u, re.I):
                target, extra, opener = _mediafire_resolve(u)
            elif DBREE_RX.search(u):
                target, extra, opener = _dbree_resolve(u)
            elif "dropbox.com/" in u:
                target = re.sub(r"[?&]dl=0", "?dl=1", u).replace("?&", "?")
                if not re.search(r"[?&]dl=1", target):
                    target += ("&" if "?" in target else "?") + "dl=1"
            ctype, _ = _fetch_to(target, tmp, jid, opener, extra)
            if drive and "text/html" in ctype:      # large-file confirmation page
                page = tmp.read_text(encoding="utf-8", errors="replace")
                cm = re.search(r'name="confirm" value="([^"]+)"', page) or re.search(r"confirm=([\w-]+)", page)
                if not cm:
                    raise RuntimeError("Google Drive asked for a confirmation the app can't give")
                um = re.search(r'name="uuid" value="([^"]+)"', page) or re.search(r"uuid=([\w-]+)", page)
                more = "&confirm=" + cm.group(1) + ("&uuid=" + um.group(1) if um else "")
                ctype, _ = _fetch_to(target + more, tmp, jid, opener)
        except urllib.error.HTTPError as e:
            # keep the message free of "HTTP Error 404" so a dead tracker file falls through
            # to the next version instead of stopping the whole download
            raise RuntimeError(f"the tracker link answered {e.code}")
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            raise RuntimeError(f"the tracker host refused the connection ({str(e)[-60:].strip()})")
        if "text/html" in ctype or not tmp.is_file() or tmp.stat().st_size < 20000:
            raise RuntimeError("the tracker link returned a page, not audio")
    ident = uuid.uuid4().hex[:8]
    out = work / (ident + ".mp3")
    r = _run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp),
              "-vn", "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", f"{CONFIG.get('bitrate', '320')}k", str(out)])
    if r.returncode != 0 or not out.exists() or out.stat().st_size < 10000:
        raise RuntimeError("the tracker file couldn't be turned into an MP3")
    try:
        tmp.unlink()
    except OSError:
        pass
    return {"id": ident, "title": "tracker file", "uploader": "", "webpage_url": url}


# ----------------------------------------------------------------------------- artist pictures
ART_IMG_DIR = Path.home() / ".unreleased_vault_artist_images"
_ART_IMG_LOCK = threading.Lock()
_ART_IMG_LAST = [0.0]
MUSIC_WORDS = re.compile(r"sing|rapper|musician|band|producer|songwriter|duo|group|dj|composer|"
                         r"record|artist|vocalist|mc\b", re.I)


def _wiki_artist_picture(name):
    """Portrait from Wikipedia. Only pages that read like a musician qualify."""
    url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(name.replace(" ", "_"), safe="")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=12) as r:
        d = json.loads(r.read())
    if d.get("type") not in ("standard", None):
        return None                      # disambiguation and list pages
    blob = (d.get("description") or "") + " " + (d.get("extract") or "")[:300]
    if not MUSIC_WORDS.search(blob):
        return None                      # same name, different kind of person
    src = (d.get("thumbnail") or {}).get("source")
    return re.sub(r"/\d+px-", "/500px-", src) if src else None


def _deezer_artist_picture(name):
    """Second try: Deezer's public API, exact name match only."""
    data = json.loads(_get("https://api.deezer.com/search/artist?" + urllib.parse.urlencode(
        {"q": name, "limit": 8}), timeout=12)).get("data") or []
    want = norm(name)
    comp = re.sub(r"[^a-z0-9]", "", want)
    hits = [d for d in data if norm(d.get("name") or "") == want] or \
           [d for d in data if re.sub(r"[^a-z0-9]", "", norm(d.get("name") or "")) == comp]
    if not hits:
        return None
    best = max(hits, key=lambda d: d.get("nb_fan") or 0)
    return best.get("picture_big") or best.get("picture_medium") or None


def artist_picture(name):
    """Cached artist photo path, or None. Misses are remembered for a week."""
    import hashlib
    key = hashlib.sha1(norm(name).encode()).hexdigest()[:20]
    ART_IMG_DIR.mkdir(parents=True, exist_ok=True)
    img, miss = ART_IMG_DIR / (key + ".img"), ART_IMG_DIR / (key + ".miss")
    try:
        if img.is_file() and img.stat().st_size > 1200:
            return img
        if miss.is_file() and time.time() - miss.stat().st_mtime < 7 * 86400:
            return None
    except OSError:
        pass
    with _ART_IMG_LOCK:   # one lookup at a time
        time.sleep(max(0.0, 0.25 - (time.time() - _ART_IMG_LAST[0])))
        _ART_IMG_LAST[0] = time.time()
        for find in (_wiki_artist_picture, _deezer_artist_picture):
            try:
                url = find(name)
                if not url:
                    continue
                data = urllib.request.urlopen(urllib.request.Request(
                    url, headers={"User-Agent": UA}), timeout=15).read()
                good = data[:3] == b"\xff\xd8\xff" or data[:4] in (b"\x89PNG", b"RIFF")
                if len(data) > 1200 and good:
                    img.write_bytes(data)
                    if miss.is_file():
                        miss.unlink()
                    return img
            except Exception as exc:
                print(f"  artist picture via {find.__name__} failed for {name!r}: {exc}")
        try:
            miss.write_bytes(b"")
        except OSError:
            pass
        return None


# ----------------------------------------------------------------------------- downloads
JOBS = {}
JOBS_LOCK = threading.Lock()
DL_POOL = ThreadPoolExecutor(max_workers=4)


def safe_name(s):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).strip(" .") or "Unknown"


def update_job(jid, **kw):
    with JOBS_LOCK:
        JOBS[jid].update(kw)
        job = dict(JOBS[jid])
    if kw.get("status") in ("done", "error") and job.get("url"):
        record_history(job)


import tempfile
import urllib.error


def _retry_fs(fn, *args, tries=15):
    """Windows: Spotify / antivirus / Explorer briefly lock files. Retry instead of failing."""
    for i in range(tries):
        try:
            return fn(*args)
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.5 + i * 0.3)


def _unique(dest):
    if not dest.exists():
        return dest
    n = 2
    while True:
        cand = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        if not cand.exists():
            return cand
        n += 1


def _fetch_art(info, out_path):
    """Download cover art ourselves; never fatal."""
    urls = []
    if info.get("thumbnail"):
        urls.append(info["thumbnail"])
    for t in reversed(info.get("thumbnails") or []):
        if t.get("url"):
            urls.append(t["url"])
    expanded = []
    for u in urls:
        if "-original." in u or "-t500x500." in u:
            expanded.append(u)
        expanded += [re.sub(r"-(large|t\d+x\d+|crop|original)\.", "-t500x500.", u), u]
    for u in dict.fromkeys(expanded):
        try:
            data = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=15).read()
            if len(data) > 1500 and (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"):
                out_path.write_bytes(data)
                return out_path
        except Exception:
            continue
    return None


def _guess_artist_song(info):
    title = (info.get("title") or "").strip()
    parts = [p.strip() for p in re.split(r"\s[-–—]\s", title, maxsplit=1)]
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1]
    return info.get("uploader") or "Unknown Artist", title or "Unknown"


def _tag_mp3(src, dst, title, artist, album, art):
    base = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    meta = ["-metadata", f"title={title}", "-metadata", f"artist={artist}",
            "-metadata", f"album_artist={artist}", "-metadata", f"album={album}", "-id3v2_version", "3"]
    if art:
        r = _run(base + ["-i", str(art), "-map", "0:a:0", "-map", "1:0", "-c:a", "copy", "-c:v", "mjpeg",
                         "-disposition:v", "attached_pic", "-metadata:s:v", "title=Album cover",
                         "-metadata:s:v", "comment=Cover (front)"] + meta + [str(dst)])
        if r.returncode == 0 and dst.exists() and dst.stat().st_size > 10000:
            return
    r = _run(base + ["-map", "0:a:0", "-c:a", "copy"] + meta + [str(dst)])
    if r.returncode != 0:
        raise RuntimeError("tagging failed: " + r.stderr.strip()[-200:])


FRIENDLY = [
    (r"DRM protected|DRM-protected|encrypted", "Protected official upload (can't be downloaded)"),
    (r"confirm your age|age-restricted|inappropriate for some users", "Age-restricted on YouTube"),
    (r"not a bot|Sign in to confirm", "YouTube wants a sign-in check right now. Try again in a while"),
    (r"Video unavailable|This video (has been removed|is private|is no longer available)", "Video was removed or made private"),
    (r"copyright", "Taken down for copyright"),
    (r"HTTP Error 404", "Track was removed or made private"),
    (r"geo|not available in your country", "Region-locked on SoundCloud"),
    (r"preview|snipped|Go\+|premium", "Go+ only. SoundCloud only gives a 30s preview"),
    (r"HTTP Error 429|Too Many Requests", "SoundCloud is rate-limiting. Try again in a minute"),
    (r"HTTP Error 401|HTTP Error 403", "SoundCloud refused access (private or deleted)"),
]
PERMANENT = re.compile(r"HTTP Error (401|403|404)|private|geo|country|Go\+|premium|Unsupported URL|DRM|encrypted|"
                       r"Video unavailable|confirm your age|age-restricted|copyright", re.I)


def friendly(msg):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg)).replace("ERROR: ", "")
    for rx, nice in FRIENDLY:
        if re.search(rx, msg, re.I):
            return nice
    return msg.strip()[:300]


MUSIC_APPS = {"spotify": "Spotify", "apple": "Apple Music"}


def apple_music_folder():
    """Where Apple Music picks songs up. Its own watched folders import by themselves; if neither
    is there, a plain folder you add once with Add Folder to Library."""
    home = Path.home()
    for p in (home / "Music" / "Apple Music" / "Media" / "Automatically Add to Music",
              home / "Music" / "iTunes" / "iTunes Media" / "Automatically Add to iTunes"):
        if p.is_dir():
            return str(p)
    return str(home / "Music" / "Unreleased Vault for Apple Music")


def app_folder(app):
    if app == "apple":
        return Path(CONFIG.get("apple_folder") or apple_music_folder()).expanduser()
    return Path(CONFIG["folder"]).expanduser()


def save_targets():
    """Every app a finished song is saved for. The first one is where the file is written;
    the rest get a copy."""
    picked = [a for a in (CONFIG.get("save_to") or []) if a in MUSIC_APPS] or ["spotify"]
    picked.sort(key=lambda a: a != "spotify")  # Spotify's folder stays the primary one
    return picked


def apps_state():
    """What the two app buttons show, and whether the pair would double up in Spotify."""
    picked = save_targets()
    apple = str(app_folder("apple"))
    clash = "spotify" in picked and "apple" in picked and spotify_can_see(apple, CONFIG.get("folder"))
    return {"apps": [{"id": a, "label": MUSIC_APPS[a], "on": a in picked, "folder": str(app_folder(a)),
                      "watched": a == "apple" and "Automatically Add" in apple} for a in MUSIC_APPS],
            "clash": clash,
            "clash_note": ("Apple Music's folder sits inside your Music folder, which Spotify also reads, "
                           "so every song would show up twice in Spotify.") if clash else ""}


def do_download(jid, url, artist=None, song=None):
    targets = save_targets()
    root = app_folder(targets[0])
    folder = root / safe_name(artist) if artist and CONFIG.get("subfolder_per_artist") else root
    folder.mkdir(parents=True, exist_ok=True)
    # Work in a private temp folder so Spotify never sees (or locks) half-finished files
    work = Path(tempfile.mkdtemp(prefix="scvault_"))

    def hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                pct = d.get("downloaded_bytes", 0) / total * 85
            else:
                fi, fc = d.get("fragment_index"), d.get("fragment_count")
                pct = fi / fc * 85 if fi and fc else 5
            update_job(jid, status="downloading", progress=round(pct, 1))
        elif d["status"] == "finished":
            update_job(jid, status="converting", progress=88)

    catcher = _ErrorCatcher()
    opts = {
        "format": "bestaudio[protocol=http][ext=mp3]/bestaudio[protocol^=http]/bestaudio/best",
        "outtmpl": str(work / "%(id)s.%(ext)s"),
        "quiet": True, "no_warnings": True, "noprogress": True,
        "progress_hooks": [hook],
        "retries": 10, "fragment_retries": 15, "extractor_retries": 3,
        "socket_timeout": 30, "concurrent_fragment_downloads": 3,
        "skip_unavailable_fragments": False,
        "ignoreerrors": "only_download",  # one bad track in a set doesn't kill the rest
        "logger": catcher,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                            "preferredquality": CONFIG.get("bitrate", "320")}],
    }
    loc = ffmpeg_location()
    if loc:
        opts["ffmpeg_location"] = loc

    last_err = None
    try:
        if own_fetch_worthy(url):
            update_job(jid, status="downloading", progress=3)
        info = _own_fetch(url, work, jid) if own_fetch_worthy(url) else None
        for attempt in range(0 if info else 3):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                if info:
                    break
            except Exception as exc:
                last_err = exc
                if PERMANENT.search(str(exc)):
                    break
                update_job(jid, status=f"retrying ({attempt + 2}/3)", progress=2)
                time.sleep(3 * (attempt + 1))
        if not info:
            raise last_err or RuntimeError(catcher.errors[-1] if catcher.errors else "download failed")

        is_set = info.get("_type") == "playlist"
        entries = [e for e in (info.get("entries") or []) if e] if is_set else [info]
        saved, failed, skipped = [], 0, 0
        for e in entries:
            src = work / f"{e.get('id')}.mp3"
            if not src.exists():
                failed += 1
                continue
            if artist and song and not is_set:
                a, t = artist, song
            else:
                a, t = _guess_artist_song(e)
                a = nice_case(artist or a)
                t = song_name(t, a) or t
            update_job(jid, status="tagging", progress=93)
            art = _fetch_art(e, work / f"{e.get('id')}.jpg")
            tagged = work / f"{e.get('id')}.final.mp3"
            _tag_mp3(src, tagged, t, a, f"{a} - Unreleased" if artist else (e.get("album") or a), art)
            if CONFIG.get("auto_trim"):
                update_job(jid, status="trimming", progress=96)
                try:
                    trim_file(tagged, backup=False)
                except Exception as exc:
                    print(f"  auto-trim failed for {t}: {exc}")
            dest = folder / (safe_name(f"{a} - {t}") + ".mp3")
            if dest.exists():
                skipped += 1
                saved.append(str(dest))
                continue
            _retry_fs(shutil.move, str(tagged), str(dest))
            saved.append(str(dest))
            for other in targets[1:]:
                try:
                    od = app_folder(other)
                    od = od / safe_name(a) if artist and CONFIG.get("subfolder_per_artist") else od
                    od.mkdir(parents=True, exist_ok=True)
                    copy = od / dest.name
                    if not copy.exists():
                        _retry_fs(shutil.copy2, str(dest), str(copy))
                except Exception as exc:
                    print(f"  couldn't also save to {MUSIC_APPS.get(other, other)}: {exc}")
        if not saved:
            raise RuntimeError(catcher.errors[-1] if catcher.errors else "nothing could be downloaded from this link")
        note = f" ({failed} track(s) in the set were unavailable)" if failed else ""
        if skipped:
            note += " (already in your folder)" if skipped == len(saved) == 1 else f" ({skipped} already in your folder)"
        update_job(jid, status="done", progress=100, files=saved, folder=str(folder),
                   title=((info.get("title") or url) if is_set else Path(saved[0]).stem) + note)
    except Exception as exc:
        update_job(jid, status="error", error=friendly(exc), raw_error=str(exc)[:300])
    finally:
        shutil.rmtree(work, ignore_errors=True)


TEMPORARY = re.compile(r"timed? ?out|getaddrinfo|Temporary failure|Connection(Reset|Aborted|Refused)|"
                       r"Remote end closed|HTTP Error (429|5\d\d)|IncompleteRead|ssl", re.I)


class _ErrorCatcher:
    """yt-dlp logger that keeps the real error text (ignoreerrors would otherwise swallow it)."""
    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        self.warnings = getattr(self, "warnings", [])[-20:] + [re.sub(r"\x1b\[[0-9;]*m", "", str(msg))]

    def error(self, msg):
        self.errors.append(re.sub(r"\x1b\[[0-9;]*m", "", str(msg)))
        print("  yt-dlp:", msg)


def download_with_fallback(jid, urls, artist=None, song=None):
    """Try the best version first; if it fails for a reason that won't change, use the next one."""
    tried = []
    for n, url in enumerate(urls):
        if n:
            update_job(jid, status=f"trying another version ({n + 1}/{len(urls)})", progress=1, url=url, error=None)
        do_download(jid, url, artist, song)
        with JOBS_LOCK:
            if jid not in JOBS:   # the list was cleared while this ran
                return
            job = dict(JOBS[jid])
        if job["status"] == "done":
            if n:
                update_job(jid, title=job.get("title", "") + (f"  (used another version: the best one couldn't be downloaded)" if n == 1
                                                               else f"  (used version {n + 1}: the first {n} couldn't be downloaded)"))
            return
        tried.append(job.get("error") or "failed")
        if TEMPORARY.search(job.get("raw_error") or ""):
            update_job(jid, status="error", error=f"Connection problem ({tried[-1]}). Use Retry failed in a bit.")
            return  # network hiccup: keep the best version and let Retry failed handle it later
    if len(tried) > 1:
        update_job(jid, status="error", error=f"None of the {len(tried)} versions could be downloaded: " + "; ".join(dict.fromkeys(tried)))


def queue_download(url, artist=None, song=None, title=None, alternatives=None):
    jid = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[jid] = {"id": jid, "url": url, "title": title or song or url, "status": "queued",
                     "progress": 0, "created": time.time(), "artist": artist, "song": song}
    urls = [url] + [u for u in (alternatives or []) if u and u != url][:6]
    DL_POOL.submit(download_with_fallback, jid, urls, artist, song)
    return jid


# ----------------------------------------------------------------------------- silence trimmer
import subprocess

TRIM_LOG = Path.home() / ".soundcloud_vault_trimmed.json"
_TRIM_LOCK = threading.Lock()


# ----------------------------------------------------------------------------- MP3 preview cache + preloading
def _preview_key(url):
    import hashlib
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def cached_mp3(url):
    """Finished preview file for this link (seekable), or None."""
    key = _preview_key(url)
    for ext in (".mp3", ".m4a"):
        p = PREVIEW_DIR / (key + ext)
        try:
            if p.stat().st_size > 20000:
                return p
        except OSError:
            pass
    return None


def _ytdlp_source(url, extra=None):
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 15,
            "format": "bestaudio[protocol^=http][ext=mp3]/bestaudio[protocol^=http][ext=m4a]/"
                      "bestaudio[protocol^=http]/bestaudio/best",
            "logger": _ErrorCatcher()}
    opts.update(extra or {})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    fmt = info if info.get("url") else (info.get("requested_formats") or [{}])[0]
    if not fmt.get("url"):
        raise RuntimeError("no audio stream")
    return {"src": fmt["url"], "headers": fmt.get("http_headers") or info.get("http_headers") or {},
            "progressive": (fmt.get("protocol") or "").startswith("http"), "ext": fmt.get("ext") or ""}


def _sc_source(url):
    """SoundCloud's own API: two quick requests instead of a full yt-dlp run. A plain MP3 stream
    ("progressive") can go straight to the player, already seekable."""
    for attempt in range(2):
        cid = client_id(refresh=attempt == 1)
        try:
            t = json.loads(_get("https://api-v2.soundcloud.com/resolve?" +
                                urllib.parse.urlencode({"url": url, "client_id": cid}), timeout=10))
            if is_protected(t):
                raise RuntimeError("This video is DRM protected")
            codings = [c for c in ((t.get("media") or {}).get("transcodings") or [])
                       if (c.get("format") or {}).get("protocol") in ("progressive", "hls") and c.get("url")]
            def rank(c):
                f = c["format"]
                mime = f.get("mime_type") or ""
                # a plain MP3 file first (direct + seekable), then AAC HLS (SoundCloud's main stream now),
                # then anything else; the old MP3 playlists ("audio/mpegurl") often answer 404 now
                return (f["protocol"] != "progressive", "mpegurl" in mime, bool(c.get("snipped")))
            q = {"client_id": cid}
            if t.get("track_authorization"):
                q["track_authorization"] = t["track_authorization"]
            for c in sorted(codings, key=rank):
                try:
                    j = json.loads(_get(c["url"] + ("&" if "?" in c["url"] else "?") + urllib.parse.urlencode(q), timeout=10))
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403):
                        raise
                    continue  # this stream type isn't offered for this track: try the next
                if j.get("url"):
                    prog = c["format"]["protocol"] == "progressive"
                    mime = c["format"].get("mime_type") or ""
                    return {"src": j["url"], "headers": {}, "progressive": prog,
                            "ext": "mp3" if prog and "mpeg" in mime else ""}
            raise RuntimeError("no audio stream")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and attempt == 0:
                continue
            raise


PROBE_LAST = {}


def _probe(src, headers, timeout=6):
    """Does the server actually hand out this audio link? (YouTube sometimes answers 403.)"""
    try:
        h = {k: v for k, v in (headers or {}).items() if k.lower() != "range"}
        h.setdefault("User-Agent", UA)
        with urllib.request.urlopen(urllib.request.Request(src + "&range=0-1023", headers=h), timeout=timeout) as r:
            r.read(1024)
            PROBE_LAST.update(status=r.status, error=None)
            return r.status in (200, 206)
    except urllib.error.HTTPError as e:
        PROBE_LAST.update(status=e.code, error=str(e)[:200])
        return e.code == 416  # range not satisfiable still means the file is there
    except Exception as e:
        PROBE_LAST.update(status=None, error=f"{type(e).__name__}: {str(e)[:200]}")
        return False


# YouTube hands different apps different audio links, and refuses some of them (403). The first
# way that works is remembered, so later songs skip the ways that don't.
YT_WAYS = [
    (None, "bestaudio[protocol^=http][ext=m4a]/bestaudio[protocol^=http]/bestaudio"),  # audio only, smallest
    (["android", "mweb"], "bestaudio[protocol^=http]/best[protocol^=http]/best"),
    (["web_embedded", "mweb", "android"], "bestaudio/best"),
]
YT_WAY = [0]
YT_BOT_UNTIL = [0.0]        # YouTube is asking this connection to prove it isn't a bot
YT_BOT_MSG = "YouTube is asking this connection to prove it isn't a bot, so YouTube uploads can't be played right now"


def youtube_blocked():
    return time.time() < YT_BOT_UNTIL[0]


# YouTube starts asking this connection to "prove you're not a bot" when it's asked too often, so
# the app keeps its own hourly budget. Playing a song you clicked always comes before background
# searching, which is cut off first.
YT_RECENT = collections.deque()
YT_BUDGET = {"search": 90, "play": 150}
_YT_BUDGET_LOCK = threading.Lock()


def yt_budget(kind="search", take=True):
    """True if YouTube may be asked once more this hour (searches get the smaller share)."""
    with _YT_BUDGET_LOCK:
        now = time.time()
        while YT_RECENT and now - YT_RECENT[0] > 3600:
            YT_RECENT.popleft()
        if len(YT_RECENT) >= YT_BUDGET.get(kind, 90):
            return False
        if take:
            YT_RECENT.append(now)
        return True


def yt_budget_left(kind="search"):
    with _YT_BUDGET_LOCK:
        return max(0, YT_BUDGET.get(kind, 90) - len(YT_RECENT))


def mark_youtube_blocked(minutes=45):
    """Stop asking YouTube for a while: more requests make the block last longer."""
    first = not youtube_blocked()
    YT_BOT_UNTIL[0] = time.time() + minutes * 60
    if first:
        print(f"  {YT_BOT_MSG}. Leaving YouTube alone for {minutes} minutes; SoundCloud still works.")


def _yt_one(url, way):
    clients, fmt = YT_WAYS[way]
    extra = {"format": fmt}
    if clients:
        extra["extractor_args"] = {"youtube": {"player_client": list(clients)}}
    info = _ytdlp_source(url, extra)
    info["youtube"] = True
    q = urllib.parse.parse_qs(urllib.parse.urlparse(info["src"]).query)
    info["clen"] = int((q.get("clen") or ["0"])[0] or 0)
    info["mime"] = (q.get("mime") or ["audio/mp4"])[0]
    info["way"] = way
    # YouTube serves these links in pieces (&range=…), the way its own apps ask for them;
    # /api/yt passes them through like that. A link it won't serve at all is no use.
    info["ok"] = bool(info["clen"]) and _probe(info["src"], info["headers"])
    return info


def _yt_source(url):
    if youtube_blocked():
        raise RuntimeError(YT_BOT_MSG)
    if not yt_budget("play"):
        raise RuntimeError("The app has used its hourly YouTube allowance (it keeps YouTube from "
                           "blocking this connection). SoundCloud still works; try again later")
    tried, last = [], None
    order = [YT_WAY[0]] + [i for i in range(len(YT_WAYS)) if i != YT_WAY[0]]
    for way in order:
        try:
            info = _yt_one(url, way)
        except Exception as exc:
            tried.append(f"way {way}: {str(exc)[:60]}")
            if re.search(r"not a bot|Sign in to confirm you", str(exc), re.I):
                mark_youtube_blocked()
                raise RuntimeError(YT_BOT_MSG)
            if "age" in str(exc).lower() or "private" in str(exc).lower() or "removed" in str(exc).lower():
                raise
            last = exc
            continue
        if info["ok"]:
            if YT_WAY[0] != way:
                YT_WAY[0] = way
                print(f"  YouTube: using audio source #{way + 1} from now on")
            return info
        tried.append(f"way {way}: YouTube refused the link")
        last = last or RuntimeError("YouTube refused the link")
    print("  YouTube audio: " + "; ".join(tried))
    if all("refused the link" in t for t in tried):
        mark_youtube_blocked(20)  # every way refused: YouTube isn't serving this connection
    if isinstance(last, Exception) and not isinstance(last, RuntimeError):
        raise last
    raise RuntimeError("YouTube refused this upload's audio")


def yt_local_url(url):
    return f"http://{HOST}:{PORT}/api/yt?url=" + urllib.parse.quote(url, safe="")


def download_preview(url):
    """Let yt-dlp download the audio itself into the preview cache (handles YouTube's extra checks
    and throttling that a plain link can't). Returns the file path."""
    done = cached_mp3(url)
    if done:
        return done
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    key = _preview_key(url)
    opts = {"quiet": True, "no_warnings": True, "socket_timeout": 25, "outtmpl": str(PREVIEW_DIR / (key + ".%(ext)s")),
            "format": "bestaudio[ext=m4a]/bestaudio/best", "logger": _ErrorCatcher(),
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]}
    loc = ffmpeg_location()
    if loc:
        opts["ffmpeg_location"] = loc
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    done = cached_mp3(url)
    if not done:
        raise RuntimeError("couldn't get audio")
    return done


_SRC = {}                 # url -> (time, info)
_SRC_INFLIGHT = {}        # url -> Event while someone is already looking it up
_SRC_LOCK = threading.Lock()
USER_WAITING = [0]        # >0 while the person is waiting for a song to start: background work pauses


_SRC_FAIL = {}            # url -> (time, error): don't hammer links that can't work (age-restricted, removed)


def get_source(url, for_user=False):
    """Audio stream of a link (remembered ~15 min; one lookup at a time per link)."""
    while True:
        with _SRC_LOCK:
            hit = _SRC.get(url)
            if hit and time.time() - hit[0] < 900:
                return hit[1]
            bad = _SRC_FAIL.get(url)
            if bad and time.time() - bad[0] < 600:
                raise RuntimeError(bad[1])
            ev = _SRC_INFLIGHT.get(url)
            if not ev:
                ev = _SRC_INFLIGHT[url] = threading.Event()
                break
        ev.wait(60)  # someone (preloading) is already on it: use their answer
        with _SRC_LOCK:
            if url in _SRC and time.time() - _SRC[url][0] < 900:
                return _SRC[url][1]
            if _SRC_INFLIGHT.get(url) is ev:
                _SRC_INFLIGHT.pop(url, None)
    if for_user:
        USER_WAITING[0] += 1
    try:
        low = url.lower()
        info = None
        if "soundcloud.com/" in low:
            try:
                info = _sc_source(url)
            except Exception as exc:
                if "DRM" in str(exc):
                    raise
                print(f"  SoundCloud direct lookup failed ({str(exc)[:80]}); using yt-dlp")
        if info is None:
            info = _yt_source(url) if ("youtube.com/" in low or "youtu.be/" in low) else _ytdlp_source(url)
        info.setdefault("ok", True)
        with _SRC_LOCK:
            _SRC[url] = (time.time(), info)
            _SRC_FAIL.pop(url, None)
        return info
    except Exception as exc:
        with _SRC_LOCK:
            _SRC_FAIL[url] = (time.time(), str(exc)[:300])
        raise
    finally:
        if for_user:
            USER_WAITING[0] -= 1
        with _SRC_LOCK:
            _SRC_INFLIGHT.pop(url, None)
        ev.set()


def background_pause(limit=2.0):
    """Background work (search, scan) briefly yields while the person is waiting for a song to
    start. Kept short: a dozen parallel search workers each stalling here for 20s froze searches."""
    end = time.time() + limit
    while USER_WAITING[0] > 0 and time.time() < end:
        time.sleep(0.05)


def audio_source(url):
    """(stream url, http headers) of a link's audio. Raises on protected/removed uploads."""
    info = get_source(url)
    return info["src"], info["headers"]


def convert_mp3(url, src, hdrs, sink=None):
    """ffmpeg the stream to MP3, saving it to the preview cache; `sink(chunk)` also gets every chunk."""
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    if hdrs:
        cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())]
    cmd += ["-i", src, "-vn", "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", "pipe:1"]
    flags = 0x08000000 if sys.platform.startswith("win") else 0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags)
    key = _preview_key(url)
    part = PREVIEW_DIR / f"{key}.{uuid.uuid4().hex[:6]}.part"
    with open(part, "wb") as out:
        while True:
            chunk = proc.stdout.read(16384)
            if not chunk:
                break
            out.write(chunk)
            if sink:
                sink(chunk)
    proc.wait()
    done = PREVIEW_DIR / f"{key}.mp3"
    try:
        if proc.returncode == 0 and part.stat().st_size > 20000 and not done.exists():
            os.replace(part, done)
        else:
            part.unlink()
    except OSError:
        pass
    return done if done.exists() else None


import heapq
_PRELOAD = {}            # url -> "queued" | "loading" | "ready" | "failed"
_PRELOAD_LOCK = threading.Lock()
_PRELOAD_Q = []          # (priority, seq, url): front requests (on screen / just played) go first
_PRELOAD_SEQ = [0]
_PRELOAD_WAKE = threading.Event()
PRELOAD_WORKERS = 3
PREVIEW_CACHE_MB = 6000  # oldest previews are removed past this


def _preload_worker():
    while True:
        _PRELOAD_WAKE.wait()
        with _PRELOAD_LOCK:
            if not _PRELOAD_Q:
                _PRELOAD_WAKE.clear()
                continue
            _, _, url = heapq.heappop(_PRELOAD_Q)
            if _PRELOAD.get(url) != "queued":
                continue
            _PRELOAD[url] = "loading"
        background_pause()
        ok = bool(cached_mp3(url))
        if not ok:
            try:
                info = get_source(url)
                if info.get("youtube") and info.get("ok"):
                    ok = bool(convert_mp3(url, yt_local_url(url), {}))
                else:
                    ok = bool(convert_mp3(url, info["src"], info["headers"])) if info.get("ok", True) else bool(download_preview(url))
            except Exception as exc:
                print(f"  preload failed for {url}: {exc}")
        with _PRELOAD_LOCK:
            _PRELOAD[url] = "ready" if ok else "failed"
        _trim_preview_cache()


for _ in range(PRELOAD_WORKERS):
    threading.Thread(target=_preload_worker, daemon=True).start()


def preload(urls, front=False):
    """Get MP3s of these links ready in the background so they play instantly and can be skipped
    through. front=True (songs on screen / most popular): ahead of everything already waiting,
    newest first. Otherwise in the order given, after the front ones."""
    added = 0
    with _PRELOAD_LOCK:
        for i, u in enumerate(urls):
            if not u:
                continue
            st = _PRELOAD.get(u)
            if st in ("loading", "ready"):
                continue
            if cached_mp3(u):
                _PRELOAD[u] = "ready"
                continue
            if st == "queued" and not front:
                continue
            _PRELOAD_SEQ[0] += 1
            prio = (0, -_PRELOAD_SEQ[0] * 10000 + i) if front else (1, _PRELOAD_SEQ[0] * 10000 + i)
            heapq.heappush(_PRELOAD_Q, (prio, _PRELOAD_SEQ[0], u))  # a re-queued url's old entry is skipped later
            _PRELOAD[u] = "queued"
            added += 1
    if added:
        _PRELOAD_WAKE.set()
    return added


def preload_state(urls):
    out = {}
    for u in urls:
        st = _PRELOAD.get(u)
        if st != "ready" and cached_mp3(u):
            st = "ready"
        if st:
            out[u] = st
    return out


def _trim_preview_cache():
    try:
        files = sorted((p for p in PREVIEW_DIR.glob("*") if p.suffix in (".mp3", ".m4a")),
                       key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and total > PREVIEW_CACHE_MB * 2**20:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink()
    except OSError:
        pass



def ffmpeg_exe():
    return shutil.which("ffmpeg") or ffmpeg_location() or "ffmpeg"


def _run(args):
    flags = 0x08000000 if sys.platform.startswith("win") else 0  # CREATE_NO_WINDOW
    return subprocess.run(args, capture_output=True, text=True, errors="replace", creationflags=flags)


def _trim_log():
    try:
        return json.loads(TRIM_LOG.read_text())
    except Exception:
        return {}


def _mark_trimmed(path):
    with _TRIM_LOCK:
        log = _trim_log()
        log[str(path)] = os.path.getmtime(path)
        try:
            TRIM_LOG.write_text(json.dumps(log))
        except Exception:
            pass


def detect_pauses(path, min_pause=None, db=None):
    """Return (duration, [(start, end), ...]) of silences >= min_pause seconds."""
    min_pause = float(min_pause or CONFIG.get("min_pause", 4))
    db = float(db if db is not None else CONFIG.get("silence_db", -45))
    r = _run([ffmpeg_exe(), "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0",
              "-af", f"silencedetect=noise={db}dB:d={min_pause}", "-f", "null", "-"])
    err = r.stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", err)]
    if len(ends) < len(starts):  # silence runs to the end of the file
        ends.append(dur)
    return dur, [(max(0.0, a), b) for a, b in zip(starts, ends) if b - a >= min_pause]


def keep_segments(dur, pauses, gap):
    """Turn silences into the audio ranges to keep, leaving `gap` seconds of each pause."""
    segs, cur = [], 0.0
    for a, b in pauses:
        lead = a <= 0.05
        tail = b >= dur - 0.05
        if lead:
            cur = max(cur, b - 0.15)            # start just before the music
            continue
        if tail:
            segs.append((cur, min(dur, a + 0.6)))  # end shortly after the music
            cur = None
            break
        half = gap / 2
        segs.append((cur, a + half))
        cur = b - half
    if cur is not None:
        segs.append((cur, dur))
    return [(round(x, 3), round(y, 3)) for x, y in segs if y - x > 0.05]


def scan_folder(min_pause=None, db=None):
    root = Path(CONFIG["folder"]).expanduser()
    files = sorted(f for f in root.rglob("*.mp3") if f.stat().st_size > 20000 and ".trimming" not in f.name)
    log = _trim_log()

    def one(f):
        try:
            dur, pauses = detect_pauses(f, min_pause, db)
        except Exception as exc:
            return {"path": str(f), "name": f.name, "error": str(exc)}
        removable = sum(b - a for a, b in pauses) - CONFIG.get("keep_gap", 0.8) * len(pauses)
        return {"path": str(f), "name": str(f.relative_to(root)), "duration": round(dur, 1),
                "pauses": [[round(a, 1), round(b, 1)] for a, b in pauses],
                "removable": round(max(0, removable), 1),
                "trimmed_before": log.get(str(f)) == os.path.getmtime(f)}

    with ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 4))) as pool:
        res = list(pool.map(one, files))
    return {"folder": str(root), "total": len(files),
            "files": sorted(res, key=lambda r: -(r.get("removable") or 0))}


def trim_file(path, min_pause=None, db=None, gap=None, backup=True):
    """Cut long pauses out of one MP3. Original is moved to the backup folder.
    Returns seconds removed (0 if nothing to cut)."""
    path = Path(path)
    gap = float(gap if gap is not None else CONFIG.get("keep_gap", 0.8))
    dur, pauses = detect_pauses(path, min_pause, db)
    if not pauses or not dur:
        return 0.0
    segs = keep_segments(dur, pauses, gap)
    if not segs:
        return 0.0
    expr = "+".join(f"between(t,{a},{b})" for a, b in segs)
    work = Path(tempfile.mkdtemp(prefix="scvtrim_"))
    try:
        out = work / "out.mp3"
        br = CONFIG.get("bitrate", "320")
        base = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(path)]
        audio = ["-af", f"aselect='{expr}',asetpts=N/SR/TB", "-c:a", "libmp3lame", "-b:a", f"{br}k",
                 "-map_metadata", "0", "-id3v2_version", "3"]
        r = _run(base + ["-map", "0:a:0", "-map", "0:v?", "-c:v", "copy", "-disposition:v", "attached_pic"] + audio + [str(out)])
        if r.returncode != 0 or not out.exists():  # retry without cover art stream
            r = _run(base + ["-map", "0:a:0"] + audio + [str(out)])
        if r.returncode != 0 or not out.exists() or out.stat().st_size < 10000:
            raise RuntimeError(r.stderr.strip()[-300:] or "ffmpeg failed")
        if backup:
            backup_root = Path(CONFIG.get("backup_folder") or DEFAULT_BACKUP).expanduser()
            if spotify_can_see(backup_root, CONFIG.get("folder")):
                backup_root = Path(DEFAULT_BACKUP)
            try:
                rel = path.relative_to(Path(CONFIG["folder"]).expanduser())
            except ValueError:
                rel = Path(path.name)
            dest = _unique(backup_root / rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _retry_fs(shutil.copy2, str(path), str(dest))
        _retry_fs(shutil.move, str(out), str(path.with_name(path.stem + ".trimming.tmp")))
        _retry_fs(os.replace, str(path.with_name(path.stem + ".trimming.tmp")), str(path))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if backup:
        _mark_trimmed(path)
    return round(max(0.0, sum(b - a for a, b in pauses) - gap * len(pauses)), 1)


def do_trim(jid, paths):
    done, saved, errors = 0, 0.0, []
    for p in paths:
        try:
            saved += trim_file(p)
        except Exception as exc:
            errors.append(f"{Path(p).name}: {exc}")
        done += 1
        update_job(jid, status="trimming", progress=round(done / len(paths) * 100, 1))
    update_job(jid, status="error" if errors and len(errors) == len(paths) else "done", progress=100,
               title=f"Trimmed {len(paths) - len(errors)} file(s), removed {saved:.0f}s of silence",
               error="; ".join(errors)[:400] if errors else None)


def queue_trim(paths):
    jid = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[jid] = {"id": jid, "title": f"Trimming {len(paths)} file(s)…", "status": "queued",
                     "progress": 0, "created": time.time()}
    DL_POOL.submit(do_trim, jid, paths)
    return jid


# ----------------------------------------------------------------------------- library + history
HISTORY_PATH = Path.home() / ".soundcloud_vault_history.json"
_HIST_LOCK = threading.Lock()


QUALIFIERS = re.compile(r"\b(original|og|v\d|version|remaster(ed)?|cdq|hq|lq|final|mix|master)\b")


@functools.lru_cache(maxsize=16384)
def libkey(name):
    k = norm(name.replace("\u2019", "'").replace("'", ""))
    k2 = re.sub(r"\s+", " ", QUALIFIERS.sub(" ", k)).strip()
    return k2 or k


_LIB = {"at": 0.0, "root": None, "names": {}, "memo": {}}
_LIB_LOCK = threading.Lock()


ARTISTS_CACHE = Path.home() / ".unreleased_vault_artists.json"
AUDIO_EXT = (".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac")
NOT_ARTISTS = {"artists", "home", "leaks", "login", "signup", "about", "terms", "privacy",
               "library", "chat", "requests", "leaderboards", "search", "settings"}


def artist_directory(max_age=86400):
    """Artists that have a community tracker, with how many songs each one lists. Read once a day
    from the public A-Z directory and kept on disk, so the browse page opens instantly."""
    try:
        data = json.loads(ARTISTS_CACHE.read_text(encoding="utf-8"))
        if time.time() - data.get("at", 0) < max_age and data.get("artists"):
            return data["artists"]
    except Exception:
        pass
    out, seen = [], set()
    try:
        html = _get("https://www.unreleased.world/artists", timeout=25, headers={
            "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9", "Connection": "close"})
        for slug, inner in re.findall(r'href="/([a-z0-9][a-z0-9-]*)"[^>]*>(.*?)</a>', html, re.S):
            if slug in seen or slug in NOT_ARTISTS:
                continue
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>|&[a-z#0-9]+;", " ", inner)).strip()
            m = re.search(r"([\d,]+)\s+tracks?$", text)
            songs = int(m.group(1).replace(",", "")) if m else 0
            name = re.sub(r"^\d+\s+", "", re.sub(r"\s+[\d,]+\s+tracks?$", "", text)).strip()
            if not name or len(name) > 60:
                continue
            seen.add(slug)
            out.append({"slug": slug, "name": name, "songs": songs})
        out.sort(key=lambda x: -x["songs"])
        if len(out) > 50:
            ARTISTS_CACHE.write_text(json.dumps({"at": time.time(), "artists": out}), encoding="utf-8")
    except Exception as exc:
        print("  artist list unavailable:", exc)
        return []
    return out


def artist_key(name):
    """A name with case, punctuation and spacing thrown away, so "Pz'" and "Pz" match."""
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def same_artist(a, b):
    """True when two keys look like one name typed two ways ("destroylonely"/"destroylonley").
    Short names are left alone: at 5 characters or fewer, one letter apart is usually two artists."""
    if a == b:
        return True
    if min(len(a), len(b)) < 6 or abs(len(a) - len(b)) > 2:
        return False
    if re.sub(r"\d", "", a) == re.sub(r"\d", "", b):
        return False  # they differ only in numbers ("Diamond" / "Diamond2"): different artists
    return SequenceMatcher(None, a, b).ratio() >= 0.9


def merge_artists(counts):
    """Fold spellings of the same artist together, keeping whichever spelling most files use."""
    groups = []
    for name, n in sorted(counts.items(), key=lambda x: (-x[1], x[0].lower())):
        key = artist_key(name)
        for g in groups:
            if same_artist(g["key"], key):
                g["names"][name] = g["names"].get(name, 0) + n
                break
        else:
            groups.append({"key": key, "names": {name: n}})
    out = []
    for g in groups:
        best = max(g["names"].items(), key=lambda x: (x[1], len(x[0])))[0]
        out.append({"name": best, "songs": sum(g["names"].values()),
                    "also": sorted(n for n in g["names"] if n != best)})
    return sorted(out, key=lambda x: (-x["songs"], x["name"].lower()))


def library_artists():
    """Artists you already have songs from, read from 'Artist - Song.mp3' file names."""
    counts = {}
    try:
        for p in Path(CONFIG["folder"]).expanduser().rglob("*"):
            if p.suffix.lower() in AUDIO_EXT and " - " in p.stem:
                name = p.stem.split(" - ", 1)[0].strip()
                if name:
                    counts[name] = counts.get(name, 0) + 1
    except OSError:
        pass
    return merge_artists(counts)


def remember_artist(name):
    if not name:
        return
    recent = [a for a in (CONFIG.get("recent_artists") or []) if norm(a) != norm(name)]
    CONFIG["recent_artists"] = ([name] + recent)[:24]
    save_config(CONFIG)


def library_index(max_age=4.0):
    """Normalised song names already in the Spotify folder (from 'Artist - Song.mp3').
    Cached for a few seconds: the live song list asks for it many times a second."""
    root = str(Path(CONFIG["folder"]).expanduser())
    with _LIB_LOCK:
        if _LIB["root"] == root and time.time() - _LIB["at"] < max_age:
            return _LIB["names"]
    names = _scan_library()
    with _LIB_LOCK:
        if names != _LIB["names"]:
            _LIB["memo"] = {}
        _LIB.update(at=time.time(), root=root, names=names)
    return names


def _scan_library():
    root = Path(CONFIG["folder"]).expanduser()
    names = {}
    for f in root.rglob("*.mp3"):
        if ".trimming" in f.name or ".temp" in f.name:
            continue
        stem = re.sub(r"\s\(\d+\)$", "", f.stem)
        song = stem.split(" - ", 1)[1] if " - " in stem else stem
        names.setdefault(libkey(song), str(f))
    return names


def lib_lookup(name, lib):
    """Path of the matching file in the library, or None (remembered per library state)."""
    memo = _LIB["memo"] if lib is _LIB["names"] else None
    if memo is not None and name in memo:
        return memo[name]
    found = _lib_lookup(name, lib)
    if memo is not None:
        memo[name] = found
    return found


def _lib_lookup(name, lib):
    k = libkey(name)
    if not k:
        return None
    if k in lib:
        return lib[k]
    for x in lib:  # "switching lanes" vs "pi erre bourne switching lanes"
        short, long_ = (k, x) if len(k) <= len(x) else (x, k)
        if len(short.split()) >= 2 and f" {short} " in f" {long_} ":
            return lib[x]
    for x in lib:
        if abs(len(x) - len(k)) < 6 and SequenceMatcher(None, k, x).ratio() >= 0.9:
            return lib[x]
    return None


def in_library(name, lib):
    return lib_lookup(name, lib) is not None


def load_history():
    try:
        return json.loads(HISTORY_PATH.read_text())
    except Exception:
        return []


def record_history(job):
    keep = {k: job.get(k) for k in ("id", "url", "artist", "song", "title", "status", "error", "created")}
    with _HIST_LOCK:
        hist = [h for h in load_history() if h.get("id") != keep["id"]]
        hist.append(keep)
        try:
            HISTORY_PATH.write_text(json.dumps(hist[-1000:], indent=1))
        except Exception:
            pass


def failed_items():
    """Latest attempt per URL that ended in a retryable error."""
    latest = {}
    for h in load_history():
        latest[h.get("url")] = h
    lib = library_index()
    return [h for h in latest.values()
            if not (h.get("song") and in_library(h["song"], lib))
            and h.get("status") == "error" and not PERMANENT.search(h.get("error") or "")
            and "removed or made private" not in (h.get("error") or "")
            and "Region-locked" not in (h.get("error") or "") and "Go+" not in (h.get("error") or "")
            and "Protected" not in (h.get("error") or "") and "DRM" not in (h.get("error") or "")
            and h.get("error") != "download failed"]  # old entries: almost all were protected uploads


SC_URL = re.compile(r"https?://[^\s<>\"']+", re.I)  # any link yt-dlp understands (YouTube, SoundCloud, …)


# ----------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # keep connections open: the page polls once a second

    def log_message(self, *a):
        pass

    def send_response(self, code, message=None):
        # a 3xx carries no body; HTTP/1.1 needs Content-Length: 0 or the browser waits for one
        self._no_body = 300 <= code < 400
        super().send_response(code, message)

    def end_headers(self):
        if getattr(self, "_no_body", False):
            self.send_header("Content-Length", "0")
        super().end_headers()

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        gz = len(data) > 16384 and "gzip" in (self.headers.get("Accept-Encoding") or "") and \
            not ctype.startswith(("audio/", "image/", "video/"))
        if gz:  # big song lists compress ~10x
            import gzip
            data = gzip.compress(data, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True  # the window closed or reloaded mid-answer: nothing to do

    def _json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _preview(self, url):
        low = url.lower()
        if "archive.org/download/" in low and re.search(r"\.(mp3|m4a|ogg|wav|flac)$", low):
            self.send_response(302)  # direct audio file: the browser can play it as-is
            self.send_header("Location", url)
            self.end_headers()
            return
        if not ("youtube.com/" in low or "youtu.be/" in low):
            return self._mp3(url)  # SoundCloud etc.: converted to MP3 on the fly, plays right away
        done = cached_mp3(url)
        if done:  # already preloaded: the finished file (instant, seekable)
            self.send_response(302)
            self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(done)))
            self.end_headers()
            return
        try:
            info = get_source(url, for_user=True)
            if info.get("youtube") and info.get("ok"):
                self.send_response(302)  # streamed through /api/yt in chunks: plays at once, seekable
                self.send_header("Location", "/api/yt?url=" + urllib.parse.quote(url, safe=""))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            if not info.get("ok", True):
                USER_WAITING[0] += 1
                try:
                    path = download_preview(url)
                finally:
                    USER_WAITING[0] -= 1
                self.send_response(302)
                self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(path)))
                self.end_headers()
                return
        except Exception as exc:
            return self._send(502, {"error": friendly(exc)})
        self.send_response(302)
        self.send_header("Location", info["src"])
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _yt(self, url):
        """Pass a YouTube audio stream through in chunks (YouTube refuses one-piece requests now).
        Honours the player's Range requests, so it starts at once and can be skipped through."""
        done = cached_mp3(url)
        if done:
            self.send_response(302)
            self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(done)))
            self.end_headers()
            return
        internal = "Lavf" in (self.headers.get("User-Agent") or "")  # our own ffmpeg (preloading), not the person
        try:
            info = get_source(url, for_user=not internal)
        except Exception as exc:
            return self._send(502, {"error": friendly(exc)})
        total = info.get("clen") or 0
        if not total:
            return self._send(502, {"error": "no audio length from YouTube"})
        start, end = 0, total - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and m.group(1):
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), total - 1)
        if start >= total:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.end_headers()
            return

        def fetch(lo, hi):
            hdrs = {k: v for k, v in (info.get("headers") or {}).items() if k.lower() != "range"}
            req = urllib.request.Request(info["src"] + f"&range={lo}-{hi}", headers=hdrs)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()

        # get the first piece before answering, re-doing the lookup if YouTube refuses the link
        first = None
        for attempt in range(2):
            try:
                first = fetch(start, min(start + 256 * 1024 - 1, end))
                break
            except urllib.error.HTTPError as e:
                if e.code != 403 or attempt:
                    break
                with _SRC_LOCK:
                    _SRC.pop(url, None)
                    _SRC_FAIL.pop(url, None)
                try:
                    info = get_source(url, for_user=not internal)
                except Exception:
                    break
            except Exception:
                break
        if not first:
            print(f"  YouTube refused the audio for {url}")
            return self._send(502, {"error": "YouTube refused this upload's audio"})
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", (info.get("mime") or "audio/mp4").split(";")[0])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        data, pos, chunk = first, start, 512 * 1024
        while True:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionError, OSError):
                break  # player closed or jumped elsewhere
            pos += len(data)
            if pos > end:
                break
            stop = min(pos + chunk - 1, end)
            data = None
            for attempt in range(2):
                try:
                    data = fetch(pos, stop)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 403 and attempt == 0:  # link expired mid-song: look it up again
                        with _SRC_LOCK:
                            _SRC.pop(url, None)
                        try:
                            info = get_source(url)
                            continue
                        except Exception:
                            pass
                    print(f"  YouTube stream stopped for {url}: {e}")
                    break
                except Exception as e:
                    print(f"  YouTube stream stopped for {url}: {e}")
                    break
            if not data:
                break
            chunk = min(chunk * 2, 2 * 1024 * 1024)
        self.close_connection = True

    def _mp3(self, url):
        """Play any link as an MP3: starts in a second or two, and the finished MP3 is kept so
        replays are instant and seekable. Nothing opens on SoundCloud's own player."""
        done = cached_mp3(url)
        if done:
            self.send_response(302)
            self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(done)))
            self.end_headers()
            return
        if is_direct_audio(url):
            self.send_response(302)          # a plain file: let the player read it directly
            self.send_header("Location", url)
            self.end_headers()
            return
        if OWN_HOSTS_RX.search(url):   # any tracker-file host the app fetches itself: get it, cache it as MP3
            work = Path(tempfile.mkdtemp(prefix="scvdrive_"))
            try:
                info = _own_fetch(url, work)
                PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
                dest = PREVIEW_DIR / (_preview_key(url) + ".mp3")
                os.replace(work / (info["id"] + ".mp3"), dest)
            except Exception as exc:
                shutil.rmtree(work, ignore_errors=True)
                return self._send(502, {"error": friendly(exc)})
            shutil.rmtree(work, ignore_errors=True)
            self.send_response(302)
            self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(dest)))
            self.end_headers()
            return
        try:
            info = get_source(url, for_user=True)
            if info.get("youtube") and info.get("ok"):
                self.send_response(302)
                self.send_header("Location", "/api/yt?url=" + urllib.parse.quote(url, safe=""))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            if not info.get("ok", True):
                path = download_preview(url)
                self.send_response(302)
                self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(path)))
                self.end_headers()
                return
        except Exception as exc:
            return self._send(502, {"error": friendly(exc)})
        if info["progressive"] and info["ext"] == "mp3" and not info["headers"] and "nodirect=1" not in self.path:
            # a plain MP3 file: the player can stream it directly, seekable from the start
            self.send_response(302)
            self.send_header("Location", info["src"])
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        src, hdrs = info["src"], info["headers"]
        state = {"ok": True}

        def to_client(chunk):
            if state["ok"]:
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionError, OSError):
                    state["ok"] = False  # player closed: keep saving so the next play is instant
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        with _PRELOAD_LOCK:  # so preloading doesn't fetch the same song a second time meanwhile
            _PRELOAD[url] = "loading"
        done = None
        try:
            done = convert_mp3(url, src, hdrs, to_client)
        finally:
            with _PRELOAD_LOCK:
                _PRELOAD[url] = "ready" if done else "failed"
        self.close_connection = True

    def _preview_cached(self, url):
        import hashlib
        cache = PREVIEW_DIR
        cache.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(url.encode()).hexdigest()[:16]
        have = [p for p in cache.glob(key + ".*") if p.suffix in (".m4a", ".mp3")]
        if not have:
            opts = {"quiet": True, "no_warnings": True, "socket_timeout": 25, "outtmpl": str(cache / (key + ".%(ext)s")),
                    "format": "bestaudio[ext=m4a]/bestaudio/best",
                    "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]}
            loc = ffmpeg_location()
            if loc:
                opts["ffmpeg_location"] = loc
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.extract_info(url, download=True)
            except Exception as exc:
                return self._send(502, {"error": friendly(exc)})
            have = [p for p in cache.glob(key + ".*") if p.suffix in (".m4a", ".mp3")]
            if not have:
                return self._send(502, {"error": "couldn't get audio"})
        self.send_response(302)
        self.send_header("Location", "/api/stream?path=" + urllib.parse.quote(str(have[0])))
        self.end_headers()

    def _stream(self, raw_path):
        try:
            p = Path(urllib.parse.unquote(raw_path)).resolve()
            allowed = [Path(x).expanduser().resolve() for x in
                       (CONFIG["folder"], CONFIG.get("backup_folder") or DEFAULT_BACKUP,
                        CONFIG.get("duplicates_folder") or DEFAULT_DUPES)] + [PREVIEW_DIR.resolve()]
            if p.suffix.lower() not in (".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac") or not p.is_file() or \
                    not any(p == a or a in p.parents for a in allowed):
                return self._send(403, {"error": "not allowed"})
            size = p.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range")
            m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else end
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", {".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav", ".ogg": "audio/ogg",
                                              ".opus": "audio/ogg", ".aac": "audio/aac"}.get(p.suffix.lower(), "audio/mp4"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            with open(p, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # browser stopped / seeked

    def do_GET(self):
        if self.path == "/api/license":
            st = license_gate()
            st["buy_url"] = licensing.GUMROAD_BUY_URL
            return self._send(200, st)
        if license_locked(self.path):
            return self._send(423, license_blocked_answer())
        if self.path.startswith("/api/artist-image?"):
            try:
                q = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                name = (q.get("name") or [""])[0]
                p = artist_picture(name) if name else None
                if not p:
                    return self._send(404, {})
                data = p.read_bytes()
                ctype = ("image/png" if data[:4] == b"\x89PNG" else
                         "image/webp" if data[:4] == b"RIFF" else "image/jpeg")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionError):
                    pass
            except Exception as exc:
                print(f"  artist image route: {exc}")
                self._send(404, {})
            return
        if self.path == "/api/apps":
            return self._send(200, apps_state())
        if self.path == "/api/artists":
            return self._send(200, {"directory": artist_directory(), "library": library_artists(),
                                    "recent": list(CONFIG.get("recent_artists") or [])})
        if self.path == "/api/youtube-state":
            return self._send(200, {"blocked": youtube_blocked(),
                                    "minutes_left": max(0, round((YT_BOT_UNTIL[0] - time.time()) / 60)) if youtube_blocked() else 0,
                                    "requests_last_hour": len(YT_RECENT),
                                    "searches_left": yt_budget_left("search"), "plays_left": yt_budget_left("play")})
        if self.path == "/api/ping":
            LAST_PING[0] = time.time()
            return self._send(200, {"app": "soundcloud-vault", "version": VERSION, "active": active_jobs(),
                                    "path": str(Path(__file__).resolve().parent)})
        if self.path.split("?", 1)[0] in ("/icon.png", "/favicon.ico"):  # the page asks with ?v=… to dodge old caches
            ic = Path(__file__).parent / "icon.png"
            return self._send(200, ic.read_bytes(), "image/png") if ic.exists() else self._send(404, {})
        if self.path.startswith("/api/diag/source?url="):  # troubleshooting: what the downloader says about one link
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1])
            u = (q.get("url") or [""])[0]
            client = (q.get("client") or [""])[0]
            out = {"url": u, "client_asked": client}
            try:
                lg = _ErrorCatcher()
                opts = {"quiet": True, "skip_download": True, "socket_timeout": 15, "logger": lg,
                        "format": "bestaudio[protocol^=http][ext=m4a]/bestaudio[protocol^=http]/bestaudio/best"}
                if client:
                    opts["extractor_args"] = {"youtube": {"player_client": client.split(",")}}
                if (q.get("fmt") or [""])[0]:
                    opts["format"] = q["fmt"][0]
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(u, download=False)
                fmt = info if info.get("url") else (info.get("requested_formats") or [{}])[0]
                out.update(format=fmt.get("format_id"), ext=fmt.get("ext"), protocol=fmt.get("protocol"),
                           probe_ok=_probe(fmt.get("url") or "", fmt.get("http_headers") or {}),
                           probe=dict(PROBE_LAST), src=fmt.get("url"), headers=fmt.get("http_headers"),
                           formats=len(info.get("formats") or []), warnings=getattr(lg, "warnings", []), errors=lg.errors,
                           ytdlp=yt_dlp.version.__version__, js_runtime=JS_RUNTIME, yt_way=YT_WAY[0],
                           youtube_blocked=youtube_blocked())
            except Exception as exc:
                out["error"] = str(exc)[:400]
            return self._send(200, out)
        if self.path.startswith("/api/yt?url="):
            return self._yt(urllib.parse.unquote(self.path.split("=", 1)[1]))
        if self.path.startswith("/api/mp3?url="):
            return self._mp3(urllib.parse.unquote(self.path.split("=", 1)[1]))
        if self.path.startswith("/api/preview?url="):
            return self._preview(urllib.parse.unquote(self.path.split("=", 1)[1]))
        if self.path.startswith("/api/stream?path="):
            return self._stream(self.path.split("=", 1)[1])
        if self.path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        if self.path == "/api/config":
            return self._send(200, CONFIG)
        m = re.fullmatch(r"/api/search/(\w+)(?:\?v=(-?\d+))?", self.path)
        if m:
            import deepsearch
            job = deepsearch.JOBS.get(m.group(1))
            if not job:
                return self._send(404, {"error": "search expired"})
            return self._send(200, job.snapshot(int(m.group(2) or -1)))
        if self.path.startswith("/api/tracker?artist="):
            a = norm(urllib.parse.unquote(self.path.split("=", 1)[1]))
            return self._send(200, {"tracker": CONFIG.get("trackers", {}).get(a, "")})
        m = re.fullmatch(r"/api/dupes/(\w+)", self.path)
        if m:
            import dupes
            job = dupes.JOBS.get(m.group(1))
            if not job:
                return self._send(404, {"error": "scan expired"})
            return self._send(200, {k: job[k] for k in ("id", "status", "stage", "done", "total", "result", "error")})
        if self.path == "/api/failed":
            return self._send(200, {"count": len(failed_items())})
        if self.path == "/api/jobs":
            jobs = []
            for _ in range(5):   # other threads add jobs without the lock: snapshot, retry if it shifts
                try:
                    with JOBS_LOCK:
                        jobs = sorted(list(JOBS.values()), key=lambda j: -j["created"])
                    break
                except RuntimeError:
                    time.sleep(0.02)
            return self._send(200, jobs)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        origin = self.headers.get("Origin") or ""
        if origin and origin.rstrip("/") not in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"):
            return self._send(403, {"error": "blocked: another site is talking to the app"})
        try:
            body = self._json()
        except Exception:
            return self._send(400, {"error": "bad json"})

        if self.path == "/api/license/activate":
            return self._send(200, licensing.activate((body.get("key") or "").strip()))
        if license_locked(self.path):
            return self._send(423, license_blocked_answer())

        if self.path == "/api/search":
            import vault
            artist = (body.get("artist") or "").strip()
            if not artist:
                return self._send(400, {"error": "Type an artist name"})
            artist = nice_case(artist)
            trackers = CONFIG.setdefault("trackers", {})
            tracker_url = (body.get("tracker") or "").strip()
            if tracker_url:
                trackers[norm(artist)] = tracker_url
                save_config(CONFIG)
            tracker_url = tracker_url or trackers.get(norm(artist), "")
            yt_all = bool(body.get("youtube_all"))
            key = (norm(artist), tracker_url, yt_all)
            old = vault.JOBS.get(_SEARCH_JOB_CACHE.get(key, ""))
            if old and not old.error and not old.cancelled and (not old.done or time.time() - old.started < 1800) \
                    and not body.get("fresh"):
                return self._send(200, {"job": old.id})
            for other in list(vault.JOBS.values()):  # one search at a time: stop the ones left running
                if not other.done:
                    other.cancelled = True
            remember_artist(artist)
            job = vault.start(sys.modules[__name__], artist, tracker_url, yt_all)
            _SEARCH_JOB_CACHE[key] = job.id
            return self._send(200, {"job": job.id})

        if self.path == "/api/resolve":
            import vault
            artist, title = (body.get("artist") or "").strip(), (body.get("title") or "").strip()
            if not artist or not title:
                return self._send(400, {"error": "missing artist or title"})
            song = vault.resolve_one(sys.modules[__name__], artist, title, body.get("aliases") or [],
                                     (body.get("query") or "").strip() or None)
            return self._send(200, mark_library({"songs": [song]})["songs"][0])

        m = re.fullmatch(r"/api/search/(\w+)/stop", self.path)
        if m:
            import deepsearch
            job = deepsearch.JOBS.get(m.group(1))
            if job:
                job.cancelled = True
            return self._send(200, {"ok": True})

        if self.path == "/api/preload":
            return self._send(200, {"added": preload(list(body.get("urls") or [])[:5000], bool(body.get("front")))})
        if self.path == "/api/preload/state":
            return self._send(200, preload_state(list(body.get("urls") or [])[:5000]))
        if self.path == "/api/download":
            items = body.get("items")
            if items is None:  # raw pasted text
                urls = SC_URL.findall(body.get("text", ""))
                items = [{"url": u.rstrip(").,]")} for u in dict.fromkeys(urls)]
            if not items:
                return self._send(400, {"error": "No links found"})
            ids = [queue_download(i["url"], i.get("artist"), i.get("song"), i.get("title"), i.get("alternatives"))
                   for i in items]
            return self._send(200, {"queued": ids})

        if self.path == "/api/apps":
            picked = [x for x in (body.get("save_to") or []) if x in MUSIC_APPS]
            CONFIG["save_to"] = picked or ["spotify"]
            if "apple_folder" in body:
                CONFIG["apple_folder"] = str(body["apple_folder"] or "").strip()
            save_config(CONFIG)
            for app in save_targets():
                try:
                    app_folder(app).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    print(f"  couldn't make the {MUSIC_APPS[app]} folder: {exc}")
            return self._send(200, apps_state())

        if self.path == "/api/config":
            if "folder" in body and body["folder"].strip():
                CONFIG["folder"] = body["folder"].strip()
            if "bitrate" in body:
                CONFIG["bitrate"] = str(body["bitrate"])
            for k, cast in (("min_pause", float), ("silence_db", float), ("keep_gap", float), ("auto_trim", bool)):
                if k in body:
                    CONFIG[k] = cast(body[k])
            if "subfolder_per_artist" in body:
                CONFIG["subfolder_per_artist"] = bool(body["subfolder_per_artist"])
            save_config(CONFIG)
            Path(CONFIG["folder"]).expanduser().mkdir(parents=True, exist_ok=True)
            return self._send(200, CONFIG)

        if self.path == "/api/open-folder":
            p = str(app_folder(save_targets()[0]).expanduser())
            Path(p).mkdir(parents=True, exist_ok=True)
            if sys.platform.startswith("win"):
                os.startfile(p)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                os.system(f'open "{p}"')
            else:
                os.system(f'xdg-open "{p}" >/dev/null 2>&1 &')
            return self._send(200, {"ok": True})

        if self.path == "/api/silence/scan":
            return self._send(200, scan_folder(body.get("min_pause"), body.get("db")))

        if self.path == "/api/silence/trim":
            paths = [p for p in body.get("paths") or [] if p.lower().endswith(".mp3")]
            if not paths:
                return self._send(400, {"error": "Nothing selected"})
            return self._send(200, {"queued": queue_trim(paths)})

        if self.path == "/api/library-check":
            lib = library_index(max_age=0)  # asked right after downloads finish: look again
            files = [lib_lookup(n, lib) for n in body.get("names") or []]
            return self._send(200, {"have": [f is not None for f in files], "files": files,
                                    "library_size": len(lib)})

        if self.path == "/api/retry-failed":
            items = failed_items()
            lib = library_index(max_age=0)
            items = [i for i in items if not (i.get("song") and in_library(i["song"], lib))]
            ids = [queue_download(i["url"], i.get("artist"), i.get("song"), i.get("title"), i.get("alternatives"))
                   for i in items]
            return self._send(200, {"queued": ids})

        if self.path == "/api/quit":  # used by a newer launcher to replace this copy
            self._send(200, {"ok": True})
            threading.Timer(0.3, lambda: os._exit(0)).start()
            return

        if self.path == "/api/dupes/scan":
            try:
                import dupes
            except ImportError:
                return self._send(500, {"error": "The duplicate finder needs numpy. Close the app and open it again "
                                                 "so it can install it, or run: pip install numpy"})
            return self._send(200, {"job": dupes.start(sys.modules[__name__])["id"]})

        if self.path == "/api/dupes/move":
            import dupes
            paths = [p for p in body.get("paths") or [] if isinstance(p, str)]
            if not paths:
                return self._send(400, {"error": "Nothing selected"})
            return self._send(200, dupes.move_out(sys.modules[__name__], paths))

        if self.path == "/api/clear-jobs":
            with JOBS_LOCK:
                for k in [k for k, j in JOBS.items() if j["status"] in ("done", "error")]:
                    del JOBS[k]
            return self._send(200, {"ok": True})

        self._send(404, {"error": "not found"})


INDEX_HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8") \
    if (Path(__file__).parent / "index.html").exists() else "<h1>index.html missing</h1>"


LAST_PING = [0.0]


def active_jobs():
    with JOBS_LOCK:
        return sum(1 for j in JOBS.values() if j.get("status") not in ("done", "error"))


def start_server():
    """Start the web server in a background thread. Returns (server, url)."""
    for h in load_history()[-60:]:
        if h.get("status") == "error" and h.get("id"):
            JOBS[h["id"]] = {**h, "progress": 0, "title": (h.get("title") or h.get("url")) + "  (from last session)"}
    Path(CONFIG["folder"]).expanduser().mkdir(parents=True, exist_ok=True)
    threading.Thread(target=relocate_old_spares, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://{HOST}:{PORT}"


def main():
    srv, url = start_server()
    print(f"\n  SoundCloud Vault running at {url}")
    print(f"  Saving MP3s to: {CONFIG['folder']}")
    print("  Press Ctrl+C to stop.\n")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\n  Bye.")


if __name__ == "__main__":
    main()
