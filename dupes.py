"""
Duplicate finder: listens to every song in the Spotify folder and groups files that are the same recording,
even when names, tags, bitrate, volume, encoding or length differ (a trimmed intro, a snippet of the full song).

How it listens:
  1. ffmpeg decodes each file to mono 5512 Hz audio.
  2. A spectral fingerprint is built (Haitsma-Kalker style): for every ~46 ms frame, 33 log-spaced frequency
     bands between 300 and 2000 Hz; each of the 32 bits says whether the energy difference between neighbouring
     bands went up or down compared with the previous frame. This survives re-encoding and volume changes.
  3. Every pair of songs is lined up in time with a cross-correlation of their loudness contours, and the
     fingerprints are compared at the best few alignments. Same recording -> few differing bits (< ~30%);
     different songs -> about 50%.
Fingerprints are cached, so re-scans only process new or changed files.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

SR = 5512
WIN = 2048
HOP = 256                      # ~46 ms
MAX_SECONDS = 600
BANDS = np.geomspace(300, 2000, 34)
AUDIO_EXT = {".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac"}
CACHE = Path.home() / ".unreleased_vault_fingerprints"
# Calibrated on real leaks: copies of the same recording differ in ~5-11% of bits, alternate versions or
# different songs over the same beat ~13-20%, unrelated songs ~45%+.
MATCH_BER = 0.13               # same recording
SIMILAR_BER = 0.20             # same beat / alternate version: shown, never auto-selected
MIN_OVERLAP_S = 12             # need at least this much matching audio
_POP = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

JOBS = {}


# ----------------------------------------------------------------------------- fingerprinting
def decode(path, ffmpeg):
    flags = 0x08000000 if sys.platform.startswith("win") else 0
    r = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(SR),
                        "-t", str(MAX_SECONDS), "-f", "s16le", "-"], capture_output=True, creationflags=flags)
    if r.returncode != 0 and not r.stdout:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[-200:] or "ffmpeg failed")
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def fingerprint(x):
    n = 1 + (len(x) - WIN) // HOP
    if n < 40:
        return None
    window = np.hanning(WIN).astype(np.float32)
    freqs = np.fft.rfftfreq(WIN, 1 / SR)
    edges = np.searchsorted(freqs, BANDS)
    energies = np.empty((n, 33), dtype=np.float64)
    for start in range(0, n, 1024):  # chunks keep memory small for long files
        m = min(1024, n - start)
        idx = (np.arange(WIN)[None, :] + HOP * (start + np.arange(m))[:, None])
        spec = np.abs(np.fft.rfft(x[idx] * window, axis=1)) ** 2
        energies[start:start + m] = np.add.reduceat(spec, edges[:-1], axis=1)[:, :33]
    d = energies[:, :-1] - energies[:, 1:]                 # band-to-band differences (n, 32)
    bits = (d[1:] - d[:-1]) > 0                            # change over time (n-1, 32)
    fp = np.packbits(bits, axis=1, bitorder="little").view("<u4").ravel()
    loud = np.log10(energies.sum(axis=1)[1:] + 1e-12)
    floor = np.median(loud) - 3.0                          # silence = 30 dB+ below the song's typical level
    env = np.maximum(loud, floor)                          # so silent stretches don't dominate the alignment
    return {"fp": fp, "env": env.astype(np.float32), "active": loud > floor}


def cache_key(path):
    st = os.stat(path)
    return hashlib.sha1(f"{path}|{st.st_size}|{int(st.st_mtime)}|v2".encode()).hexdigest()  # fingerprint format v2


def get_fp(path, ffmpeg):
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / (cache_key(path) + ".npz")
    if f.exists():
        try:
            z = np.load(f)
            return {"fp": z["fp"], "env": z["env"], "active": z["active"]}, True
        except Exception:
            pass
    fpd = fingerprint(decode(path, ffmpeg))
    if fpd is not None:
        np.savez_compressed(f, **fpd)
    return fpd, False


# ----------------------------------------------------------------------------- comparing
def ber_at(a, b, lag):
    """Share of differing bits when b is shifted by `lag` frames against a, over loud frames only."""
    if lag >= 0:
        fa, fb = a["fp"][lag:], b["fp"]
        ma, mb = a["active"][lag:], b["active"]
    else:
        fa, fb = a["fp"], b["fp"][-lag:]
        ma, mb = a["active"], b["active"][-lag:]
    m = min(len(fa), len(fb))
    if m <= 0:
        return 1.0, 0
    keep = ma[:m] & mb[:m]
    k = int(keep.sum())
    if k == 0:
        return 1.0, 0
    x = np.bitwise_xor(fa[:m][keep], fb[:m][keep])
    diff = int(_POP[x.view(np.uint8)].sum())
    return diff / (32.0 * k), k


def candidate_lags(a, b, top=4):
    """Best time alignments from cross-correlating the loudness contours."""
    ea = (a["env"] - a["env"].mean()) / (a["env"].std() + 1e-6)
    eb = (b["env"] - b["env"].mean()) / (b["env"].std() + 1e-6)
    size = 1 << int(np.ceil(np.log2(len(ea) + len(eb))))
    xc = np.fft.irfft(np.fft.rfft(ea, size) * np.conj(np.fft.rfft(eb, size)), size)
    lags = np.argsort(xc)[::-1][:top * 6]
    out = []
    for L in lags:
        L = int(L)
        L = L if L < size // 2 else L - size
        if all(abs(L - o) > 3 for o in out):
            out.append(L)
        if len(out) >= top:
            break
    return out


def compare(a, b, limit=MATCH_BER):
    """(matches_within_limit, bit_error_rate, matched_seconds, lag)"""
    best = (1.0, 0, 0)
    for lag in candidate_lags(a, b):
        for d in (-1, 0, 1):
            ber, k = ber_at(a, b, lag + d)
            if ber < best[0] and k * HOP / SR >= MIN_OVERLAP_S * 0.5:
                best = (ber, k, lag + d)
    ber, k, lag = best
    secs = k * HOP / SR
    shorter = min(len(a["fp"]), len(b["fp"])) * HOP / SR
    need = min(MIN_OVERLAP_S, max(6.0, shorter * 0.8))   # short snippets only need to match most of themselves
    return ber <= limit and secs >= need, round(ber, 3), round(secs, 1), lag


def candidate_pairs(fps, min_votes=6, max_bucket=60):
    """Pairs of songs that share many identical 32-bit frames at a consistent time offset.
    Same recording: 5-25% of frames match exactly. Different songs: almost none. Returns {(i, j): lag}."""
    vals, fid, fidx = [], [], []
    for i, f in enumerate(fps):
        idx = np.flatnonzero(f["active"][:len(f["fp"])])
        vals.append(f["fp"][idx])
        fid.append(np.full(len(idx), i, dtype=np.int64))
        fidx.append(idx.astype(np.int64))
    if not vals:
        return {}
    v, fi, fx = np.concatenate(vals), np.concatenate(fid), np.concatenate(fidx)
    order = np.argsort(v, kind="stable")
    v, fi, fx = v[order], fi[order], fx[order]
    starts = np.flatnonzero(np.r_[True, v[1:] != v[:-1]])
    lens = np.diff(np.r_[starts, len(v)])
    A, B, X = [], [], []
    two = starts[lens == 2]  # most shared values occur exactly twice: handle them all at once
    if len(two):
        A.append(fi[two]); B.append(fi[two + 1]); X.append(fx[two] - fx[two + 1])
    for s0, L in zip(starts[(lens > 2) & (lens <= max_bucket)], lens[(lens > 2) & (lens <= max_bucket)]):
        ia, ib = np.triu_indices(int(L), 1)
        A.append(fi[s0 + ia]); B.append(fi[s0 + ib]); X.append(fx[s0 + ia] - fx[s0 + ib])
    if not A:
        return {}
    a, b, x = np.concatenate(A), np.concatenate(B), np.concatenate(X)
    keep = a != b
    a, b, x = a[keep], b[keep], x[keep]
    swap = a > b                                   # normalise to i < j (offset flips sign)
    a, b, x = np.where(swap, b, a), np.where(swap, a, b), np.where(swap, -x, x)
    n = len(fps)
    xb = np.floor_divide(x, 2)                     # 2-frame bins tolerate tiny timing jitter
    key = (a * n + b) * 1_000_000 + (xb + 500_000)
    uk, counts = np.unique(key, return_counts=True)
    good = counts >= min_votes
    out = {}
    for k, c in zip(uk[good], counts[good]):
        pair, off = divmod(int(k), 1_000_000)
        i, j = divmod(pair, n)
        lag = (off - 500_000) * 2
        if (i, j) not in out or c > out[(i, j)][1]:
            out[(i, j)] = (lag, int(c))
    return {p: lag for p, (lag, c) in out.items()}


def compare_at(a, b, lag, limit=MATCH_BER):
    """Like compare(), but at a known alignment (from the index)."""
    best = (1.0, 0, lag)
    for L in range(lag - 3, lag + 4):
        ber, k = ber_at(a, b, L)
        if ber < best[0] and k * HOP / SR >= MIN_OVERLAP_S * 0.5:
            best = (ber, k, L)
    ber, k, lag = best
    secs = k * HOP / SR
    shorter = min(len(a["fp"]), len(b["fp"])) * HOP / SR
    need = min(MIN_OVERLAP_S, max(6.0, shorter * 0.8))
    return ber <= limit and secs >= need, round(ber, 3), round(secs, 1), lag


# ----------------------------------------------------------------------------- scanning
def probe(path):
    st = os.stat(path)
    return {"size": st.st_size, "mtime": st.st_mtime}


def start(app):
    job = {"id": uuid.uuid4().hex[:10], "status": "running", "stage": "Finding your songs…", "done": 0,
           "total": 0, "result": None, "error": None, "started": time.time()}
    JOBS[job["id"]] = job
    threading.Thread(target=_run, args=(app, job), daemon=True).start()
    return job


def _run(app, job):
    try:
        root = Path(app.CONFIG["folder"]).expanduser()
        files = sorted(p for p in root.rglob("*") if p.suffix.lower() in AUDIO_EXT and p.is_file()
                       and ".trimming" not in p.name and ".temp" not in p.name and p.stat().st_size > 20000
                       and not any(part.lower() in ("_to_delete", "_trash") for part in p.relative_to(root).parts[:-1]))
        job["total"] = len(files)
        ffmpeg = app.ffmpeg_exe()
        fps, info, errors, cached = {}, {}, [], 0

        def one(p):
            nonlocal cached
            try:
                fpd, hit = get_fp(p, ffmpeg)
                cached += hit
                if fpd is not None:
                    fps[str(p)] = fpd
                    meta = probe(p)
                    dur = len(fpd["fp"]) * HOP / SR
                    audio = float(fpd["active"].sum()) * HOP / SR   # length of actual sound, silence excluded
                    info[str(p)] = {"path": str(p), "name": str(p.relative_to(root)), "duration": round(dur, 1),
                                    "audio": round(audio, 1), "size": meta["size"],
                                    "kbps": int(meta["size"] * 8 / dur / 1000) if dur else 0}
            except Exception as exc:
                errors.append(f"{p.name}: {str(exc)[:120]}")
            job["done"] += 1
            job["stage"] = (f"Listening to your songs ({job['done']}/{len(files)}, {cached} remembered from last time)…"
                            if cached else f"Listening to your songs ({job['done']}/{len(files)})…")
        with ThreadPoolExecutor(max_workers=max(4, min(16, os.cpu_count() or 4))) as pool:
            list(pool.map(one, files))

        paths = sorted(fps)
        n = len(paths)
        parent = list(range(n))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        links, similar = {}, []
        job["stage"] = "Comparing songs…"
        t_cmp = time.time()
        cands = candidate_pairs([fps[p] for p in paths])   # only songs that share audio get a full check
        for (i, j), lag in cands.items():
            close, ber, secs, lag = compare_at(fps[paths[i]], fps[paths[j]], lag, SIMILAR_BER)
            if close and ber <= MATCH_BER:
                parent[find(i)] = find(j)
                links[(i, j)] = {"ber": ber, "seconds": secs, "lag": lag}
            elif close:
                similar.append({"a": info[paths[i]], "b": info[paths[j]], "similarity": round(100 * (1 - 2 * ber)),
                                "seconds": secs})
        compare_seconds = round(time.time() - t_cmp, 2)

        groups = {}
        for i in range(n):
            groups.setdefault(find(i), []).append(i)
        clusters = []
        for members in groups.values():
            if len(members) < 2:
                continue
            items = [dict(info[paths[i]]) for i in members]
            # one file containing another plus 30s+ of other music (e.g. two songs in one leak file): keep both
            contains = []
            for (i, j), L in links.items():
                if i in members and j in members:
                    ai, aj = info[paths[i]], info[paths[j]]
                    big, small = (ai, aj) if ai["audio"] >= aj["audio"] else (aj, ai)
                    if small["audio"] >= 90 and big["audio"] - L["seconds"] > 45:  # a whole song inside a longer file
                        start = L["lag"] * HOP / SR if big is ai else -L["lag"] * HOP / SR
                        contains.append({"big": big["name"], "small": small["name"], "at": round(max(0.0, start))})
            longest = max(x["audio"] for x in items)
            for x in items:
                x["snippet"] = x["audio"] < longest * 0.6
                x["shorter"] = not x["snippet"] and x["audio"] < longest - 4
            # keep: complete audio first (silence doesn't count), then best quality, then larger file
            items.sort(key=lambda x: (x["snippet"], x["shorter"], -x["kbps"], -x["size"]))
            items[0]["keep"] = True
            if contains:
                for x in items:
                    x["keep"] = True   # nothing pre-selected: these aren't plain copies
            sims = [links[(min(a, b), max(a, b))]["ber"] for a in members for b in members
                    if a < b and (a, b) in links]
            clusters.append({"files": items, "similarity": round(100 * (1 - 2 * min(sims)), 0) if sims else None,
                             "contains": contains})
        clusters.sort(key=lambda c: c["files"][0]["name"].lower())
        same_group = {p: find(i) for i, p in enumerate(paths)}
        similar = [x for x in similar if same_group[x["a"]["path"]] != same_group[x["b"]["path"]]]
        similar.sort(key=lambda x: -x["similarity"])
        job["result"] = {"scanned": n, "files": len(files), "clusters": clusters, "similar": similar[:100], "errors": errors[:20],
                         "candidates": len(cands), "compare_seconds": compare_seconds,
                         "cached": cached, "seconds": round(time.time() - job["started"], 1)}
        job["status"] = "done"
        job["stage"] = "Done"
    except Exception as exc:
        import traceback
        traceback.print_exc()
        job["status"] = "error"
        job["error"] = str(exc)[:300]


def move_out(app, paths):
    """Move duplicate files out of the Spotify folder (not deleted) into a folder next to it."""
    root = Path(app.CONFIG["folder"]).expanduser().resolve()
    dest_root = Path(app.CONFIG.get("duplicates_folder") or app.DEFAULT_DUPES).expanduser()
    if app.spotify_can_see(dest_root, app.CONFIG.get("folder")):
        dest_root = Path(app.DEFAULT_DUPES)  # Spotify would list them again
    moved, failed = [], []
    for p in paths:
        src = Path(p).resolve()
        if root not in src.parents or not src.is_file():
            failed.append(f"{Path(p).name}: not in your Spotify folder")
            continue
        dest = app._unique(dest_root / src.relative_to(root))
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            app._retry_fs(shutil.move, str(src), str(dest))
            moved.append(str(dest))
        except Exception as exc:
            failed.append(f"{src.name}: {exc}")
    return {"moved": moved, "failed": failed, "folder": str(dest_root)}
