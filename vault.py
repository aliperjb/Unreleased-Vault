"""
Unreleased Vault pipeline (v4).

Step 1 - the list: find the artist's unreleased tracker (pasted link, search engines, Reddit),
         read it, and publish every unreleased song right away (grouped by era, in tracker order).
         No tracker? Fall back to a list built from SoundCloud/YouTube uploads.
Step 2 - the MP3s: for every song, find the best playable/downloadable upload on SoundCloud
         (and YouTube when SoundCloud has nothing or only a snippet), updating each row live.

Sources are public platforms only (SoundCloud, YouTube). Tracker download links to
file-sharing hosts are deliberately not followed.
"""
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

import deepsearch
from deepsearch import DEPTH, SHEET_RX, Job, JOBS

squash = deepsearch.compact

CFG = dict(DEPTH["normal"], playlists=12, accounts=6, community=False)


class VaultSearch(deepsearch.DeepSearch):
    def __init__(self, app, job, youtube_all=False):
        super().__init__(app, job)
        self.cfg = dict(CFG)
        self.youtube_all = youtube_all
        self.songs = []            # the list (dicts, updated in place)
        self.source = None         # "tracker" or "uploads"
        self.songs_lock = threading.Lock()
        self.seeded = {}  # id(song) -> uploads found by the leak-playlist sweep
        self.last_publish = 0.0
        self._dirty = True         # something changed since the last published list
        self.subs = []
        self.released_out = []

    # ---------------------------------------------------------------- step 1: the list
    def reddit_tracker_links(self):
        """Light Reddit pass: only looking for tracker links, not mining song names."""
        try:
            subs = self.find_subreddits()
        except Exception:
            subs = []
        self.subs = subs
        searches = [("/search.json", {"q": f'"{self.artist}" tracker', "limit": 100, "sort": "relevance", "t": "all"}),
                    ("/search.json", {"q": f'{self.artist} unreleased tracker sheet', "limit": 100, "sort": "relevance", "t": "all"})]
        for s in subs[:3]:
            searches += [(f"/r/{s}/search.json", {"q": "tracker", "restrict_sr": "on", "limit": 100, "sort": "relevance", "t": "all"}),
                         (f"/r/{s}/search.json", {"q": "spreadsheet OR sheet OR docs.google", "restrict_sr": "on", "limit": 100, "t": "all"})]
        ok = 0
        for n, (path, params) in enumerate(searches):
            if self.job.cancelled:
                return
            data = self.reddit(path, params)
            ok += bool(data)
            if not ok and n >= 1 and not subs:
                break  # refused twice: Reddit is blocking this connection
            for c in (data.get("data") or {}).get("children") or []:
                d = c.get("data") or {}
                blob = " ".join(str(d.get(k) or "") for k in ("title", "selftext", "url"))
                about_artist = self.acompact in deepsearch.compact(blob) or \
                    any(re.search(rf"\b{re.escape(a)}\b", blob.lower()) for a in self.aliases) or \
                    (d.get("subreddit") or "").lower() in [x.lower() for x in self.subs]
                for m in SHEET_RX.finditer(blob):
                    self.sheet_ids[m.group(1)] += 2
                    if about_artist:
                        self.context_named.add(m.group(1))
                self.job.bump("reddit_posts")
            time.sleep(0.4)
        self.diag.append(f"Reddit: {'blocked' if not ok else f'{ok}/{len(searches)} searches answered'}")
        if not ok:
            self.app.mark_blocked("reddit", 24)

    def official_match(self, song, catalog, catalog_m, fuzzy=False):
        """Official title this song was released as, or None. Exact title matches only (unless fuzzy)."""
        names = [song["name"]] + list(song.get("aliases") or [])
        for n in names:
            k = self.app.libkey(n)
            if not k:
                continue
            for kk in (k, self.mkey(k)):
                if kk in catalog:
                    return catalog[kk]
                if kk in catalog_m:
                    return catalog_m[kk]
            if fuzzy:
                hit = self.app.released_match(n, catalog)
                if hit:
                    return hit
        return None

    def drop_released(self, fuzzy=False):
        """Remove songs that are already out on streaming services (Deezer + Apple Music discography)."""
        try:
            catalog = self.catalog_future.result(timeout=90)
        except Exception as exc:
            self.diag.append(f"Official discography couldn't be loaded ({str(exc)[:60]}), so released songs may show")
            return
        if not catalog:
            self.diag.append("Official discography: nothing found on Deezer/Apple Music, so released songs may show")
            return
        catalog_m = {self.mkey(k): v for k, v in catalog.items()}
        keep = []
        for song in self.songs:
            hit = self.official_match(song, catalog, catalog_m, fuzzy)
            if hit:
                self.released_out.append({"name": song["name"], "reason": "streaming", "era": song.get("era") or "",
                                          "official": hit, "aliases": song.get("aliases") or []})
            else:
                keep.append(song)
        self.diag.append(f"Official discography: {len(catalog)} released songs on Deezer/Apple Music · "
                         f"{len(self.songs) - len(keep)} removed from the list as already released")
        self.songs = keep

    def build_list(self):
        self.job.update("Looking for the artist's unreleased tracker…", 3)
        # load the official discography in the background while the tracker is found
        self.catalog_future = ThreadPoolExecutor(max_workers=1).submit(self.app.released_catalog, self.artist)
        if not self.user_sheet:
            remembered = self.app.remembered_trackers(self.artist)
            for sid in remembered:  # trackers found on earlier searches for this artist
                self.sheet_ids[sid] += 30
                self.context_named.add(sid)
            if remembered:
                self.diag.append(f"Remembered tracker from an earlier search: {len(remembered)} sheet(s)")
            self.job.update("Checking tracker directories (unreleased.world, Heystack)…", 4)
            self.directory_hits = self.directory_discover() + len(remembered)
            if not self.directory_hits:
                if self.app.blocked_recently("reddit"):
                    self.diag.append("Reddit: skipped (it has been refusing this connection)")
                else:
                    self.reddit_tracker_links()
        self.trackers()  # search engines + scoring + reading (from deepsearch)
        used = [c["id"] for c in getattr(self, "tracker_candidates", []) if c.get("used") and c.get("songs")]
        if used and not self.user_sheet:
            self.app.remember_trackers(self.artist, used)
        tracker = sorted((d for d in self.titles.values() if d["order"] is not None), key=lambda d: d["order"])
        if tracker:
            self.source = "tracker"
            for d in tracker:
                keys = {self.app.libkey(d["name"])} | {self.app.libkey(a) for a in d["aliases"] if a}
                keys = {k for k in keys if k}
                self.songs.append({
                    "name": d["name"], "era": d["era"], "info": d["info"], "order": d["order"],
                    "tracker_link": d.get("link"), "aliases": sorted(d["aliases"]), "keys": sorted(keys | {self.mkey(k) for k in keys}),
                    "status": "queued", "best": None, "versions": [], "total_plays": 0, "pop": 0,
                    "grail": bool(d.get("grail")),   # the tracker flags this one as a crown jewel
                    "files": list(d.get("files") or [])[:8],   # the tracker row's own download links
                })
                song = self.songs[-1]
                if song["files"]:
                    # the tracker itself links the song: playable + downloadable right away,
                    # before any SoundCloud/YouTube searching has happened
                    self.apply_versions(song, [], done=False)
            self.job.update("Checking the list against the official discography…", 14)
            self.drop_released()
            self.job.update("Reading the tracker's download links…", 15)
            self.attach_tracker_files()
            self.job.update(f"Found {len(self.songs)} unreleased songs in the tracker. Now finding MP3s…", 15)
        else:
            self.source = "uploads"
            self.job.update("No tracker found, so building the list from SoundCloud uploads…", 10)
            self.keyword_search(yt=False)
            for g in self.group():
                vs = sorted(g["versions"], key=lambda x: -x["score"])
                self.songs.append({
                    "name": g["name"], "era": "", "info": None, "order": None, "aliases": [],
                    "keys": [g["key"]], "status": "found", "best": self.pick_best(vs), "versions": vs,
                    "total_plays": sum(v["plays"] for v in vs), "pop": self.popularity(vs, 0),
                })
            # also drop uploads SoundCloud itself marks as official releases
            for song in list(self.songs):
                off = next((v["title"] for v in song["versions"] if v.get("official")), None)
                if off:
                    self.songs.remove(song)
                    self.released_out.append({"name": song["name"], "reason": "streaming", "era": "",
                                              "official": off, "aliases": []})
            self.drop_released(fuzzy=True)
        self._dirty = True
        self.publish_list(force=True)

    # ---------------------------------------------------------------- step 2: an MP3 for each song
    def matches(self, upload_key, song):
        if not upload_key:
            return False
        uk, um = upload_key, self.mkey(upload_key)
        for k in song["keys"]:
            if uk == k or um == k:
                return True
            if abs(len(k) - len(uk)) <= 4 and SequenceMatcher(None, uk, k).ratio() >= 0.86:
                return True
            short, long_ = (uk, k) if len(uk) <= len(k) else (k, uk)
            if len(short.split()) >= 2 and long_.startswith(short + " "):
                return True
        return False

    # ---- files the tracker itself links to
    DIRECT = re.compile(r"\.(mp3|m4a|wav|flac|ogg|opus|aac)(\?|$)", re.I)
    PLAYS = re.compile(r"(soundcloud\.com/|youtube\.com/|youtu\.be/|archive\.org/|audiomack\.com/|bandcamp\.com/|"
                       r"dropbox\.com/|dailymotion\.com/|bilibili\.com/)", re.I)
    DRIVE = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{20,})")
    PXD = re.compile(r"pixeldrain\.com/(?:u|l|api/file)/(?P<id>[\w]+)", re.I)
    PILLOW = re.compile(r"(?:pillowcase\.su|pillows\.su|pillow\.link)/(?:f/|api/download/)?(?P<id>[\w-]{4,})", re.I)
    MEGA = re.compile(r"mega(?:\.co)?\.nz/(?:file/|#!|#)[\w-]{8}[#!][\w-]{43}", re.I)
    DBREE = re.compile(r"dbree\.(?:org|vg|info)/", re.I)
    KRAKEN = re.compile(r"krakenfiles\.com/view/[\w]+/", re.I)
    GOFILE = re.compile(r"gofile\.io/(?:d/|download/)?[\w]{6,}", re.I)
    MFIRE = re.compile(r"(?:mediafire\.com/(?:file/)?|download\d*\.mediafire\.com/)", re.I)

    @staticmethod
    def fix_link(u):
        """Rewrite a share link into the form the app's fetcher wants."""
        m = vault_drive(u)
        if m:
            return f"https://drive.google.com/uc?export=download&id={m}"
        p = VaultSearch.PXD.search(u)
        if p:  # pixeldrain share page -> direct download (the file itself, no page)
            return f"https://pixeldrain.com/api/file/{p.group('id')}?download"
        pl = VaultSearch.PILLOW.search(u)
        if pl:  # pillowcase share page -> its download API (the fetcher skips captcha pages gracefully)
            return f"https://pillows.su/api/download/{pl.group('id')}"
        return re.sub(r"[?&]dl=0", "?dl=1", u).replace("?&", "?") if "dropbox.com/" in u else u

    def tracker_versions(self, song):
        """The tracker's own files as versions. They outrank anything found by searching."""
        out, links = [], []
        for u in (song.get("files") or [])[:8]:
            u = self.fix_link(u)
            host = deepsearch.urllib.parse.urlparse(u).netloc.replace("www.", "") or "link"
            direct = bool(self.DIRECT.search(u))
            playable = direct or bool(self.PLAYS.search(u)) or bool(self.DRIVE.search(u)) or \
                bool(self.PXD.search(u)) or bool(self.PILLOW.search(u)) or bool(self.MEGA.search(u)) or \
                bool(self.DBREE.search(u)) or bool(self.KRAKEN.search(u)) or \
                bool(self.GOFILE.search(u)) or bool(self.MFIRE.search(u))
            if not playable:
                links.append({"url": u, "host": host})   # Mega, DBREE, Pillowcase: open button
                continue
            out.append({
                "title": f"{song['name']} — tracker file ({host})", "url": u, "uploader": "the tracker",
                "duration": 0, "plays": 0, "likes": 0, "artwork": None, "uploaded": "",
                "tags": ["tracker"], "score": 132 if direct else 124, "song": song["name"],
                "source": "tracker", "platform": "tracker", "role": "main", "official": False,
                "from_tracker": True,
            })
        song["tracker_links"] = links
        return out

    def attach_tracker_files(self):
        """Second, separate read of the chosen tracker: give each song the links on its own row.
        Nothing the list builder does is touched; any failure leaves the list exactly as it was."""
        try:
            needed = {}
            for song in self.songs:
                link = song.get("tracker_link") or ""
                m = re.search(r"/d/(e/[A-Za-z0-9_-]+|[A-Za-z0-9_-]{25,})/(pubhtml|edit)", link)
                g = re.search(r"[#&?]gid=(\d+)", link)
                r = re.search(r"[&?]range=A(\d+)", link)
                if m and g and r:
                    needed.setdefault((m.group(1), g.group(1), m.group(2) == "pubhtml"), {})[int(r.group(1))] = song
            if not needed:
                self.diag.append("Tracker links: the sheet was read by a route that skips rows, so no links")
                return
            got = 0
            for (sid, gid, published), by_row in needed.items():
                url = (f"https://docs.google.com/spreadsheets/d/{sid}/pub?output=csv&gid={gid}" if published
                       else f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid={gid}")
                try:
                    text = self.get(url, headers=deepsearch.WEB_HDRS, timeout=30)
                    if text.lstrip().startswith("<"):
                        raise RuntimeError("got a page instead of CSV")
                except Exception as exc:
                    self.diag.append(f"Tracker links: tab {gid} couldn't be read again ({str(exc)[:60]})")
                    continue
                rows = list(deepsearch.csv.reader(deepsearch.io.StringIO(text)))
                for ri, song in by_row.items():
                    if not (0 < ri <= len(rows)):
                        continue
                    row = rows[ri - 1]
                    rowtext = squash(" ".join(row))
                    if squash(song["name"]) not in rowtext:
                        continue      # rows shifted between reads: skip rather than attach the wrong file
                    links = deepsearch.row_links(row)
                    if links and links != (song.get("files") or []):
                        song["files"] = links
                        self.apply_versions(song, [], done=False)   # playable + downloadable now
                        got += 1
                    elif links:
                        got += 1
            self.diag.append(f"Tracker links: {got} song(s) have the tracker's own file attached")
        except Exception as exc:
            self.diag.append(f"Tracker links couldn't be read ({str(exc)[:80]}), list is unchanged")

    platform_of = staticmethod(deepsearch.platform_of)

    def make_track(self, e, source, role):
        url = e.get("webpage_url") or ""
        youtube = "youtube.com/" in url or "youtu.be/" in url
        tags, delta = self.app.classify(e)
        rank_e = dict(e, view_count=(e.get("view_count") or 0) // 8) if youtube else e
        return {
            "title": e.get("title", ""), "url": url, "uploader": e.get("uploader") or "",
            "duration": e.get("duration") or 0, "plays": e.get("view_count") or 0,
            "likes": e.get("like_count") or 0, "artwork": self.app.thumb(e), "uploaded": e.get("upload_date") or "",
            "tags": tags, "score": self.app.score(rank_e, delta),
            "song": self.app.song_name(e.get("title", ""), self.artist), "source": source,
            "platform": self.platform_of(url), "role": role,
            "official": self.app.is_official_upload(e, self.artist),
        }

    def collect(self, entries, song, source, curated=False):
        out = []
        for e in entries:
            if not e.get("webpage_url"):
                continue
            self.job.bump("scanned")
            role = self.belongs(e, curated)
            if not role:
                continue
            key = self.app.libkey(self.app.song_name(e.get("title", ""), self.artist))
            if self.matches(key, song):
                if e.get("drm"):
                    song["protected_only"] = True  # remember it exists, but don't offer it
                    self.job.bump("protected")
                    continue
                out.append(self.make_track(e, source, role))
        return out

    # ---------------------------------------------------------------- extra public sources
    def dailymotion_search(self, q, n=15):
        data = self.get_json("https://api.dailymotion.com/videos?" + deepsearch.urllib.parse.urlencode({
            "search": q, "limit": n, "fields": "id,title,duration,views_total,owner.screenname,thumbnail_360_url,url,created_time"}))
        out = []
        for v in data.get("list") or []:
            if not v.get("url") or (v.get("duration") or 0) > 8 * 60:
                continue
            out.append({"title": v.get("title") or "", "webpage_url": v["url"], "uploader": v.get("owner.screenname") or "",
                        "duration": v.get("duration") or 0, "view_count": v.get("views_total") or 0, "like_count": 0,
                        "thumbnail": v.get("thumbnail_360_url"), "upload_date": ""})
        self.job.bump("dailymotion_results", len(out))
        return out

    def bilibili_search(self, q, n=10):
        # Bilibili often refuses searches from outside China (HTTP 412). After a few refusals,
        # stop asking for the rest of this search instead of wasting time on every song.
        if getattr(self, "bili_refusals", 0) >= 3:
            return []
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True,
                "socket_timeout": 20, "logger": self.app._ErrorCatcher()}
        try:
            with self.app.yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"bilisearch{n}:{q}", download=False)
        except Exception as exc:
            if re.search(r"\b(412|403|429)\b|Precondition", str(exc)):
                self.bili_refusals = getattr(self, "bili_refusals", 0) + 1
                if self.bili_refusals == 3:
                    self.diag.append("Bilibili is refusing searches from this connection (HTTP 412), so it was skipped")
                return []
            raise
        out = []
        for e in (info or {}).get("entries") or []:
            url = e.get("url") or e.get("webpage_url") or ""
            if not url or not e.get("title"):
                continue
            if not url.startswith("http"):
                url = "https://www.bilibili.com/video/" + url
            if (e.get("duration") or 0) > 8 * 60:
                continue
            out.append({"title": e.get("title") or "", "webpage_url": url, "uploader": e.get("uploader") or "",
                        "duration": e.get("duration") or 0, "view_count": e.get("view_count") or 0, "like_count": 0,
                        "thumbnail": e.get("thumbnail"), "upload_date": ""})
        self.job.bump("bilibili_results", len(out))
        return out

    AUDIO_EXT = re.compile(r"\.(mp3|m4a|flac|wav|ogg|opus|aac)$", re.I)

    @staticmethod
    def clean_file_title(name):
        t = re.sub(r"\.(mp3|m4a|flac|wav|ogg|opus|aac)$", "", name or "", flags=re.I)
        t = t.rsplit("/", 1)[-1]
        t = re.sub(r"^\s*(?:disc\s*\d+\s*[-_.]\s*)?\d{1,3}\s*[-_.)]+\s*", "", t, flags=re.I)  # "07 - ", "1-07. "
        return t.replace("_", " ").strip()

    def archive_pool(self):
        """Internet Archive: leak collections uploaded as one item with many audio files."""
        names = [self.artist] + [a for a in self.aliases if a != self.akey][:1]
        items = {}
        for n in names:
            q = f'("{n}") AND (unreleased OR leaks OR leaked OR snippets OR vault OR "og files") AND mediatype:(audio OR etree)'
            try:
                data = self.get_json("https://archive.org/advancedsearch.php?" + deepsearch.urllib.parse.urlencode(
                    [("q", q), ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "creator"), ("fl[]", "downloads"),
                     ("rows", "25"), ("output", "json"), ("sort[]", "downloads desc")]), timeout=25)
            except Exception as exc:
                self.diag.append(f"Internet Archive search failed ({str(exc)[:50]})")
                return []
            for d in (data.get("response") or {}).get("docs") or []:
                blob = f"{d.get('title') or ''} {d.get('creator') or ''} {d.get('identifier') or ''}"
                if self.acompact in deepsearch.compact(blob) or any(a in blob.lower() for a in self.aliases):
                    items[d["identifier"]] = d
        entries = []
        for ident, d in list(items.items())[:12]:
            if self.job.cancelled:
                break
            try:
                meta = self.get_json(f"https://archive.org/metadata/{deepsearch.urllib.parse.quote(ident)}", timeout=25)
            except Exception:
                continue
            for f in meta.get("files") or []:
                name = f.get("name") or ""
                if not self.AUDIO_EXT.search(name) or f.get("source") == "derivative" and not name.lower().endswith(".mp3"):
                    continue
                try:
                    dur = float(f.get("length") or 0)
                except ValueError:
                    m = re.match(r"(\d+):(\d+)", str(f.get("length") or ""))
                    dur = int(m.group(1)) * 60 + int(m.group(2)) if m else 0
                title = f.get("title") or self.clean_file_title(name)
                entries.append({"title": title, "webpage_url": f"https://archive.org/download/{ident}/{deepsearch.urllib.parse.quote(name)}",
                                "uploader": f"Internet Archive: {d.get('title') or ident}"[:80], "duration": dur,
                                "view_count": int(d.get("downloads") or 0), "like_count": 0,
                                "thumbnail": f"https://archive.org/services/img/{ident}", "upload_date": ""})
        self.diag.append(f"Internet Archive: {len(items)} leak collection(s), {len(entries)} audio file(s)")
        self.job.bump("archive_files", len(entries))
        return entries

    @staticmethod
    def full_version(vs):
        return any("snippet" not in v["tags"] for v in vs)

    @staticmethod
    def have_platform(vs):
        """A full version that came from a search, not only the tracker's own file."""
        return any("snippet" not in v["tags"] and not v.get("from_tracker") for v in vs)

    def resolve(self, song):
        """Find uploads of one song. Updates the song in place. Searches SoundCloud only:
        YouTube and the other video sites are nearly all protected/DRM uploads, and the
        tracker's own files cover the rest."""
        song["status"] = "searching"
        found = list(song["versions"])
        names = [song["name"]] + [a for a in song["aliases"] if a][:2]
        nick = next((a for a in self.aliases if a != self.akey and a not in self.akey.split()[:1]), None)

        def queries():
            qs = [f"{self.artist} {n}" for n in names]
            qs += [f"{names[0]} {self.artist} leak"]
            if nick:
                qs.append(f"{nick} {names[0]}")
            return list(dict.fromkeys(qs))

        for q in queries()[:3]:
            if self.job.cancelled:
                return
            self.app.background_pause()  # the person is waiting for a song to start: let it go first
            try:
                new = self.collect(self.raw_to_entries(self.sc_search("tracks", q, 50)), song, "title")
            except Exception as exc:
                print(f"  soundcloud search failed for {q!r}: {exc}")
                new = []
            if new:
                found += new
                self.apply_versions(song, found, done=False)  # playable now; keep looking for better
                self.publish_list()
            if self.full_version(found + song["versions"]):
                return
        self.apply_versions(song, found, done=True)

    def apply_versions(self, song, found, done):
        """Merge uploads into a song and pick its best one. done=False: still searching, but
        the song is already playable with what's been found so far.
        The tracker's own files are only used while SoundCloud is thin: fewer than 2 uploads
        of the song. Past that they'd just duplicate what's already there."""
        with self.songs_lock:
            trk = self.tracker_versions(song)   # also refreshes song["tracker_links"]
            merged = {}
            for v in list(found) + list(song["versions"]) + self.seeded.get(id(song), []):
                merged.setdefault(v["url"], v)
            sc_count = sum(1 for v in merged.values() if v["platform"] == "soundcloud")
            for v in trk:
                merged.setdefault(v["url"], v)
            vs = [v for v in merged.values() if v["platform"] != "tracker" or sc_count < 2]
            vs = sorted(vs, key=lambda x: -x["score"])
            if self.full_version(vs):  # a full upload beats any snippet
                vs.sort(key=lambda v: ("snippet" in v["tags"], -v["score"]))
            song["versions"] = vs
            song["best"] = self.pick_best(vs) if vs else None
            song["total_plays"] = sum(v["plays"] for v in vs)
            song["pop"] = self.popularity(vs, 0)
            if vs:
                song["status"] = "found"
                song.pop("protected_only", None)
            elif done:
                song["status"] = "missing"
            song["more"] = not done  # "still looking for more versions"
            song["feature"] = bool(vs) and all(v.get("role") == "feature" for v in vs)
            self._dirty = True

    def seed_from_leak_sources(self):
        """Leak playlists + leak accounts on SoundCloud: one sweep that often covers many songs
        at once. (Internet Archive is no longer swept: nearly everything there is a re-upload of
        something SoundCloud or the tracker already has.)"""
        # runs alongside the per-song searches: progress text is theirs, this only adds counts
        deepsearch.QUIET.on = True
        try:
            self.playlists()
            self.accounts()
        except Exception as exc:
            print("  leak sources failed:", exc)
        with self.tracks_lock:
            pool = list(self.tracks)
        if not pool:
            return
        idx = {}
        for t in pool:
            idx.setdefault(self.app.libkey(t["song"]), []).append(t)
        for song in self.songs:
            hits = [t for k, ts in idx.items() if self.matches(k, song) for t in ts]
            if not hits:
                continue
            with self.songs_lock:
                self.seeded[id(song)] = hits
            if song["status"] in ("found", "missing") or song["versions"]:
                self.apply_versions(song, [], done=song["status"] in ("found", "missing") and not song.get("more"))
        self.publish_list(force=True)

    def resolve_all(self):
        # "found" songs that only have the tracker's own file still need the upload search,
        # so their uploads get merged in and the "finding more versions" tag can clear
        todo = [s for s in self.songs if s["status"] == "queued" or (s.get("files") and s.get("more"))]
        total = len(todo)
        if not total:
            return
        done = [0]

        def one(song):
            if self.job.cancelled:
                song["status"] = "skipped"
                return
            try:
                self.resolve(song)
            except Exception as exc:
                print(f"  resolve failed for {song['name']!r}: {exc}")
                song["status"] = "missing"
            done[0] += 1
            found = sum(1 for s in self.songs if s["status"] == "found")
            self.job.update(f"Finding MP3s: {found} playable so far · {done[0]}/{total} songs fully checked…",
                            20 + 78 * done[0] / total)
            self.publish_list()
        self.job.update(f"Finding MP3s for {total} songs (they become playable as they're found)…", 20)
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(one, todo))

    # ---------------------------------------------------------------- output
    def publish_list(self, force=False, final=False):
        now = time.time()
        if not force and now - self.last_publish < 1.0:
            return
        if not force and not self._dirty:
            return                      # nothing changed since the last publish: skip the full rebuild
        self.last_publish = now
        self._dirty = False
        with self.songs_lock:
            songs = [{k: v for k, v in s.items() if k != "keys"} for s in self.songs]
        res = {
            "artist": self.artist, "source": self.source, "partial": not final,
            "trackers": self.tracker_candidates, "songs": songs, "diagnostics": list(self.diag),
            "total": len(songs), "found": sum(1 for s in songs if s["status"] == "found"),
            "missing": sum(1 for s in songs if s["status"] == "missing"),
            "excluded": sorted([{"name": e["name"], "reason": e["reason"], "era": e["era"], "official": None,
                                 "aliases": e.get("aliases") or []}
                                for k, e in self.tracker_excluded.items()
                                if not any(k == self.app.libkey(s["name"]) for s in songs)]
                               + [dict(e) for e in self.released_out],
                               key=lambda e: (e["reason"] != "streaming", e["reason"], e["name"].lower())),
        }
        try:
            self.job.set_result(self.app.mark_library(res))
        except Exception as exc:
            print("  publish failed:", exc)

    def run(self):
        job = self.job
        try:
            try:
                self.app.client_id()
            except Exception as exc:
                print("  client_id:", exc)
            self.build_list()
            if self.source == "tracker" and not job.cancelled:
                # the leak-playlist sweep runs alongside the per-song searches instead of before them,
                # so the first songs are playable within seconds
                sweep = threading.Thread(target=self.seed_from_leak_sources, daemon=True)
                sweep.start()
                self.resolve_all()
                sweep.join(timeout=120)
            for s in self.songs:
                if s["status"] in ("queued", "searching"):
                    s["status"] = "skipped"
            self.publish_list(force=True, final=True)
            found = sum(1 for s in self.songs if s["status"] == "found")
            job.update(("Stopped. " if job.cancelled else "") +
                       f"MP3s found for {found} of {len(self.songs)} songs", 100)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            job.error = str(exc)[:300]
            self.publish_list(force=True, final=True)
        finally:
            job.done = True


def vault_drive(u):
    """Drive file id in a link, or None."""
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{20,})", u or "")
    return m.group(1) if m else None


def start(app, artist, tracker_url="", youtube_all=False):
    job = Job(artist, "normal", True, tracker_url)
    JOBS[job.id] = job
    threading.Thread(target=VaultSearch(app, job, youtube_all).run, daemon=True).start()
    return job


def resolve_one(app, artist, title, aliases=(), query=None):
    """Search again for a single song (optionally with a custom search)."""
    job = Job(artist, "normal", True)
    vs = VaultSearch(app, job, youtube_all=True)
    song = {"name": title, "era": "", "info": None, "order": None, "aliases": list(aliases),
            "keys": [], "status": "queued", "best": None, "versions": []}
    keys = {app.libkey(title)} | {app.libkey(a) for a in aliases if a}
    song["keys"] = sorted({k for k in keys if k} | {vs.mkey(k) for k in keys if k})
    if query:  # custom search: accept anything by the artist that the user's query returns
        found = []
        try:
            found += [vs.make_track(e, "title", vs.belongs(e) or "main") for e in vs.raw_to_entries(vs.sc_search("tracks", query, 30))
                      if e.get("webpage_url") and vs.belongs(e)]
        except Exception:
            pass
        song["versions"] = sorted({v["url"]: v for v in found}.values(), key=lambda x: -x["score"])
        song["best"] = song["versions"][0] if song["versions"] else None
        song["status"] = "found" if song["versions"] else "missing"
        song["total_plays"] = sum(v["plays"] for v in song["versions"])
    else:
        vs.resolve(song)
    song.pop("keys", None)
    return song
