"""
Deep unreleased search.

1. Community discovery: collect the song titles fans talk about. Sources are Reddit (the artist's
   subreddits, site-wide search, comments on big threads, and the Pullpush archive) plus public
   "unreleased tracker" Google Sheets linked from those threads.
2. SoundCloud, exhaustively: paged keyword searches, one targeted search per community title,
   leak playlists (every track inside), and whole leak accounts dedicated to the artist.
3. Group every upload into songs, pick the best version, hide officially released songs, and
   cross-reference each song with how often and where the community mentions it.

Runs as a background job with progress and partial results.
"""
import csv
import functools
import io
import json
from pathlib import Path
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

SC = "https://api-v2.soundcloud.com"
REDDIT_HDRS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SoundCloudVault/2.0 (personal music organizer)",
               "Accept": "application/json"}
WEB_HDRS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131.0 Safari/537.36", "Accept": "text/html,text/csv,*/*"}

DEPTH = {
    "quick":  dict(per_query=200, queries=10, community=False, titles=0, playlists=4, accounts=2, comments=0,
                   yt_queries=4, yt_per_query=60, yt_titles=60, tracker_titles=400),
    "normal": dict(per_query=400, queries=15, community=True, titles=300, playlists=15, accounts=6, comments=8,
                   yt_queries=8, yt_per_query=120, yt_titles=300, tracker_titles=1500),
    "deep":   dict(per_query=1000, queries=15, community=True, titles=900, playlists=40, accounts=15, comments=25,
                   yt_queries=12, yt_per_query=250, yt_titles=900, tracker_titles=3000),
}
YT_TEMPLATES = ["{a} unreleased", "{a} leak", "{a} unreleased song", "{a} leaked song", "{a} snippet",
                "{a} unreleased cdq", "{a} og file", "{a} unreleased 2026", "{a} unreleased 2025", "{a} scrapped song",
                "{a} unreleased hq", "{a} unreleased full version"]
YT_JUNK = re.compile(r"full album|compilation|all unreleased|every unreleased|\bmix\b.*\bunreleased\b|playlist|"
                     r"\branking\b|\branked\b|\btier list\b|\breview\b|\bexplained\b|\bstory\b|\bdocumentary\b|"
                     r"\bpodcast\b|\binterview\b|\breaction\b|\breacts?\b|\bhow (i|to)\b|\bvlog\b|\bshorts?\b|#shorts", re.I)
COMMON_WORDS = {"lil", "young", "yung", "the", "big", "baby", "mc", "dj", "kid", "king", "asap", "a$ap", "sir",
                "mr", "ms", "nba", "mf", "de", "la", "el", "yb", "lul", "tha", "da", "official", "and", "x"}
LEAK_WORDS = re.compile(r"leak|unreleased|vault|archive|snippet|cdq|\bog\b|files|scrapped|throwaway|unrel", re.I)

# videos/uploads ABOUT songs rather than the songs themselves
TALK = re.compile(
    r"\?|^\s*(why|how|what|when|who|is|are|does|did|can|will|should|this|these|i|we|my|our|playboi carti's|top)\b|"
    r"\b(rank(ed|ing|s)?|tier ?list|explained|explain(s|ing)?|breakdown|analysis|theory|theories|review(ed|s)?|"
    r"reacts?|reaction|reacting|first time (hearing|listening)|listening (to|party)|vlog|podcast|interview|"
    r"documentary|the story (of|behind)|story behind|behind the|talks? about|discuss(es|ion|ing)?|news|rumou?rs?|"
    r"teases?|teasing|announce[sd]?|confirm(s|ed)|update on|need(s)? to (drop|leak|be released)|should (drop|leak)|"
    r"(will|gonna|going to) (never )?drop|why (he|carti|uzi)|lost (album|songs)|leaked (his|the|an?|new|whole) (album|songs?|tape)|"
    r"every (unreleased|leaked|single|song)|all (of )?(his|the|my) (unreleased|songs|leaks)|all unreleased|"
    r"(unreleased|leaked|best|worst|underrated|favorite|favourite|greatest|rarest|hardest) (songs|tracks|snippets|leaks)|"
    r"songs (that|you|of|from|which)|top \d+|\d+ (best|unreleased|leaked|songs|tracks|snippets)|#\d+|part \d+ of|"
    r"compilation|mashup|megamix|medley|type ?beat|\bai\b|a\.i\.|ai (cover|version|generated)|fan ?made|"
    r"tribute|\bcover\b|karaoke|tutorial|how to make|in the style of|inspired by|sound ?alike|parody|meme|"
    r"\bmix(tape)? (review|ranking)|unboxing|sped up compilation|playlist)\b", re.I)
GENERIC_SONG = {"unreleased", "unreleased song", "new song", "song", "leak", "leaked song", "snippet", "new snippet",
                "new", "unknown", "track", "audio", "music", "full song", "new music", "unreleased track", "og"}
TRACK_TAG = re.compile(r"[\(\[]\s*(unreleased|leak(ed)?|snippet|cdq|hq|lq|og|v\d|prod\.?|feat\.?|ft\.?|full|demo|"
                       r"scrapped|throwaway|alt|alternate|early|session|ref(erence)?)\b", re.I)

# a tracker row that's a "grail": the word itself or the emoji markers trackers put in the name/notes
GRAIL_RX = re.compile(r"grail|👑|💎|🐐|🗿|🔥|⭐", re.I)

# chatter that isn't a song title
STOP = {"unreleased", "leak", "leaks", "leaked", "snippet", "snippets", "song", "songs", "the song", "this song",
        "full song", "new song", "album", "tracklist", "tracker", "anyone", "help", "discussion", "thread", "rate",
        "rank", "ranking", "favorite", "favourite", "best", "top", "what", "why", "who", "when", "how", "is", "it",
        "this", "that", "lol", "fire", "w", "l", "og", "cdq", "hq", "lq", "full", "file", "files", "the", "a", "i",
        "yes", "no", "same", "real", "fake", "link", "here", "update", "edit", "deluxe", "mixtape", "ep", "era",
        "unreleased songs", "leaked songs", "full version", "og file", "new music", "music", "drop", "drop it",
        "free", "intro", "outro", "interlude", "remix", "instrumental", "acapella", "v1", "v2", "v3", "demo",
        "session", "sessions", "studio", "verse", "hook", "chorus", "feature", "features", "collab", "tape",
        "anybody", "someone", "please", "pls", "thanks", "thank you", "idk", "imo", "tbh", "bro", "yall", "y'all"}
BAD_PARTS = re.compile(
    r"https?:|www\.|\.com|reddit|subreddit|discord|megathread|daily|weekly|discussion|thread|tracklist|tracker|"
    r"\brank|ranking|tier ?list|favorite|favourite|\bpoll\b|\balbum\b|\bera\b|\bmixtape\b|\bsoundcloud\b|"
    r"\bspotify\b|\byoutube\b|\bupvote|\bdownvote|\bmods?\b|\bban\b|\bpost\b|\bcomment|\bconcert|\btour\b|"
    r"\binterview|\blive\b|\bperform|\bmerch|\bticket|\bnew music\b|\bwhen is\b|\bwhere is\b|\bdoes anyone\b|"
    r"\bany(one|body)\b|\bwhat is\b|\bhow do\b|\bi think\b|\bi need\b|\bplease\b|\bhelp\b|\?", re.I)
SHEET_RX = re.compile(r"docs\.google\.com/spreadsheets/(?:u/\d+/)?d/(e/[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{25,})")
TRACKER_WORDS = re.compile(r"track[eë]r|unreleased|leaks?|snippets|vault|archive|unrel|discography of leaks|grails?", re.I)

# download links a tracker row carries. Bare domains too: many sheets paste them without https://
ROW_URL = re.compile(
    r"(?:https?://|www\.)[^\s<>\"',;|]+|(?:drive\.google\.com|docs\.google\.com|mega\.nz|dropbox\.com|"
    r"dbree\.org|pillowcase\.su|pillow\.link|krakenfiles\.com|gofile\.io|pixeldrain\.com|catbox\.moe|"
    r"file\.garden|mediafire\.com|soundcloud\.com|youtu\.be|youtube\.com|archive\.org|audiomack\.com|"
    r"bandcamp\.com|dailymotion\.com|bilibili\.com)/[^\s<>\"',;|]+", re.I)


def row_links(row):
    """Every download link in one tracker row, cleaned and de-duplicated."""
    out = []
    for cell in row:
        for m in ROW_URL.finditer(cell or ""):
            u = m.group(0).rstrip(").,;>]}")
            if not u.lower().startswith(("http://", "https://")):
                u = "https://" + u
            if SHEET_RX.search(u):
                continue            # a link to another tracker, not a file
            if u not in out:
                out.append(u)
    return out[:8]
EDGE_JUNK = " -–—:;,.!|/*#\"'“”‘’()[]{}"


# ----------------------------------------------------------------------------- helpers
def platform_of(url):
    u = (url or "").lower()
    for key, name in (("youtube.com/", "youtube"), ("youtu.be/", "youtube"), ("soundcloud.com", "soundcloud"),
                      ("archive.org", "archive"), ("dailymotion.com", "dailymotion"), ("bilibili.com", "bilibili")):
        if key in u:
            return name
    return "web"


def deaccent(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


@functools.lru_cache(maxsize=8192)
def cached_compact(s):
    return re.sub(r"[^a-z0-9]", "", deaccent(s).lower())


def compact(s):
    """Hot path: called for every upload examined. Memoized — the same titles repeat constantly."""
    return cached_compact(s)


def artist_aliases(artist):
    """Distinctive tokens fans use as nicknames: 'Lil Uzi Vert' -> ['uzi', 'vert']."""
    toks = [t for t in re.findall(r"[a-z0-9$]+", artist.lower()) if t not in COMMON_WORDS and len(t) >= 3]
    return toks


QUIET = threading.local()


class Job:
    def __init__(self, artist, depth, include_variants, tracker_url=""):
        self.id = uuid.uuid4().hex[:10]
        self.tracker_url = tracker_url or ""
        self.artist, self.depth, self.include_variants = artist, depth, include_variants
        self.stage, self.pct = "Starting…", 0.0
        self.counts = defaultdict(int)
        self.done, self.error, self.cancelled = False, None, False
        self.result, self.version = None, 0
        self.started = time.time()
        self.lock = threading.Lock()

    def update(self, stage=None, pct=None):
        if getattr(QUIET, "on", False):  # background work (leak-playlist sweep): don't take over the progress text
            return
        with self.lock:
            if stage:
                self.stage = stage
            if pct is not None:
                self.pct = max(self.pct, min(100.0, pct))

    def bump(self, key, n=1):
        with self.lock:
            self.counts[key] += n

    def set_result(self, res):
        with self.lock:
            self.result = res
            self.version += 1

    def snapshot(self, have_version=-1):
        with self.lock:
            snap = {"id": self.id, "artist": self.artist, "stage": self.stage, "pct": round(self.pct, 1),
                    "counts": dict(self.counts), "done": self.done, "error": self.error,
                    "elapsed": round(time.time() - self.started), "version": self.version}
            if self.result is not None and self.version != have_version:
                snap["result"] = self.result
            return snap


JOBS = {}


# ----------------------------------------------------------------------------- the search
class DeepSearch:
    def __init__(self, app, job):
        self.app, self.job = app, job
        self.artist = job.artist
        self.cfg = DEPTH.get(job.depth, DEPTH["normal"])
        self.akey = app.norm(self.artist)
        self.acompact = compact(self.artist)
        self.aliases = artist_aliases(self.artist)
        self.seen_ids = set()
        self.tracks = []          # accepted, processed uploads
        self.tracks_lock = threading.Lock()
        self.titles = {}          # libkey -> community info
        self.titles_lock = threading.Lock()
        self.sheet_ids = defaultdict(int)
        m = SHEET_RX.search(job.tracker_url or "")
        self.user_sheet = m.group(1) if m else None
        if m:
            self.sheet_ids[m.group(1)] += 10 ** 6  # the user's own tracker link always goes first
        self.tracker_candidates = []
        self.diag = []
        self.context_named = set()  # sheets linked from posts/pages that are about this artist
        self.tracker_order = 0
        self.tracker_excluded = {}  # libkey -> songs the tracker itself marks released / fake / unavailable
        self.catalog = {}

    # ---------------------------------------------------------------- network
    def get(self, url, headers=None, timeout=15):
        return self.app._get(url, timeout=timeout, headers=headers)

    def get_json(self, url, headers=None, timeout=15):
        return json.loads(self.get(url, headers=headers, timeout=timeout))

    def sc_paged(self, url, n):
        """Follow SoundCloud next_href pages until n items. Handles client_id refresh."""
        items, retried = [], False
        while url and len(items) < n and not self.job.cancelled:
            base = re.sub(r"([?&])client_id=[^&]*&?", r"\1", url).rstrip("&?")
            sep = "&" if "?" in base else "?"
            u = f"{base}{sep}client_id={self.app.client_id()}"
            if "linked_partitioning" not in u:
                u += "&linked_partitioning=1"
            try:
                data = self.get_json(u)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) and not retried:
                    self.app.client_id(refresh=True)
                    retried = True
                    continue
                if e.code == 400 and items:   # SoundCloud refuses very deep offsets
                    break
                raise
            coll = data.get("collection") if isinstance(data, dict) else data
            coll = coll or []
            items += coll
            url = data.get("next_href") if isinstance(data, dict) else None
            if not coll:
                break
        return items[:n]

    def sc_search(self, kind, q, n):
        # ask for the page size we'll actually use: requesting 200 to keep 50 quadrupled
        # every query's download and JSON-parse time
        return self.sc_paged(f"{SC}/search/{kind}?" + urllib.parse.urlencode({"q": q, "limit": min(200, max(1, n))}), n)

    def yt_search(self, q, n):
        """YouTube search through yt-dlp (no API key). Returns app-style entries."""
        if self.app.youtube_blocked():
            if not getattr(self, "_yt_noted", False):
                self._yt_noted = True
                self.diag.append("YouTube: skipped (it's asking this connection to prove it isn't a bot)")
            return []
        # Stay inside the app's hourly YouTube allowance: asking too often is what gets this
        # connection blocked. SoundCloud has no such limit.
        if not self.app.yt_budget("search"):
            if not getattr(self, "_yt_capped", False):
                self._yt_capped = True
                self.diag.append("YouTube: paused for now, so it keeps serving this connection "
                                 "(SoundCloud carried on; YouTube frees up within the hour)")
            return []
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True,
                "socket_timeout": 20, "extractor_retries": 2, "logger": self.app._ErrorCatcher()}
        try:
            with self.app.yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{n}:{q}", download=False)
        except Exception as exc:
            if re.search(r"not a bot|Sign in to confirm you", str(exc), re.I):
                self.app.mark_youtube_blocked()
                self.diag.append("YouTube: stopped (it's asking this connection to prove it isn't a bot)")
                return []
            raise
        out = []
        for e in (info or {}).get("entries") or []:
            if not e or not e.get("id") or not e.get("title"):
                continue
            dur = e.get("duration") or 0
            if (dur and (dur > 15 * 60 or dur < 20)) or YT_JUNK.search(e.get("title") or ""):
                continue  # compilations, shorts, talk videos
            out.append({
                "title": e.get("title") or "",
                "webpage_url": f"https://www.youtube.com/watch?v={e['id']}",
                "uploader": e.get("channel") or e.get("uploader") or "",
                "description": e.get("description") or "",
                "duration": dur, "view_count": e.get("view_count") or 0, "like_count": 0,
                "thumbnail": f"https://i.ytimg.com/vi/{e['id']}/hqdefault.jpg",
                "upload_date": e.get("upload_date") or "",
            })
        self.job.bump("yt_results", len(out))
        return out

    # ---------------------------------------------------------------- accepting uploads
    def belongs(self, e, curated=False):
        """Is this an actual track performed by the searched artist (not a video about one)?
        curated=True for leak playlists / leak accounts dedicated to the artist.
        Returns 'main', 'feature' or None."""
        title = (e.get("title") or "").strip()
        url = e.get("webpage_url") or ""
        youtube = "youtube.com/" in url or "youtu.be/" in url
        if not title or self.app.EXCLUDE.search(title) or TALK.search(title):
            return None
        if re.search(self.artist_rx() + r"['’]s\b", title, re.I):
            return None  # "Carti's lost album", "Uzi's best leaks"
        song_raw = self.app.song_name(title, self.artist)
        song = self.app.libkey(song_raw)
        if not song or song in GENERIC_SONG or len(song) < 2:
            return None
        if song_raw.strip() == title or self.acompact in compact(song_raw):
            return None  # nothing left once the artist name and filler words are removed
        role = self.app.artist_role(e, self.artist)
        if role is None:
            # nickname form: "Uzi - Song"
            parts = re.split(r"\s[-–—]\s", title, maxsplit=1)
            if len(parts) == 2 and any(a in self.app.norm(parts[0]).split() for a in self.aliases):
                role = "main"
        if youtube:
            dur = e.get("duration") or 0
            if dur and dur > 8 * 60:
                return None  # talk videos / compilations run long
            dashed = bool(re.search(r"\s[-–—]\s", title))
            if role is None or not (dashed or TRACK_TAG.search(title)):
                return None
            return role
        if role is None and curated:
            # leak playlists/accounts often drop the artist name; still reject other artists' uploads
            parts = re.split(r"\s[-–—]\s", title, maxsplit=1)
            return None if len(parts) == 2 else "main"
        return role

    def add_entries(self, entries, source, curated=False):
        added = 0
        new = []
        for e in entries:
            url = e.get("webpage_url")
            if not url:
                continue
            with self.tracks_lock:
                if url in self.seen_ids:
                    continue
                self.seen_ids.add(url)
            self.job.bump("scanned")
            if e.get("drm"):
                self.job.bump("protected")
                continue  # encrypted official upload: can't be downloaded or played here
            role = self.belongs(e, curated)
            if not role:
                continue
            tags, delta = self.app.classify(e)
            rank_e = e
            if "youtube.com/" in url:
                rank_e = dict(e, view_count=(e.get("view_count") or 0) // 8)  # ranking only; display stays real
                if re.search(r"official (music )?video|official audio|\(visualizer\)", e.get("title") or "", re.I):
                    continue  # released material
            new.append({
                "title": e.get("title", ""), "url": url, "uploader": e.get("uploader") or "",
                "duration": e.get("duration") or 0, "plays": e.get("view_count") or 0,
                "likes": e.get("like_count") or 0, "artwork": self.app.thumb(e),
                "uploaded": e.get("upload_date") or "", "tags": tags,
                "score": self.app.score(rank_e, delta), "song": self.app.song_name(e.get("title", ""), self.artist),
                "official": self.app.is_official_upload(e, self.artist), "source": source,
                "platform": platform_of(url),
                "role": role,
            })
            added += 1
        with self.tracks_lock:
            self.tracks += new
        self.job.bump("matched", added)
        return added

    def raw_to_entries(self, items):
        return [self.app._api_track_to_entry(t) for t in items if t and t.get("kind") == "track" and t.get("title")]

    # ---------------------------------------------------------------- stage: keyword searches
    def keyword_search(self, yt=True):
        """SoundCloud keyword sweep; yt=False skips the YouTube half of it."""
        qs = [t.format(a=self.artist) for t in self.app.SEARCH_TEMPLATES[:self.cfg["queries"]]]
        qs += [f"{a} unreleased" for a in self.aliases if a != self.akey][:2]
        qs += [f"{a} leak" for a in self.aliases if a != self.akey][:2]
        done = [0]

        def one(q):
            if self.job.cancelled:
                return
            try:
                self.add_entries(self.raw_to_entries(self.sc_search("tracks", q, self.cfg["per_query"])), "search")
            except Exception as exc:
                print(f"  keyword search failed for {q!r}: {exc}")
                try:  # slow fallback
                    self.add_entries(self.app.run_query_ytdlp(q, 100), "search")
                except Exception:
                    pass
            done[0] += 1
            self.job.update(f"Searching SoundCloud + YouTube ({done[0]}/{len(qs) + len(ytq)} searches)…",
                            5 + 25 * done[0] / (len(qs) + len(ytq)))
        ytq = [t.format(a=self.artist) for t in YT_TEMPLATES[:self.cfg["yt_queries"]]]

        def yt_one(q):
            if self.job.cancelled:
                return
            try:
                self.add_entries(self.yt_search(q, self.cfg["yt_per_query"]), "search")
            except Exception as exc:
                print(f"  YouTube search failed for {q!r}: {exc}")
            done[0] += 1
            self.job.update(f"Searching SoundCloud + YouTube ({done[0]}/{len(qs) + len(ytq)} searches)…",
                            5 + 25 * done[0] / (len(qs) + len(ytq)))
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(one, q) for q in qs]
            if yt:
                futs += [pool.submit(yt_one, q) for q in ytq]
            for f in futs:
                f.result()

    # ---------------------------------------------------------------- stage: community discovery
    def reddit(self, path, params):
        """Reddit JSON with fallbacks between hosts."""
        qs = urllib.parse.urlencode(params)
        for host in ("https://www.reddit.com", "https://old.reddit.com", "https://api.reddit.com"):
            try:
                return self.get_json(f"{host}{path}?{qs}" if "?" not in path else f"{host}{path}&{qs}", headers=REDDIT_HDRS)
            except Exception as exc:
                err = exc
                time.sleep(0.8)
        print(f"  reddit {path} failed: {err}")
        return {}

    def find_subreddits(self):
        data = self.reddit("/subreddits/search.json", {"q": self.artist, "limit": 15, "include_over_18": "on"})
        subs = []
        for c in (data.get("data") or {}).get("children") or []:
            d = c.get("data") or {}
            name = d.get("display_name") or ""
            blob = compact(name + " " + (d.get("title") or "") + " " + (d.get("public_description") or ""))
            nc = compact(name)
            if self.acompact in nc or any(a in nc for a in self.aliases) or \
                    (self.acompact in blob and (d.get("subscribers") or 0) > 500):
                subs.append((d.get("subscribers") or 0, name))
        subs.sort(reverse=True)
        names = [n for _, n in subs[:4]]
        self.job.bump("subreddits", len(names))
        return names

    def harvest_posts(self, listing, texts):
        for c in (listing.get("data") or {}).get("children") or []:
            d = c.get("data") or {}
            pid = d.get("name") or d.get("id") or d.get("permalink") or (d.get("title"), d.get("body"))
            if pid in self.seen_posts:   # same post shows up in several searches: count it once
                continue
            self.seen_posts.add(pid)
            if c.get("kind") == "t1":  # comment
                texts.append((d.get("body") or "", 1))
                continue
            texts.append((d.get("title") or "", 3))
            texts.append((d.get("selftext") or "", 1))
            texts.append((d.get("url") or "", 0))
            self.posts.append(d)
            self.job.bump("reddit_posts")

    def community(self):
        """Collect song titles from Reddit + trackers."""
        self.posts, texts, self.seen_posts = [], [], set()
        self.job.update("Finding the artist's subreddits…")
        subs = self.find_subreddits()
        q_art = f'"{self.artist}"'
        searches = [("/search.json", {"q": f"{q_art} unreleased", "limit": 100, "sort": "relevance", "t": "all"}),
                    ("/search.json", {"q": f"{q_art} leak", "limit": 100, "sort": "relevance", "t": "all"}),
                    ("/search.json", {"q": f"{q_art} snippet", "limit": 100, "sort": "top", "t": "all"}),
                    ("/search.json", {"q": f"{q_art} tracker", "limit": 50, "sort": "relevance", "t": "all"})]
        for s in subs:
            for q, sort in (("unreleased", "top"), ("leak", "top"), ("snippet", "top"), ("tracker", "relevance"),
                            ("unreleased", "new"), ("leaked", "new"), ("cdq OR og OR \"full version\"", "top")):
                searches.append((f"/r/{s}/search.json", {"q": q, "restrict_sr": "on", "limit": 100, "sort": sort, "t": "all"}))
            searches.append((f"/r/{s}/top.json", {"t": "all", "limit": 100}))
        for i, (path, params) in enumerate(searches):
            if self.job.cancelled:
                return
            self.job.update(f"Reading Reddit ({i + 1}/{len(searches)})…")
            self.harvest_posts(self.reddit(path, params), texts)
            time.sleep(0.4)  # be polite: Reddit rate-limits anonymous clients

        # Pullpush (Reddit archive) catches posts and comments that Reddit's own search misses
        for kind in ("submission", "comment"):
            for q in (f"{self.artist} unreleased", f"{self.artist} leaked"):
                try:
                    data = self.get_json("https://api.pullpush.io/reddit/search/" + kind + "/?" +
                                         urllib.parse.urlencode({"q": q, "size": 100}), headers=REDDIT_HDRS)
                    for d in data.get("data") or []:
                        pid = d.get("id") or d.get("permalink")
                        if pid in self.seen_posts:
                            continue
                        self.seen_posts.add(pid)
                        texts.append(((d.get("title") or "") + "\n" + (d.get("selftext") or d.get("body") or ""), 1))
                        self.job.bump("reddit_posts")
                except Exception as exc:
                    print("  pullpush failed:", exc)

        # comments on the biggest unreleased threads
        hot = [p for p in self.posts if LEAK_WORDS.search(p.get("title") or "")]
        hot.sort(key=lambda p: -(p.get("num_comments") or 0))
        for i, p in enumerate(hot[:self.cfg["comments"]]):
            if self.job.cancelled:
                return
            self.job.update(f"Reading comment threads ({i + 1}/{min(len(hot), self.cfg['comments'])})…")
            try:
                data = self.get_json(f"https://www.reddit.com{p.get('permalink')}.json?limit=500&depth=4", headers=REDDIT_HDRS)
                for listing in data[1:] if isinstance(data, list) else []:
                    self.walk_comments(listing, texts)
            except Exception as exc:
                print("  comments failed:", exc)
            time.sleep(0.4)

        self.job.update("Pulling song names out of Reddit posts…")
        for text, weight in texts:
            for m in SHEET_RX.finditer(text or ""):
                self.sheet_ids[m.group(1)] += 1
            if weight:
                for title in self.extract_titles(text):
                    self.add_title(title, "reddit", weight)
        self.trackers()
        self.job.update(None)

    def walk_comments(self, listing, texts):
        for c in (listing.get("data") or {}).get("children") or []:
            d = c.get("data") or {}
            if d.get("body"):
                texts.append((d["body"], 1))
                self.job.bump("reddit_comments")
            rep = d.get("replies")
            if isinstance(rep, dict):
                self.walk_comments(rep, texts)

    # title extraction ------------------------------------------------------
    def artist_rx(self):
        rx = getattr(self, "_artist_rx", None)
        if rx is None:                      # built once per search, not once per upload examined
            names = [re.escape(self.artist).replace(r"\ ", r"\s*")] + [re.escape(a) for a in self.aliases]
            rx = self._artist_rx = re.compile("(?:" + "|".join(names) + ")", re.I)
            return rx.pattern
        return rx.pattern

    def extract_titles(self, text):
        if not text or len(text) > 20000:
            text = (text or "")[:20000]
        out = []
        ar = self.artist_rx()
        # "Lil Uzi Vert - Title"
        for m in re.finditer(ar + r"\s*[-–—:]\s*([^\(\[\|\n,;]{2,45})", text, re.I):
            out.append(m.group(1))
        # "Title" / “Title”
        for m in re.finditer(r"[\"“”]([^\"“”\n]{2,40})[\"“”]", text):
            out.append(m.group(1))
        for m in re.finditer(r"(?:(?<=\s)|^)'([^'\n]{2,40})'(?=[\s,.!?)]|$)", text):
            out.append(m.group(1))
        # Title (unreleased) / Title [Leak] / Title (snippet)
        for m in re.finditer(r"([A-Z0-9][\w'’&$.!]*(?:[ ][A-Za-z0-9][\w'’&$.!]*){0,5})\s*[\(\[]\s*"
                             r"(?i:unreleased|leak(?:ed)?|snippet|cdq|og(?: file)?|v\d|full|hq|scrapped|demo)\b", text):
            out.append(m.group(1))
        # Title leaked / Title snippet
        for m in re.finditer(r"\b([A-Z][\w'’&$]*(?:[ ][A-Z][\w'’&$]*){0,4})\s+(?i:leaked|leak|snippet|got leaked|is unreleased)\b", text):
            out.append(m.group(1))
        # bullet / numbered lists in posts ("1. Title - notes")
        for m in re.finditer(r"^\s*(?:[-*•]|\d{1,3}[.)])\s*(.{2,70})$", text, re.M):
            out.append(re.split(r"\s[-–—:|]\s|\s\(", m.group(1))[0])
        return [t for t in (self.clean_title(x) for x in out) if t]

    def clean_title(self, raw):
        t = (raw or "").replace("’", "'").strip()
        t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)              # markdown links
        t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", t)                  # (feat...), [CDQ]
        t = re.sub(r"\b(feat\.?|ft\.?|featuring|prod\.?|produced by|w/)\b.*$", " ", t, flags=re.I)
        t = re.sub(self.artist_rx(), " ", t, flags=re.I)
        t = re.sub(r"\b(unreleased|leaked|leak|snippet|cdq|hq|lq|og file|og|full version|full|v\d|demo|scrapped)\b",
                   " ", t, flags=re.I)
        t = re.sub(r"\s+", " ", t).strip(EDGE_JUNK + " ")
        low = t.lower()
        if not (2 <= len(t) <= 40) or len(t.split()) > 7 or low in STOP or BAD_PARTS.search(t):
            return None
        if all(w in STOP for w in re.findall(r"[a-z0-9']+", low)):
            return None
        if re.fullmatch(r"[\d\s.:/-]+", t) and len(t) < 3:
            return None
        if t.isupper() and len(t) > 4:
            t = t.title()
        return t

    def tracker_link(self, row):
        """Link that opens the tracker sheet itself at this song's row (the sheet, not anything it links to)."""
        t = getattr(self, "_cur_tab", None)
        if not t:
            return None
        base = f"https://docs.google.com/spreadsheets/d/{t['sid']}"
        if t["published"]:
            return f"{base}/pubhtml?gid={t['gid']}"
        return f"{base}/edit#gid={t['gid']}" + (f"&range=A{row}" if t["exact_rows"] else "")

    def add_title(self, title, source, weight=1, info=None, aliases=(), era="", order=None, link=None, files=None, grail=False):
        k = self.app.libkey(title)
        if not k or len(k) < 2:
            return
        with self.titles_lock:
            d = self.titles.get(k)
            if not d:
                d = self.titles[k] = {"name": title, "mentions": 0, "count": 0, "sources": set(), "info": None, "aliases": set(),
                                      "forms": defaultdict(int), "era": "", "order": None, "reddit": 0, "grail": False}
            d["mentions"] += weight
            d["count"] += 1
            d["sources"].add(source)
            d["forms"][title] += 1
            if info and not d["info"]:
                d["info"] = info
            d["aliases"].update(aliases)
            if era and not d["era"]:
                d["era"] = era
            if order is not None and d["order"] is None:
                d["order"] = order
            if grail:
                d["grail"] = True
                d["name"] = title  # the tracker's spelling wins
                d["link"] = link
            if files:  # the tracker row's own download links (mp3/drive/pixeldrain/...)
                got = d.setdefault("files", [])
                for u in files:
                    if u not in got:
                        got.append(u)
                del got[8:]
            if source == "reddit":
                d["reddit"] += 1

    # trackers --------------------------------------------------------------
    # ---------------------------------------------------------------- tracker directories
    def directory_discover(self):
        """Sites that index the community trackers by artist. Much more reliable than general web search."""
        words = re.findall(r"[a-z0-9]+", deaccent(self.artist).lower())
        hits = 0
        # unreleased.world/<artist>: links the artist's community tracker sheet. Its A-Z list
        # catches artists whose page address isn't simply their name.
        slugs = ["".join(words), "-".join(words)] + self.directory_slugs()
        for slug in dict.fromkeys(slugs):
            try:
                html = self.get(f"https://www.unreleased.world/{slug}", headers=WEB_HDRS, timeout=20)
            except Exception:
                continue
            ids = [m.group(1) for m in SHEET_RX.finditer(html)]
            for sid in dict.fromkeys(ids):
                self.sheet_ids[sid] += 20
                self.context_named.add(sid)
                hits += 1
            if ids:
                break
        self.diag.append(f"unreleased.world: {'tracker link found' if hits else 'no page for this artist'}")
        # Heystack: tag pages list Google Sheets about the artist; each doc page links the original sheet
        h_hits = 0
        tags = ["-".join(words)] + [a for a in self.aliases if a != "-".join(words)][:1]
        docs = []
        for tag in tags:
            try:
                html = self.get(f"https://heystacks.com/tag/{tag}", headers=WEB_HDRS, timeout=20)
            except Exception:
                continue
            for href in re.findall(r'href="(/doc/[^"#?]+)"', html):
                slug = href.lower()
                if ("tracker" in slug or "leak" in slug or "unreleased" in slug) and \
                        (all(w in slug for w in words) or any(a in slug for a in self.aliases)):
                    docs.append(href)
        docs = list(dict.fromkeys(docs))
        docs.sort(key=lambda h: -(("currently-in-use" in h) * 3 + ("updated" in h) * 2 + ("main" in h)))
        for href in docs[:6]:
            try:
                html = self.get("https://heystacks.com" + href, headers=WEB_HDRS, timeout=20)
            except Exception:
                continue
            for sid in dict.fromkeys(m.group(1) for m in SHEET_RX.finditer(html)):
                self.sheet_ids[sid] += 8 + (6 if "currently-in-use" in href else 0)
                self.context_named.add(sid)
                h_hits += 1
        self.diag.append(f"Heystack: {len(docs)} tracker page(s) for this artist, {h_hits} sheet link(s)")
        return hits + h_hits

    def directory_slugs(self):
        """unreleased.world page names that match this artist, from its A-Z artist list (cached a day)."""
        cache = Path.home() / ".unreleased_vault_directory.json"
        try:
            data = json.loads(cache.read_text())
            if time.time() - data.get("at", 0) > 86400:
                raise ValueError("stale")
            artists = data["artists"]
            if not artists or not isinstance(next(iter(artists.values())), list):
                raise ValueError("old format")
        except Exception:
            artists = {}
            try:
                html = self.get("https://www.unreleased.world/artists", headers=WEB_HDRS, timeout=20)
                for slug, inner in re.findall(r'href="/([a-z0-9][a-z0-9-]*)"[^>]*>(.*?)</a>', html, re.S):
                    name = re.sub(r"\s+", " ", re.sub(r"<[^>]+>|&[a-z#0-9]+;", " ", inner)).strip()
                    name = re.sub(r"\s+[\d,]+\s+tracks?$", "", name)  # "Yeat 1,667 tracks"
                    if name and slug not in ("artists", "home", "leaks", "login", "signup", "about", "terms", "privacy"):
                        # the top list adds a rank ("3 Yeat"); keep both forms ("21 Savage" is a real name)
                        forms = artists.setdefault(slug, [])
                        for f in (name, re.sub(r"^\d+\s+", "", name)):
                            if f and f not in forms:
                                forms.append(f)
                if len(artists) > 50:
                    cache.write_text(json.dumps({"at": time.time(), "artists": artists}))
            except Exception as exc:
                print("  directory list unavailable:", exc)
        me = compact(self.artist)
        alias = {compact(a) for a in self.aliases if a}
        exact, close = [], []
        for slug, forms in artists.items():
            cs = {compact(f) for f in (forms if isinstance(forms, list) else [forms])}
            if me in cs or slug.replace("-", "") == me or cs & alias:
                exact.append(slug)
            elif len(me) >= 5 and any(SequenceMatcher(None, me, c).ratio() >= 0.9 for c in cs):
                close.append(slug)
        return (exact + close)[:3]

    # ---------------------------------------------------------------- tracker discovery on the open web
    def web_discover(self):
        """Find tracker spreadsheets through ordinary search engines (no accounts or API keys)."""
        names = [self.artist] + [a for a in self.aliases if a != self.akey][:2]
        queries = []
        for n in names[:1]:  # few queries: search engines challenge connections that search a lot
            queries += [f'"{n}" tracker site:docs.google.com/spreadsheets',
                        f'"{n} tracker" unreleased']
        engines = [
            lambda q: "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q}),
            lambda q: "https://www.bing.com/search?" + urllib.parse.urlencode({"q": q, "count": 50}),
            lambda q: "https://search.brave.com/search?" + urllib.parse.urlencode({"q": q}),
            lambda q: "https://www.mojeek.com/search?" + urllib.parse.urlencode({"q": q}),
            lambda q: "https://search.yahoo.com/search?" + urllib.parse.urlencode({"p": q, "n": 40}),
        ]
        engine_names = ["DuckDuckGo", "Bing", "Brave", "Mojeek", "Yahoo"]
        skipped = [n for n in engine_names if self.app.blocked_recently("engine:" + n)]
        jobs = [(e, q) for q in queries for e in engines if engine_names[engines.index(e)] not in skipped]
        status = defaultdict(lambda: [0, 0])  # name -> [answered, blocked]

        def one(pair):
            make, q = pair
            name = engine_names[engines.index(make)]
            if self.job.cancelled:
                return {}
            try:
                html = self.get(make(q), headers=WEB_HDRS, timeout=15)
            except Exception:
                status[name][1] += 1
                return {}
            if re.search(r"captcha|unusual traffic|are you a robot|anomaly|verify you are human|challenge-form", html[:30000], re.I):
                status[name][1] += 1
                return {}
            status[name][0] += 1
            self.job.bump("web_searches")
            return self.sheet_ids_in_html(html)
        found = defaultdict(int)
        with ThreadPoolExecutor(max_workers=6) as pool:
            for res in pool.map(one, jobs):
                for sid, n in res.items():
                    found[sid] += n
        for sid, n in found.items():
            self.sheet_ids[sid] += n
        for n in engine_names:
            if status[n][1] and not status[n][0]:
                self.app.mark_blocked("engine:" + n, 12)  # it's challenging us: leave it alone for a while
        self.diag.append("Search engines: " + ", ".join(
            f"{n} {'skipped (asked to prove it is human recently)' if n in skipped else 'blocked' if status[n][0] == 0 and status[n][1] else 'ok'}"
            for n in engine_names) + f" · {len(found)} spreadsheet link(s) found")
        if len(skipped) + sum(1 for n in engine_names if status[n][1] and not status[n][0]) >= len(engine_names) - 1:
            self.diag.append("Search engines are asking this connection to prove it's human, so web search "
                             "can't find trackers right now. Paste the tracker link above if you have it.")
        print(f"  web discovery: {len(found)} spreadsheet(s) found")

    @staticmethod
    def sheet_ids_in_html(html):
        """Spreadsheet IDs in a search-results page, including links hidden in redirect wrappers."""
        import base64
        blob = html or ""
        texts = [blob, urllib.parse.unquote(blob), urllib.parse.unquote(urllib.parse.unquote(blob))]
        for m in re.finditer(r"[?&;]u=a1([A-Za-z0-9_-]+)", blob):  # Bing /ck/a?...&u=a1<base64url>
            try:
                texts.append(base64.urlsafe_b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4)).decode("utf-8", "ignore"))
            except Exception:
                pass
        out = defaultdict(int)
        for t in texts:
            for m in SHEET_RX.finditer(t):
                out[m.group(1)] += 1
        return {k: 1 for k in out}  # one vote per results page

    def sheet_meta(self, sid):
        """Title + tab list of a public spreadsheet (normal or published-to-web)."""
        published = sid.startswith("e/")
        url = f"https://docs.google.com/spreadsheets/d/{sid}/{'pubhtml' if published else 'htmlview'}"
        html = self.get(url, headers=WEB_HDRS, timeout=25)
        if re.search(r"ServiceLogin|accounts\.google\.com/v3/signin|You need access|Request access", html[:20000]):
            return None  # private sheet
        if re.search(r"does not exist|has been deleted|file you have requested does not exist|Page Not Found", html[:20000], re.I):
            self.diag.append(f"Spreadsheet {sid[:12]}… no longer exists")
            return False
        m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
        title = re.sub(r"\s*-\s*Google (Sheets|Drive|Docs)\s*$", "", (m.group(1) if m else "")).strip()
        title = re.sub(r"&amp;", "&", re.sub(r"&#39;|&#x27;", "'", title))
        tabs = re.findall(r'name:\s*"([^"]+)",\s*pageUrl:[^}]*?gid:\s*"(\d+)"', html)
        if not tabs:
            tabs = [(n.strip(), g) for g, n in re.findall(r'id="sheet-button-(\d+)"[^>]*>(?:\s*<a[^>]*>)?([^<]+)<', html)]
        if not tabs:
            tabs = [(f"sheet {g}", g) for g in dict.fromkeys(re.findall(r"gid(?:=|\\x3d)(\d+)", html))]
        return {"id": sid, "title": title, "tabs": tabs or [("", "0")], "published": published,
                "url": f"https://docs.google.com/spreadsheets/d/{sid}/{'pubhtml' if published else 'edit'}"}

    def score_sheet(self, meta, votes):
        title = deaccent(meta["title"])
        tl = title.lower()
        sc = 0
        meta["named"] = False
        if self.acompact and self.acompact in compact(title):
            sc += 60
            meta["named"] = True
        elif any(re.search(rf"\b{re.escape(a)}\b", tl) for a in self.aliases):
            sc += 40
            meta["named"] = True
        if TRACKER_WORDS.search(title):
            sc += 30
        trackerish = bool(TRACKER_WORDS.search(title)) or any(TRACKER_WORDS.search(n) for n, _ in meta["tabs"])
        if not meta["named"] and meta["id"] in self.context_named and trackerish:
            sc += 45  # untitled/generic tracker linked from a post about this artist
            meta["named"] = True
        song_tabs = [n for n, _ in meta["tabs"] if self.song_tab(n)]
        sc += min(20, 4 * len(song_tabs))
        if any(TRACKER_WORDS.search(n) for n, _ in meta["tabs"]):
            sc += 10
        sc += min(20, votes * 3)
        if meta["id"] == self.user_sheet:
            sc += 1000
        return sc

    # Public trackers made from the community template; they link to other artists' trackers
    # ("Tracker Compilation" / "Other Trackers"). Used only as starting points to crawl those links.
    SEED_TRACKERS = ["1FUzAZyTCgFTVxQ--qbCAS2bUk4dsAw6ASxwjURPHbyI", "1EnVfwL51_-bS8Ts5ZLsev__dPyamxdMv2ak8uwPvTUA",
                     "1VP0mGlfR_6nCDcq1S28JQgtbwKP9qzWFJY1R91meQso", "1i0OISTGJvNe3vc6TKpO7vRtMJ2Re0y64eAwi1F5y26c"]

    def crawl_links(self, metas):
        """Look inside tracker sheets for links to other trackers; a link whose row mentions
        our artist is a strong lead (that's how tracker compilations list them)."""
        sources = [m for m in metas if m] [:4]
        found = 0
        for m in sources:
            tabs = [(n, g) for n, g in m["tabs"] if re.search(r"tracker|link|other|compilation|info|home|main|about|credit",
                                                              deaccent(n), re.I)][:3] or m["tabs"][:1]
            for name, gid in tabs:
                url = (f"https://docs.google.com/spreadsheets/d/{m['id']}/pub?output=csv&gid={gid}" if m["published"]
                       else f"https://docs.google.com/spreadsheets/d/{m['id']}/export?format=csv&gid={gid}")
                try:
                    text = self.get(url, headers=WEB_HDRS, timeout=30)
                except Exception:
                    continue
                for row in csv.reader(io.StringIO(text)):
                    line = " ".join(row)
                    for mm in SHEET_RX.finditer(line):
                        sid = mm.group(1)
                        if sid == m["id"]:
                            continue
                        self.sheet_ids[sid] += 1
                        if self.acompact in compact(line) or any(re.search(rf"\b{re.escape(a)}\b", deaccent(line).lower()) for a in self.aliases):
                            self.context_named.add(sid)
                            self.sheet_ids[sid] += 5
                            found += 1
        self.diag.append(f"Links to other trackers that mention {self.artist}: {found}")
        return found

    def trackers(self):
        if not self.user_sheet and not getattr(self, "directory_hits", 0):
            self.job.update("Searching the web for unreleased trackers…")
            try:
                self.web_discover()
            except Exception as exc:
                print("  web discovery failed:", exc)
        def meta(sid):
            try:
                m = self.sheet_meta(sid)
                if m is None:
                    self.diag.append(f"Spreadsheet {sid[:12]}… is private")
                return m or None
            except Exception as exc:
                self.diag.append(f"Spreadsheet {sid[:12]}… couldn't be opened ({str(exc)[:60]})")
                return None

        def evaluate(ids):
            with ThreadPoolExecutor(max_workers=6) as pool:
                ms = [m for m in pool.map(meta, ids) if m]
            for m in ms:
                m["score"] = self.score_sheet(m, self.sheet_ids[m["id"]])
            return ms

        cand = sorted(self.sheet_ids, key=lambda i: -self.sheet_ids[i])[:12]
        self.job.update(f"Checking {len(cand)} spreadsheet(s) to find the right tracker…")
        metas = evaluate(cand) if cand else []
        if not any(m["named"] for m in metas) and not self.user_sheet and not self.job.cancelled:
            # nothing names the artist: follow tracker-to-tracker links (found sheets first, then known trackers)
            self.job.update("Following links between trackers…")
            seed_metas = evaluate([s for s in self.SEED_TRACKERS if s not in cand])
            before = set(self.sheet_ids)
            if self.crawl_links(metas + seed_metas):
                new = [i for i in sorted(self.sheet_ids, key=lambda i: -self.sheet_ids[i]) if i in self.context_named and i not in cand][:8]
                metas += evaluate(new)
            metas += [m for m in seed_metas if m["named"]]
        metas.sort(key=lambda m: -m["score"])
        for m in metas:
            self.diag.append(f"Checked “{m['title'] or '(untitled)'}”: score {m['score']}"
                             + ("" if m["named"] else f" (doesn't mention {self.artist})"))
        chosen = [m for m in metas if m["score"] >= 1000] or [m for m in metas if m["named"] and m["score"] >= 80][:2]
        if not chosen:  # nothing clearly matched: take the single best if it at least names the artist
            chosen = [m for m in metas if m["named"] and m["score"] >= 60][:1]
        self.job.bump("trackers_found", len(metas))
        for n, m in enumerate(chosen):
            if self.job.cancelled:
                return
            self.job.update(f"Reading tracker “{m['title'][:40]}” ({n + 1}/{len(chosen)})…")
            try:
                got = self.read_tracker(m)
                m["songs"] = got
                if got:
                    self.job.bump("trackers")
                    self.job.bump("tracker_songs", got)
            except Exception as exc:
                print(f"  tracker {m['id']} failed: {exc}")
        used = {m["id"] for m in chosen}
        self.tracker_candidates = [{"id": m["id"], "title": m["title"] or "(untitled sheet)", "url": m["url"],
                                    "score": m["score"], "used": m["id"] in used, "songs": m.get("songs", 0)}
                                   for m in metas if (m["named"] and m["score"] >= 60) or m["id"] in used][:8]

    def read_tracker(self, meta):
        sid, tabs = meta["id"], meta["tabs"]
        main = [(n, g) for n, g in tabs if re.search(r"\bunreleased\b", deaccent(n), re.I)
                and not re.search(r"\bog files?\b|\bstems?\b", n, re.I)]
        keep = (main or [(n, g) for n, g in tabs if self.song_tab(n)])[:10] or tabs[:1]
        self.job.bump("tracker_tabs", len(keep))
        print(f"  tracker '{meta['title']}' tabs read:", [n for n, _ in keep],
              "skipped:", [n for n, g in tabs if (n, g) not in keep])
        total = 0
        for name, gid in keep:
            self._cur_tab = {"sid": sid, "gid": gid, "published": meta["published"], "exact_rows": True}
            url = (f"https://docs.google.com/spreadsheets/d/{sid}/pub?output=csv&gid={gid}" if meta["published"]
                   else f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid={gid}")
            text = None
            try:
                text = self.get(url, headers=WEB_HDRS, timeout=30)
                if text.lstrip().startswith("<"):
                    raise RuntimeError("got a web page instead of CSV (download disabled?)")
            except Exception as exc:
                text = None
                if not meta["published"]:  # Google's query endpoint often still works when export is turned off
                    try:
                        text = self.get(f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}",
                                        headers=WEB_HDRS, timeout=30)
                        if text.lstrip().startswith("<"):
                            text = None
                        else:
                            self._cur_tab["exact_rows"] = False  # this route can skip rows, so link to the tab only
                            self.diag.append(f"Tracker tab “{name}”: normal download refused, read it another way")
                    except Exception:
                        text = None
                if text is None:
                    self.diag.append(f"Tracker tab “{name}” couldn't be downloaded ({str(exc)[:60]})")
                    continue
            got = self.parse_tracker_csv(text)
            if not got:
                self.diag.append(f"Tracker tab “{name}”: no songs recognised (unusual layout?)")
            total += got
        return total

    SKIP_TAB_WORDS = {"tattoos", "jewelry", "media", "fundraisers", "tracklists", "tracklist", "copies", "settings",
                      "pivot", "timeline", "fakes", "fake", "remixes", "social", "copyrighted", "trillers", "dates",
                      "needed", "hosted", "lives", "performances", "editors", "notepad", "todo", "responses", "form",
                      "stem", "stems", "misc", "miscellaneous", "art", "artwork", "artworks", "cover", "covers",
                      "photo", "photos", "pics", "video", "videos", "tour", "tours", "key", "keys", "template",
                      "info", "guide", "faq", "credits", "sample", "samples", "bookmarks", "links", "about",
                      "changelog", "updates", "instrumentals", "beats", "merch", "interviews", "live"}

    def song_tab(self, name):
        """Is this tracker tab a list of unreleased songs? Whole-word check, so 'Part 2' isn't 'art'."""
        words = set(re.findall(r"[a-z0-9]+", (name or "").lower()))
        if "unreleased" in words or "leaks" in words or "leaked" in words:
            return True
        if words & {"released", "official", "discography", "streaming"}:
            return False
        return not (words & self.SKIP_TAB_WORDS)

    # per-song status read from the tracker's own columns
    RELEASED_RX = re.compile(r"\b(officially released|official release|later released|now released|released (on|as|in|via)|"
                             r"on (spotify|apple music|streaming|dsps?)|commercially released|^released$|^official$|^out$)\b", re.I)
    NOT_RELEASED_RX = re.compile(r"\b(un ?released|not (yet )?released|never released|to be released|supposed to (be )?release[d]?|"
                                 r"was going to be released|planned (to be )?released|meant to be released)\b", re.I)
    FAKE_RX = re.compile(r"\b(fake|confirmed fake|ai|a\.i\.|ai[- ]generated|fan ?made|troll|hoax|not real)\b", re.I)
    UNAVAILABLE_RX = re.compile(r"^(not available|n/?a|unavailable|none|no audio|lost|unsurfaced|not surfaced|"
                                r"doesn'?t exist|unknown|title only|tracklist only)$", re.I)

    def row_status(self, status, avail, notes):
        """'released' / 'fake' / 'unavailable' / None (keep) from a tracker row's own columns."""
        st = (status or "").strip()
        if re.fullmatch(r"(officially )?released( \(.*\))?|official( release)?|out( now)?|on streaming|single|album track|"
                        r"released \w+|dsp", st, re.I) and not self.NOT_RELEASED_RX.search(st):
            return "released"
        if re.fullmatch(r"fake|ai|ai[- ]generated|fan ?made|troll|hoax", st, re.I):
            return "fake"
        strong = " | ".join(x for x in (status, avail) if x)
        cleaned = self.NOT_RELEASED_RX.sub(" ", strong)
        if self.FAKE_RX.search(strong):
            return "fake"
        if self.RELEASED_RX.search(cleaned) or re.fullmatch(r"\s*released\s*", cleaned, re.I):
            return "released"
        if notes:
            n_clean = self.NOT_RELEASED_RX.sub(" ", notes)
            if re.search(r"\b(confirmed fake|is fake|ai[- ]generated)\b", notes, re.I):
                return "fake"
            if re.search(r"\b(officially released|later released|now released|was released (on|as)|"
                         r"released on (spotify|streaming|his|the album|the deluxe))\b", n_clean, re.I):
                return "released"
        if avail and self.UNAVAILABLE_RX.match(avail.strip()):
            return "unavailable"
        return None

    def clean_tracker_title(self, raw):
        """Trackers are curated, so be lenient: only strip credits/tags, keep real names like 'Tour'."""
        t = (raw or "").replace("\u2019", "'").strip()
        t = re.sub(r"^[\W_]*(?:\[[^\]]*\]\s*)*", "", t)                 # leading emoji / [V2]
        t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", t)
        t = re.sub(r"\b(feat\.?|ft\.?|featuring|prod\.?|produced by|w/)\s.*$", " ", t, flags=re.I)
        t = re.sub(r"^" + self.artist_rx() + r"\s*[-–—:]\s*", "", t, flags=re.I)
        t = re.sub(r"\s+", " ", t).strip(EDGE_JUNK + " ")
        if not t or len(t) > 60 or re.fullmatch(r"[?\-–—.\s]*|unknown|n/?a|tba|tbd|\?+", t, re.I):
            return None
        return t

    def parse_tracker_csv(self, text):
        rows = list(csv.reader(io.StringIO(text)))
        hdr_i, col = None, {}
        for i, row in enumerate(rows[:15]):
            low = [c.strip().lower() for c in row]
            for j, c in enumerate(low):
                if "name" not in col and re.match(r"(song |track )?(name|title)s?\b|track\b(?! ?(length|number|#|no))|song\b", c) \
                        and not re.match(r"(file|artist|producer|era|album)", c):
                    hdr_i, col["name"] = i, j
            if hdr_i is not None:
                for j, c in enumerate(low):
                    if j == col["name"]:
                        continue
                    if "available" in c or "availability" in c:
                        col.setdefault("avail", j)
                    elif c in ("status", "type", "leak status", "release status", "state", "released?", "released"):
                        col.setdefault("status", j)
                    if "quality" in c:
                        col.setdefault("quality", j)
                    if "note" in c or c in ("info", "description", "comments"):
                        col.setdefault("notes", j)
                    if c in ("era", "album", "project", "era/project"):
                        col.setdefault("era", j)
                if "avail" not in col and "status" not in col:
                    for j, c in enumerate(low):
                        if c == "length":
                            col.setdefault("avail", j)
                break
        if hdr_i is None:
            return 0
        cell = lambda row, k: row[col[k]].strip() if k in col and col[k] < len(row) else ""
        n, era = 0, ""
        heading_rx = re.compile(r"\b(era|tape|album|mixtape|sessions?|ep|deluxe|19\d\d|20\d\d)\b", re.I)
        for ri, row in enumerate(rows[hdr_i + 1:], start=hdr_i + 2):  # ri = the row number in the sheet
            filled = [c.strip() for c in row if c.strip()]
            if not filled:
                continue
            raw = cell(row, "name")
            stats = re.findall(r"\b\d+\s+(?:og files?|og file\(s\)|full|tagged|partials?|snippets?|stem bounces?|"
                               r"unavailable|beats? only|confirmed|total|leaked|unleaked|songs?|tracks?)\b",
                               " ".join(filled), re.I)
            if len(stats) >= 2:
                era = (cell(row, "era") or filled[0]).split("\n")[0][:60]
                continue
            heading = (not raw and len(filled) <= 2) or \
                      (raw and len(filled) == 1 and col["name"] == 0 and heading_rx.search(raw) and len(raw) < 60)
            if heading:
                era = filled[0].split("\n")[0][:60]  # era heading row, e.g. "Whole Lotta Red Era"
                continue
            if not raw:
                continue
            first = raw.split("\n")[0]
            alts = [a.strip() for a in re.findall(r"\(([^)]+)\)", first)
                    if not re.match(r"\s*(feat|ft|prod|with|w/|ref|v\d|og|snippet|remix|alt|alternate|version|demo|edit|"
                                    r"clean|explicit|live|intro|outro|acapella|a cappella|instrumental|reference|early|"
                                    r"session|mix|master|leak|unreleased|full|cdq|hq|lq|\d+)\b", a, re.I)
                    and len(a.strip()) >= 3]
            title = self.clean_tracker_title(first)
            if not title:
                continue
            info = " · ".join(x for x in (cell(row, "avail"), cell(row, "quality")) if x and len(x) < 30)
            # trackers flag their crown jewels with markers (👑 💎 🐐 🔥 …) or the word "grail":
            # give those songs the gold treatment
            grail = bool(GRAIL_RX.search(" ".join(row)))
            status = self.row_status(cell(row, "status"), cell(row, "avail"), cell(row, "notes"))
            if status:
                k = self.app.libkey(title)
                if k and k not in self.tracker_excluded:
                    self.tracker_excluded[k] = {"name": title, "reason": status, "info": info or None,
                                                "era": (era if era and len(cell(row, "era")) <= 4 else (cell(row, "era") or era))[:40],
                                                "aliases": [a for a in (self.clean_tracker_title(x) for x in alts) if a]}
                continue
            self.tracker_order += 1
            self.add_title(title, "tracker", 4, info or None,
                           [a for a in (self.clean_tracker_title(x) for x in alts) if a],
                           era=(era if era and len(cell(row, "era")) <= 4 else (cell(row, "era") or era))[:40],
                           order=self.tracker_order, link=self.tracker_link(ri),
                           files=row_links(row),          # the row's own download links, picked up right away
                           grail=grail)
            n += 1
        return n

    # ---------------------------------------------------------------- stage: per-title searches
    def title_searches(self):
        trk = sorted((d for d in self.titles.values() if d["order"] is not None), key=lambda d: d["order"])
        red = sorted((d for d in self.titles.values() if d["order"] is None and d["mentions"] >= 2),
                     key=lambda d: -d["mentions"])  # a single passing Reddit mention is usually noise
        cand = []
        for d in trk[:self.cfg["tracker_titles"]]:
            cand.append(d["name"])
            cand += list(d["aliases"])[:1]
        cand += [d["name"] for d in red[:self.cfg["titles"]]]
        cand = list(dict.fromkeys(cand))
        if not cand:
            return
        done = [0]

        def one(title):
            if self.job.cancelled:
                return
            try:
                items = self.sc_search("tracks", f"{self.artist} {title}", 60)
                self.add_entries(self.raw_to_entries(items), "title")
            except Exception as exc:
                print(f"  title search failed for {title!r}: {exc}")
            done[0] += 1
            if done[0] % 5 == 0 or done[0] == len(cand):
                self.job.update(f"Looking up each song fans mention on SoundCloud ({done[0]}/{len(cand)})…",
                                45 + 17 * done[0] / len(cand))
            if done[0] % 60 == 0:
                self.publish()
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(one, cand))
        # no YouTube title sweep: the site is nearly all protected uploads now

    def yt_title_searches(self, cand):
        limit = self.cfg["yt_titles"]
        if not limit or self.job.cancelled:
            return
        have = {self.app.libkey(t["song"]) for t in self.tracks}
        unfound = [c for c in cand if self.app.libkey(c) not in have]
        order = list(dict.fromkeys(unfound + cand))[:limit]
        done = [0]

        def one(title):
            if self.job.cancelled:
                return
            try:
                self.add_entries(self.yt_search(f"{self.artist} {title}", 6), "title")
            except Exception as exc:
                print(f"  YouTube title search failed for {title!r}: {exc}")
            done[0] += 1
            if done[0] % 5 == 0 or done[0] == len(order):
                self.job.update(f"Checking YouTube for each song ({done[0]}/{len(order)})…", 62 + 13 * done[0] / len(order))
            if done[0] % 60 == 0:
                self.publish()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(one, order))

    # ---------------------------------------------------------------- stage: leak playlists + accounts
    def playlists(self):
        n_max = self.cfg["playlists"]
        if not n_max:
            return
        qs = [f"{self.artist} unreleased", f"{self.artist} leaks", f"{self.artist} snippets", f"{self.artist} vault"]
        qs += [f"{a} unreleased" for a in self.aliases][:2]
        found = {}
        for q in qs:
            try:
                for p in self.sc_search("playlists", q, 50):
                    blob = (p.get("title") or "") + " " + ((p.get("user") or {}).get("username") or "")
                    if (self.acompact in compact(blob) or any(a in blob.lower() for a in self.aliases)) and LEAK_WORDS.search(blob):
                        found[p["id"]] = p
            except Exception as exc:
                print(f"  playlist search failed: {exc}")
        pls = sorted(found.values(), key=lambda p: -((p.get("likes_count") or 0) + (p.get("track_count") or 0) * 5))[:n_max]
        for i, p in enumerate(pls):
            if self.job.cancelled:
                return
            self.job.update(f"Opening leak playlists ({i + 1}/{len(pls)})…", 75 + 8 * (i + 1) / max(1, len(pls)))
            try:
                full = self.get_json(f"{SC}/playlists/{p['id']}?" + urllib.parse.urlencode({"client_id": self.app.client_id()}))
                tracks = full.get("tracks") or []
                complete = [t for t in tracks if t.get("title")]
                missing = [str(t["id"]) for t in tracks if not t.get("title") and t.get("id")]
                for j in range(0, len(missing), 50):
                    batch = self.get_json(f"{SC}/tracks?" + urllib.parse.urlencode(
                        {"ids": ",".join(missing[j:j + 50]), "client_id": self.app.client_id()}))
                    complete += batch if isinstance(batch, list) else batch.get("collection") or []
                self.add_entries(self.raw_to_entries(complete), "playlist", curated=True)
                self.job.bump("playlists")
            except Exception as exc:
                print(f"  playlist {p.get('id')} failed: {exc}")

    def accounts(self):
        n_max = self.cfg["accounts"]
        if not n_max:
            return
        qs = [f"{self.artist} leaks", f"{self.artist} unreleased", f"{self.artist} vault", f"{self.artist} archive"]
        qs += [f"{a} leaks" for a in self.aliases][:2]
        found = {}
        for q in qs:
            try:
                for u in self.sc_search("users", q, 50):
                    name = (u.get("username") or "") + " " + (u.get("permalink") or "")
                    desc = u.get("description") or ""
                    named = self.acompact in compact(name) or any(a in name.lower() for a in self.aliases)
                    if named and (LEAK_WORDS.search(name) or LEAK_WORDS.search(desc)) and (u.get("track_count") or 0) >= 3:
                        found[u["id"]] = u
            except Exception as exc:
                print(f"  account search failed: {exc}")
        users = sorted(found.values(), key=lambda u: -(u.get("followers_count") or 0))[:n_max]
        for i, u in enumerate(users):
            if self.job.cancelled:
                return
            self.job.update(f"Scanning leak accounts ({i + 1}/{len(users)}): {u.get('username')}…",
                            83 + 9 * (i + 1) / max(1, len(users)))
            try:
                items = self.sc_paged(f"{SC}/users/{u['id']}/tracks?limit=200", 1000)
                self.add_entries(self.raw_to_entries(items), "account", curated=True)
                self.job.bump("accounts")
            except Exception as exc:
                print(f"  account {u.get('username')} failed: {exc}")

    # ---------------------------------------------------------------- grouping + cross-reference
    def group(self):
        with self.tracks_lock:
            tracks = list(self.tracks)
        exact, buckets, groups = {}, defaultdict(list), []
        for t in sorted(tracks, key=lambda x: -x["score"]):
            key = self.app.libkey(t["song"]) or self.app.norm(t["song"])
            if not key:
                continue
            g = exact.get(key)
            if g is None:
                first = key.split()[0]
                for k2 in buckets[first] + buckets["#" + key[:3]]:
                    if abs(len(k2) - len(key)) <= 6 and SequenceMatcher(None, key, k2).ratio() >= 0.86:
                        g = exact[k2]
                        break
                if g is None:
                    g = {"key": key, "name": t["song"], "versions": []}
                    groups.append(g)
                    buckets[first].append(key)
                    buckets["#" + key[:3]].append(key)
                exact[key] = g
            g["versions"].append(t)
        return groups

    def community_lookup(self):
        idx = defaultdict(list)
        for k in self.titles:
            idx[k.split()[0]].append(k)
            idx["#" + k[:3]].append(k)

        def find(name):
            k = self.app.libkey(name)
            if not k:
                return None
            if k in self.titles:
                return self.titles[k]
            for k2 in idx[k.split()[0]] + idx["#" + k[:3]]:
                if abs(len(k2) - len(k)) <= 4 and SequenceMatcher(None, k, k2).ratio() >= 0.9:
                    return self.titles[k2]
            return None
        return find

    def popularity(self, versions, mentions):
        plays = sum((v["plays"] // 8 if v.get("platform") == "youtube" else v["plays"]) for v in versions)
        likes = sum(v.get("likes") or 0 for v in versions)
        return round(math.log10(plays + 1) * 10 + math.log10(likes + 1) * 4 + math.log10(mentions + 1) * 14
                     + (6 if versions else 0), 2)

    def pick_best(self, vs):
        variant_tags = {"snippet", "sped up", "slowed", "8d", "remix", "instrumental"}
        best = vs[0]
        if not self.job.include_variants and set(best["tags"]) & variant_tags:
            clean = [v for v in vs if not set(v["tags"]) & variant_tags]
            best = clean[0] if clean else best
        return best

    @staticmethod
    def mkey(k):
        """Matching key: also ignore filler words that upload titles often add or drop ('Comet Song' ~ 'Comet')."""
        k2 = re.sub(r"\b(song|songs|track|unreleased|leak|leaked|snippet|full|og|cdq|hq)\b", " ", k or "")
        k2 = re.sub(r"\s+", " ", k2).strip()
        return k2 or k

    def build_result(self, final=False):
        app = self.app
        groups = self.group()
        tracker = {k: d for k, d in self.titles.items() if d["order"] is not None}

        # index tracker songs by their name and alternate titles
        tkeys = {}
        for k, d in tracker.items():
            tkeys[k] = d
            tkeys.setdefault(self.mkey(k), d)
            for a in d["aliases"]:
                ak = app.libkey(a)
                if ak and len(ak) >= 3:
                    tkeys.setdefault(ak, d)
                    tkeys.setdefault(self.mkey(ak), d)
        idx = defaultdict(list)
        for k in tkeys:
            idx[k.split()[0]].append(k)
            idx["#" + k[:3]].append(k)

        def tracker_match(key):
            if key in tkeys:
                return tkeys[key]
            if self.mkey(key) in tkeys:
                return tkeys[self.mkey(key)]
            for k2 in idx[key.split()[0]] + idx["#" + key[:3]]:
                if abs(len(k2) - len(key)) <= 4 and SequenceMatcher(None, key, k2).ratio() >= 0.88:
                    return tkeys[k2]
            for k2 in idx[key.split()[0]]:  # "kelly k white hoes" vs tracker "kelly k"
                short, long_ = (key, k2) if len(key) <= len(k2) else (k2, key)
                if len(short.split()) >= 2 and long_.startswith(short + " "):
                    return tkeys[k2]
            return None

        # songs the tracker marks released/fake/unavailable (unless another row of the same song is unreleased)
        excluded = {k: e for k, e in self.tracker_excluded.items() if k not in tracker}
        ekeys = {}
        for k, e in excluded.items():
            ekeys[k] = e
            ekeys.setdefault(self.mkey(k), e)
            for a in e["aliases"]:
                ak = app.libkey(a)
                if ak and len(ak) >= 3 and ak not in tkeys:
                    ekeys.setdefault(ak, e)

        def excluded_match(key):
            if key in ekeys:
                return ekeys[key]
            if self.mkey(key) in ekeys:
                return ekeys[self.mkey(key)]
            for k2, e in ekeys.items():
                if abs(len(k2) - len(key)) <= 4 and SequenceMatcher(None, key, k2).ratio() >= 0.9:
                    return e
            return None

        attached = defaultdict(list)
        extras = []
        for g in groups:
            d = tracker_match(g["key"]) if tracker else None
            if d is not None:
                attached[id(d)] += g["versions"]
                continue
            e = excluded_match(g["key"]) if excluded else None
            if e is not None:
                e["uploads"] = e.get("uploads", 0) + len(g["versions"])
                continue  # the tracker says this one is released / fake / not available
            extras.append(g)

        find = self.community_lookup()
        songs = []
        for k, d in tracker.items():
            vs = sorted(attached.get(id(d), []), key=lambda x: -x["score"])
            mentions = d["reddit"]
            songs.append({
                "name": d["name"], "in_tracker": True, "era": d["era"], "order": d["order"],
                "best": self.pick_best(vs) if vs else None, "versions": vs, "released": None,
                "community": {"mentions": mentions, "weight": d["mentions"], "sources": sorted(d["sources"]), "info": d["info"]},
                "feature": bool(vs) and all(v.get("role") == "feature" for v in vs),
                "total_plays": sum(v["plays"] for v in vs), "pop": self.popularity(vs, mentions),
            })
        matched_titles = set()
        for g in extras:
            vs = sorted(g["versions"], key=lambda x: -x["score"])
            rel = app.released_match(g["name"], self.catalog) if self.catalog else None
            if not rel and any(v["official"] for v in vs):
                rel = next(v["title"] for v in vs if v["official"])
            c = find(g["name"])
            community = None
            if c:
                matched_titles.add(id(c))
                community = {"mentions": c["count"], "weight": c["mentions"], "sources": sorted(c["sources"]), "info": c["info"]}
            songs.append({
                "name": g["name"], "in_tracker": False, "era": "", "order": None,
                "best": self.pick_best(vs), "versions": vs, "released": rel, "community": community,
                "feature": all(v.get("role") == "feature" for v in vs),
                "total_plays": sum(v["plays"] for v in vs), "pop": self.popularity(vs, c["count"] if c else 0),
            })
        songs.sort(key=lambda s: -s["pop"])
        missing = []
        for c in sorted(self.titles.values(), key=lambda d: -d["mentions"]):
            if c["order"] is None and id(c) not in matched_titles and c["count"] >= 3:
                if not (self.catalog and app.released_match(c["name"], self.catalog)):
                    missing.append({"name": max(c["forms"], key=c["forms"].get), "mentions": c["count"],
                                    "sources": sorted(c["sources"]), "info": c["info"]})
        return {
            "artist": self.artist, "depth": self.job.depth, "partial": not final,
            "scanned": self.job.counts.get("scanned", 0), "matched": len(self.tracks),
            "catalog_size": len(self.catalog), "community_titles": len(self.titles),
            "tracker_size": len(tracker), "tracker_found": sum(1 for s_ in songs if s_["in_tracker"] and s_["versions"]),
            "songs": songs, "known_missing": missing[:150], "trackers": self.tracker_candidates,
            "tracker_excluded": sorted(({"name": e["name"], "reason": e["reason"], "info": e["info"], "era": e["era"],
                                         "uploads": e.get("uploads", 0)} for e in excluded.values()),
                                       key=lambda e: (e["reason"], e["name"].lower())),
        }

    def publish(self, final=False):
        try:
            res = self.app.mark_library(self.build_result(final))
            self.job.set_result(res)
        except Exception as exc:
            print("  publish failed:", exc)

    # ---------------------------------------------------------------- run
    def run(self):
        job = self.job
        try:
            job.update("Connecting…", 2)
            try:
                self.app.client_id()
            except Exception as exc:
                print("  client_id:", exc)
            with ThreadPoolExecutor(max_workers=3) as pool:
                cat_f = pool.submit(self.app.released_catalog, self.artist)
                com_f = pool.submit(self.community) if self.cfg["community"] else pool.submit(self.trackers)
                self.keyword_search()
                job.update("First results in. Still digging…", 30)
                try:
                    self.catalog = cat_f.result(timeout=60)
                except Exception:
                    self.catalog = {}
                self.publish()
                if com_f:
                    job.update("Reading Reddit and unreleased trackers…", 32)
                    try:
                        com_f.result(timeout=600)
                    except Exception as exc:
                        print("  community stage failed:", exc)
            job.update(None, 45)
            if not job.cancelled:
                self.title_searches()
                self.publish()
            if not job.cancelled:
                self.playlists()
            if not job.cancelled:
                self.accounts()
            job.update("Grouping and ranking songs…", 95)
            self.publish(final=True)
            job.update("Cancelled. Showing what was found." if job.cancelled else "Done", 100)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            job.error = str(exc)[:300]
            self.publish(final=True)
        finally:
            job.done = True


def start(app, artist, depth="normal", include_variants=True, tracker_url=""):
    job = Job(artist, depth, include_variants, tracker_url)
    JOBS[job.id] = job
    for jid in [j for j, x in JOBS.items() if x.done and time.time() - x.started > 3600]:
        JOBS.pop(jid, None)
    threading.Thread(target=DeepSearch(app, job).run, daemon=True).start()
    return job
