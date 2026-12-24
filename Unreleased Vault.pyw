"""
SoundCloud Vault launcher: double-click this file to start the app.

Shows a loading screen, installs/updates what's needed (first run only),
starts the app in the background and opens it in its own window. Closing
the window shuts everything down (after any running downloads finish).
No terminal window.
"""
import importlib
import importlib.util
import json
import re
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))  # running as the packaged "Unreleased Vault.exe"
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
HOME = Path.home()
# Packaged app: newer yt-dlp versions are downloaded here (no pip / Python needed) and used first.
YTDLP_DIR = Path(os.environ.get("LOCALAPPDATA") or HOME) / "Unreleased Vault" / "yt-dlp"
if FROZEN and (YTDLP_DIR / "current" / "yt_dlp").is_dir():
    sys.path.insert(0, str(YTDLP_DIR / "current"))
MODULES = ("deepsearch", "app", "vault", "dupes")  # load order: later ones import earlier ones


def vnum(v):
    return [int(x) for x in re.findall(r"\d+", v or "")]


def file_version(app_py):
    try:
        m = re.search(r'^VERSION = "([^"]+)"', Path(app_py).read_text(encoding="utf-8"), re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


# Packaged app on the PC it was built on: source_path.txt (written by the build) names the
# Desktop app folder. If that folder has a newer version, run its code, so updates reach the
# installed app without rebuilding. Elsewhere (or if the newer code fails to load) the
# packed-in copy is used.
BUILD_SRC, PACKED_VERSION, SOURCE_DIR = None, "", None
if FROZEN:
    try:
        _sp = (HERE / "source_path.txt").read_text(encoding="utf-8").splitlines()
        BUILD_SRC, PACKED_VERSION = Path(_sp[0].strip()), _sp[1].strip()
    except Exception:
        pass
    if BUILD_SRC and vnum(file_version(BUILD_SRC / "app.py")) > vnum(PACKED_VERSION) and \
            all((BUILD_SRC / f"{m}.py").exists() for m in MODULES) and (BUILD_SRC / "index.html").exists():
        try:
            for _name in MODULES:
                _spec = importlib.util.spec_from_file_location(_name, BUILD_SRC / f"{_name}.py")
                _mod = importlib.util.module_from_spec(_spec)
                sys.modules[_name] = _mod
                _spec.loader.exec_module(_mod)
            SOURCE_DIR = HERE = BUILD_SRC
        except Exception:
            _err = traceback.format_exc()
            for _name in MODULES:
                sys.modules.pop(_name, None)
            SOURCE_DIR = None
            print("newer app code in", BUILD_SRC, "failed to load; using the packed-in copy\n", _err)
elif (HERE.parent / "Windows App Build").is_dir() or (HERE / "Windows App Build").is_dir():
    BUILD_SRC = HERE
sys.path.insert(0, str(HERE))
if sys.platform.startswith("win"):
    try:  # own taskbar identity, so Windows shows this app's icon rather than Python's / a cached one
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("UnreleasedVault.App")
    except Exception:
        pass
LOG = HOME / ".soundcloud_vault.log"
STATE = HOME / ".soundcloud_vault_launcher.json"
WIN = sys.platform.startswith("win")
MAC = sys.platform == "darwin"
NO_WINDOW = 0x08000000 if WIN else 0
PORT = int(os.environ.get("SCV_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}"
HEARTBEAT = int(os.environ.get("SCV_HEARTBEAT", "150"))  # seconds without a ping = window closed

# pythonw has no console: send all output to a log file instead
try:
    if LOG.is_file() and LOG.stat().st_size > 2_000_000:   # keep the log from growing forever
        try:
            os.replace(LOG, LOG.with_suffix(".old.log"))
        except OSError:
            pass
    _log = open(LOG, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log
except Exception:
    pass
print(f"\n===== launch {time.ctime()} =====")


def state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(**kw):
    st = state()
    st.update(kw)
    try:
        STATE.write_text(json.dumps(st))
    except Exception:
        pass


def python_console_exe():
    """python.exe next to pythonw.exe (pip needs a real interpreter)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def pip_install(*pkgs, upgrade=False, timeout=900):
    args = [python_console_exe(), "-m", "pip", "install", "--disable-pip-version-check",
            "--timeout", "180", "--retries", "10"]
    if upgrade:
        args.append("-U")
    r = subprocess.run(args + list(pkgs), capture_output=True, text=True, creationflags=NO_WINDOW, timeout=timeout)
    if r.returncode != 0:  # Mac/Linux system Python may need --user
        r = subprocess.run(args + ["--user"] + list(pkgs), capture_output=True, text=True,
                           creationflags=NO_WINDOW, timeout=timeout)
    print(r.stdout[-2000:], r.stderr[-2000:])
    try:  # a fresh --user install isn't on sys.path until restart
        import site
        site.addsitedir(site.getusersitepackages())
    except Exception:
        pass
    importlib.invalidate_caches()
    return r.returncode == 0


def have(mod):
    try:
        importlib.import_module(mod)
        return True
    except Exception:
        return False


def running_info():
    """Ping info of a running copy, {} if something else answers, None if the port is free."""
    try:
        with urllib.request.urlopen(URL + "/api/ping", timeout=1.5) as r:
            d = json.loads(r.read())
            return d if d.get("app") == "soundcloud-vault" else {}
    except urllib.error.HTTPError:
        return {}  # an old version (no /api/ping) or another program
    except Exception:
        return None


def already_running():
    info = running_info()
    return bool(info and info.get("app"))


def this_version():
    if FROZEN:
        import app
        return app.VERSION
    import re
    m = re.search(r'^VERSION = "([^"]+)"', (HERE / "app.py").read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else "?"


def port_owner_pids():
    """PIDs of our own processes listening on the port, so a stale copy can be stopped."""
    if not WIN:
        try:  # macOS and Linux both ship lsof
            out = subprocess.run(["lsof", "-ti", f"tcp:{PORT}", "-sTCP:LISTEN"],
                                 capture_output=True, text=True, timeout=15).stdout
            return [pid for pid in out.split() if pid.strip().isdigit() and pid.strip() != str(os.getpid())]
        except Exception as exc:
            print("port owner lookup failed:", exc)
            return []
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                             creationflags=NO_WINDOW, timeout=15).stdout
        pids = {ln.split()[-1] for ln in out.splitlines()
                if f":{PORT} " in ln and "LISTENING" in ln.upper()}
        keep = []
        for pid in pids:
            t = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                               text=True, creationflags=NO_WINDOW, timeout=15).stdout.lower()
            if "python" in t or "py.exe" in t or "unreleased vault" in t:
                keep.append(pid)
        return keep
    except Exception as exc:
        print("port owner lookup failed:", exc)
        return []


def stop_old_copy(ui):
    """Shut down an older/other copy of the app so this version can start."""
    info = running_info()
    if info is None:
        return
    ui.step("Closing the previous version…", 5)
    try:
        req = urllib.request.Request(URL + "/api/quit", data=b"{}", method="POST")
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass
    for _ in range(30):
        if running_info() is None:
            return
        time.sleep(0.2)
    for pid in port_owner_pids():  # very old versions can't be asked to quit
        if WIN:
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, creationflags=NO_WINDOW)
        else:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except Exception as exc:
                print("couldn't stop pid", pid, exc)
                continue
        print("stopped old copy, pid", pid)
    for _ in range(30):
        if running_info() is None:
            return
        time.sleep(0.2)
    raise RuntimeError(f"Another program is using port {PORT}. Close any other SoundCloud Vault "
                       "windows (or restart your computer) and try again.")


# ----------------------------------------------------------------------------- app window
def find_browser():
    """A Chromium browser that supports --app mode (its own window, no tabs or address bar)."""
    cands = []
    if WIN:
        pf = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        for base in filter(None, pf):
            cands += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                      Path(base) / "Google/Chrome/Application/chrome.exe",
                      Path(base) / "BraveSoftware/Brave-Browser/Application/brave.exe"]
    elif MAC:
        names = [("Google Chrome.app", "Google Chrome"), ("Microsoft Edge.app", "Microsoft Edge"),
                 ("Brave Browser.app", "Brave Browser"), ("Chromium.app", "Chromium"),
                 ("Vivaldi.app", "Vivaldi"), ("Arc.app", "Arc")]
        for base in (Path("/Applications"), HOME / "Applications"):
            cands += [base / app / "Contents" / "MacOS" / binary for app, binary in names]
    else:
        for n in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            if shutil.which(n):
                cands.append(Path(shutil.which(n)))
    return next((str(c) for c in cands if c.exists()), None)


def open_window():
    """Open the app window. Returns a Popen we can wait on, or None (fell back to a browser tab)."""
    br = find_browser()
    if br:
        profile = HOME / ".unreleased_vault_window"  # new profile: the old one had the old icon cached
        args = [br, f"--app={URL}", f"--user-data-dir={profile}", "--no-first-run",
                "--no-default-browser-check", "--disable-features=Translate,msEdgeSidebarV2",
                "--start-maximized", "--autoplay-policy=no-user-gesture-required"]
        try:
            return subprocess.Popen(args, creationflags=NO_WINDOW)
        except Exception as exc:
            print("app window failed:", exc)
    webbrowser.open(URL)
    return None


def wait_until_closed(proc, app):
    """Block until the user closes the app window (and downloads finish)."""
    started = time.time()
    if proc is not None:
        proc.wait()
        if time.time() - started > 6:
            return
        # browser handed off to an existing window: fall back to heartbeat
    # heartbeat mode: page pings every 5s; background tabs can be throttled to 1/min
    time.sleep(min(20, HEARTBEAT / 2))
    while time.time() - app.LAST_PING[0] < HEARTBEAT:
        time.sleep(min(5, HEARTBEAT / 4))


def finish_downloads(app):
    deadline = time.time() + 15 * 60
    while app.active_jobs() and time.time() < deadline:
        time.sleep(2)


# ----------------------------------------------------------------------------- shortcuts
ICON_STYLE = "vinyl-1"  # change when the icon changes so existing shortcuts get the new one


def make_mac_app():
    """A small Unreleased Vault.app in ~/Applications, so the Mac gets a real Dock icon and
    Spotlight entry instead of a script. Rewritten whenever the folder or icon changes."""
    stamp = f"{HERE}|{ICON_STYLE}|mac"
    if state().get("shortcuts") == stamp:
        return
    try:
        bundle = HOME / "Applications" / "Unreleased Vault.app"
        macos, res = bundle / "Contents" / "MacOS", bundle / "Contents" / "Resources"
        macos.mkdir(parents=True, exist_ok=True)
        res.mkdir(parents=True, exist_ok=True)
        (bundle / "Contents" / "Info.plist").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>'
            '<key>CFBundleName</key><string>Unreleased Vault</string>'
            '<key>CFBundleDisplayName</key><string>Unreleased Vault</string>'
            '<key>CFBundleIdentifier</key><string>app.unreleasedvault.launcher</string>'
            '<key>CFBundleVersion</key><string>' + this_version() + '</string>'
            '<key>CFBundleShortVersionString</key><string>' + this_version() + '</string>'
            '<key>CFBundleExecutable</key><string>run</string>'
            '<key>CFBundleIconFile</key><string>icon.icns</string>'
            '<key>CFBundlePackageType</key><string>APPL</string>'
            '<key>LSMinimumSystemVersion</key><string>10.13</string>'
            '<key>NSHighResolutionCapable</key><true/>'
            '<key>LSUIElement</key><false/>'
            '</dict></plist>\n', encoding="utf-8")
        run = macos / "run"
        run.write_text('#!/bin/sh\n'
                       'exec "%s" "%s"\n' % (sys.executable, HERE / "Unreleased Vault.pyw"),
                       encoding="utf-8")
        run.chmod(0o755)
        icns = HERE / "icon_vault.icns"
        if icns.exists():
            shutil.copyfile(icns, res / "icon.icns")
        # tell Finder the bundle changed, so the new icon shows straight away
        subprocess.run(["touch", str(bundle)], capture_output=True, timeout=10)
        save_state(shortcuts=stamp)
        print("mac app bundle written to", bundle)
    except Exception as exc:
        print("mac app bundle failed:", exc)


def make_shortcuts():
    """Desktop + Start-menu shortcut with icon (Windows), or a .app bundle (Mac), once."""
    stamp = f"{HERE}|{ICON_STYLE}"
    if MAC and not FROZEN:
        return make_mac_app()
    if not WIN or state().get("shortcuts") == stamp:
        return  # already points at this folder
    pyw = Path(sys.executable)
    if pyw.name.lower() == "python.exe" and pyw.with_name("pythonw.exe").exists():
        pyw = pyw.with_name("pythonw.exe")
    q = lambda x: str(x).replace("'", "''")  # PowerShell single-quote escaping
    if FROZEN:  # the .exe itself, no arguments
        target, script, icon, here = q(pyw), "", q(pyw), q(pyw.parent)
    else:
        target, script, icon, here = q(pyw), q(HERE / "Unreleased Vault.pyw"), q(HERE / "icon_vault.ico"), q(HERE)
    ps = f"""
$s = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {{
  $old = Join-Path $dir 'SoundCloud Vault.lnk'
  if (Test-Path $old) {{ Remove-Item $old -Force }}
  $l = $s.CreateShortcut((Join-Path $dir 'Unreleased Vault.lnk'))
  $l.TargetPath = '{target}'
  if ('{script}') {{ $l.Arguments = '"{script}"' }}
  $l.WorkingDirectory = '{here}'
  $l.IconLocation = '{icon}'
  $l.Description = 'Unreleased Vault'
  $l.Save()
}}
Start-Process -FilePath 'ie4uinit.exe' -ArgumentList '-show' -WindowStyle Hidden -ErrorAction SilentlyContinue"""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                           capture_output=True, text=True, creationflags=NO_WINDOW, timeout=30)
        print("shortcuts:", r.returncode, r.stderr[-500:])
        if r.returncode == 0:
            save_state(shortcuts=stamp)
    except Exception as exc:
        print("shortcut creation failed:", exc)


# ----------------------------------------------------------------------------- startup work
FFMPEG_DIR = Path(os.environ.get("LOCALAPPDATA") or HOME) / "Unreleased Vault" / "ffmpeg"


def ffmpeg_name():
    return "ffmpeg.exe" if WIN else "ffmpeg"


def find_ffmpeg():
    """ffmpeg on PATH, in the app's own data folder, or inside an installed imageio_ffmpeg."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    ours = FFMPEG_DIR / ffmpeg_name()
    if ours.is_file():
        return str(ours)
    try:  # a dev checkout may still have the pip package
        import imageio_ffmpeg
        got = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if got.is_file():
            # Everything looks for a plain "ffmpeg", but the file is version-stamped. Link it
            # rather than copying: a copy is another 100 MB of the very same bytes.
            alias = got.with_name(ffmpeg_name())
            if not alias.exists():
                for make in (lambda: os.link(got, alias),
                             lambda: alias.symlink_to(got),
                             lambda: shutil.copy2(got, alias)):
                    try:
                        make()
                        break
                    except Exception:
                        continue
            return str(alias if alias.exists() else got)
    except Exception:
        pass
    return None


def fetch_ffmpeg():
    """Download the official ffmpeg build from PyPI, checksum-verified, into the app's data
    folder. Done once, on first run: bundling it would put 100 MB into every download."""
    import zipfile, io, hashlib, platform
    machine = platform.machine().lower()
    if WIN:
        want = lambda n: "win_amd64" in n
    elif MAC:
        want = (lambda n: "macosx" in n and "arm64" in n) if machine in ("arm64", "aarch64") \
            else (lambda n: "macosx" in n and "x86_64" in n)
    else:
        want = (lambda n: "manylinux" in n and "aarch64" in n) if machine in ("arm64", "aarch64") \
            else (lambda n: "manylinux" in n and "x86_64" in n)
    try:
        req = urllib.request.Request("https://pypi.org/pypi/imageio-ffmpeg/json",
                                     headers={"User-Agent": "Unreleased Vault",
                                              "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            meta = json.loads(r.read().decode("utf-8", "replace"))
        wheel = next(f for f in meta["urls"]
                     if f["filename"].endswith(".whl") and want(f["filename"]))
        print(f"  getting the audio converter (ffmpeg, {wheel['size'] // 2**20} MB)…")
        req = urllib.request.Request(wheel["url"], headers={"User-Agent": "Unreleased Vault"})
        with urllib.request.urlopen(req, timeout=600) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
            raise RuntimeError("download didn't match its checksum")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            member = next(n for n in z.namelist()
                          if n.replace("\\", "/").split("/")[-1].startswith("ffmpeg-"))
            FFMPEG_DIR.mkdir(parents=True, exist_ok=True)
            tmp = FFMPEG_DIR / (ffmpeg_name() + ".part")
            tmp.write_bytes(z.read(member))
            if not WIN:
                tmp.chmod(0o755)
            os.replace(tmp, FFMPEG_DIR / ffmpeg_name())
        print("  audio converter ready")
        return str(FFMPEG_DIR / ffmpeg_name())
    except Exception as exc:
        print("  couldn't get the audio converter:", exc)
        return None


def bootstrap(ui):
    """Runs in a worker thread. ui.step(text, pct) updates the loading screen."""
    info = running_info()
    if info and info.get("version") == this_version() and \
            Path(info.get("path", "")).resolve() == HERE:
        ui.step("Opening Unreleased Vault…", 100)
        return "running"
    if info is not None:
        print("replacing running copy:", info)
        stop_old_copy(ui)

    ui.step("Checking components…", 8)
    if FROZEN and not have("yt_dlp") and str(YTDLP_DIR / "current") in sys.path:
        sys.path.remove(str(YTDLP_DIR / "current"))  # a broken update: fall back to the built-in copy
        importlib.invalidate_caches()
    if not have("yt_dlp") and not FROZEN:
        ui.step("Installing the downloader…\nFirst run only, about a minute.", 15, busy=True)
        if not pip_install("yt-dlp", upgrade=True) or not have("yt_dlp"):
            raise RuntimeError("Couldn't install yt-dlp. Check your internet connection and try again.")
        save_state(last_update=time.time())

    if not have("numpy") and not FROZEN:
        ui.step("Installing the duplicate finder's audio library…\nFirst run only.", 35, busy=True)
        if not pip_install("numpy"):
            print("numpy install failed; Duplicates tab will ask to retry")

    ui.step("Checking audio converter…", 45)
    ff = find_ffmpeg()
    if not ff:
        ui.step("Getting the audio converter…\nFirst run only, about a minute.", 50, busy=True)
        ff = fetch_ffmpeg()
    if ff:  # make it visible to everything (downloads, tagging, the silence trimmer)
        os.environ["PATH"] = str(Path(ff).parent) + os.pathsep + os.environ.get("PATH", "")
    else:
        raise RuntimeError("Couldn't get the audio converter (ffmpeg). Check your internet "
                           "connection and try again.")

    ui.step("Starting up…", 75)
    import app  # noqa: E402  (needs yt_dlp, so import after install)
    app.start_server()
    for _ in range(50):
        if already_running():
            break
        time.sleep(0.1)

    ui.step("Creating desktop shortcut…", 88)
    make_shortcuts()

    ui.step("Opening Unreleased Vault…", 100)
    return app


def background_update():
    """Keep yt-dlp fresh (SoundCloud changes often break old versions). Runs after the window opens."""
    if time.time() - state().get("last_update", 0) < 3 * 86400:
        return
    ok = update_ytdlp_frozen() if FROZEN else pip_install("yt-dlp", upgrade=True)
    if ok:
        save_state(last_update=time.time())


def update_ytdlp_frozen():
    """Packaged app: fetch the newest yt-dlp wheel from PyPI and unpack it next to the app's data.
    Used from the next start; the built-in copy stays as a fallback."""
    import zipfile, io
    try:
        import yt_dlp.version
        have_v = yt_dlp.version.__version__
        meta = json.loads(urllib.request.urlopen("https://pypi.org/pypi/yt-dlp/json", timeout=20).read())
        latest = meta["info"]["version"]
        import re
        num = lambda v: [int(x) for x in re.findall(r"\d+", v)]
        if num(latest) <= num(have_v):
            return True
        wheel = next(f for f in meta["urls"] if f["filename"].endswith("-py3-none-any.whl"))
        data = urllib.request.urlopen(wheel["url"], timeout=120).read()
        import hashlib
        if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
            raise RuntimeError("yt-dlp download didn't match its checksum")
        new = YTDLP_DIR / f"v{latest}"
        if new.exists():
            shutil.rmtree(new, ignore_errors=True)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(new)
        cur = YTDLP_DIR / "current"
        if cur.exists():
            shutil.rmtree(cur, ignore_errors=True)
        shutil.copytree(new, cur)
        shutil.rmtree(new, ignore_errors=True)
        print(f"yt-dlp updated {have_v} -> {latest} (used from next start)")
        return True
    except Exception as exc:
        print("yt-dlp update failed:", exc)
        return False


# ----------------------------------------------------------------------------- automatic packing
BUILD_LOG = HOME / ".unreleased_vault_build.log"


def build_dir():
    """The build kit folder, whether it sits beside the app folder or inside it."""
    if not BUILD_SRC:
        return None
    for cand in (BUILD_SRC.parent / "Windows App Build", BUILD_SRC / "Windows App Build"):
        if cand.is_dir():
            return cand
    return BUILD_SRC.parent / "Windows App Build"


def auto_rebuild():
    """On the PC with the build kit: when the Desktop app has a newer version than the last
    packed build, rebuild "Unreleased Vault Setup.exe" + the zip quietly in the background."""
    if not WIN or not BUILD_SRC:
        return
    bat = build_dir() / "Build Windows app.bat"
    if not bat.exists():
        return
    current = file_version(BUILD_SRC / "app.py")
    try:
        built = (build_dir() / "built_version.txt").read_text(encoding="utf-8").strip()
    except OSError:
        built = ""
    if not current or current == built:
        return
    st = state()
    if time.time() - st.get("rebuild_started", 0) < 1800:
        return  # a build started in the last half hour may still be running (the next launch checks again)
    lock = Path(os.environ.get("LOCALAPPDATA") or HOME) / "Unreleased Vault" / "build-work" / "build.lock"
    try:
        if lock.is_dir() and time.time() - lock.stat().st_mtime > 2700:
            lock.rmdir()  # left behind by a build that crashed
    except OSError:
        pass
    time.sleep(120)  # let the app (and the first search) have the computer to itself first
    save_state(rebuild_for=current, rebuild_started=time.time())
    print(f"packing version {current} in the background (last packed: {built or 'none'})")
    try:
        log = open(BUILD_LOG, "w", encoding="utf-8")
        subprocess.Popen(["cmd", "/c", str(bat), "quiet"], cwd=str(bat.parent), stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=NO_WINDOW | 0x00000040)  # idle priority: never slows the app
    except Exception as exc:
        print("background packing failed to start:", exc)


def self_update_on_exit():
    """Installed app: if a newer installer was packed, install it silently after the app closes."""
    if not (WIN and FROZEN and BUILD_SRC):
        return
    setup = build_dir() / "Unreleased Vault Setup.exe"
    try:
        built = (build_dir() / "built_version.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return
    if not setup.exists() or vnum(built) <= vnum(PACKED_VERSION):
        return
    if Path(sys.executable).resolve().parent.parent.name.lower() != "programs":
        return  # not the installed copy (e.g. run from the zip)
    print(f"installing packed version {built} over {PACKED_VERSION} after exit")
    s = str(setup).replace("'", "''")
    ps = (f"Start-Sleep -Seconds 4; Start-Process -FilePath '{s}' -ArgumentList "
          "'/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/CLOSEAPPLICATIONS'")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                         creationflags=NO_WINDOW | 0x00000008)  # DETACHED_PROCESS
    except Exception as exc:
        print("self-update failed to start:", exc)


# ----------------------------------------------------------------------------- loading screen
BG, PANEL, FG, MUTED, ACCENT, BAD = "#0a0a0e", "#15151c", "#f2f0f7", "#9a97a8", "#8b5cf6", "#e5484d"


class Splash:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.root = root = tk.Tk()
        root.title("Unreleased Vault")
        root.overrideredirect(True)
        root.configure(bg=BG)
        W, H = 440, 300
        x = (root.winfo_screenwidth() - W) // 2
        y = (root.winfo_screenheight() - H) // 3
        root.geometry(f"{W}x{H}+{x}+{y}")
        root.attributes("-topmost", True)
        try:
            if WIN:
                root.iconbitmap(str(HERE / "icon_vault.ico"))
            self._icon = tk.PhotoImage(file=str(HERE / "icon_small.png"))
            root.iconphoto(True, self._icon)
        except Exception:
            self._icon = None

        frame = tk.Frame(root, bg=BG, highlightthickness=1, highlightbackground="#26262c")
        frame.pack(fill="both", expand=True)
        if self._icon:
            self._logo = self._icon.subsample(2, 2)
            tk.Label(frame, image=self._logo, bg=BG).pack(pady=(34, 10))
        title = tk.Frame(frame, bg=BG)
        title.pack()
        font = ("Segoe UI", 18, "bold") if WIN else ("Helvetica", 19, "bold")
        tk.Label(title, text="Unreleased ", fg=FG, bg=BG, font=font).pack(side="left")
        tk.Label(title, text="Vault", fg=ACCENT, bg=BG, font=font).pack(side="left")

        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("V.Horizontal.TProgressbar", troughcolor=PANEL, background=ACCENT,
                        bordercolor=BG, lightcolor=ACCENT, darkcolor=ACCENT, thickness=6)
        self.bar = ttk.Progressbar(frame, style="V.Horizontal.TProgressbar", length=320, mode="determinate", maximum=100)
        self.bar.pack(pady=(24, 10))
        small = ("Segoe UI", 10) if WIN else ("Helvetica", 11)
        self.status = tk.Label(frame, text="Starting…", fg=MUTED, bg=BG, font=small, justify="center", wraplength=380)
        self.status.pack()
        self.buttons = tk.Frame(frame, bg=BG)
        self.buttons.pack(pady=(12, 0))
        self._busy = False
        self._drag = None
        for w in (frame, title, self.status):
            w.bind("<ButtonPress-1>", lambda e: setattr(self, "_drag", (e.x_root - root.winfo_x(), e.y_root - root.winfo_y())))
            w.bind("<B1-Motion>", lambda e: self._drag and root.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}"))
        self.result = None
        self.error = None

    # thread-safe UI updates
    def step(self, text, pct, busy=False):
        self.root.after(0, self._step, text, pct, busy)

    def _step(self, text, pct, busy):
        self.status.config(text=text, fg=MUTED)
        if busy and not self._busy:
            self._busy = True
            self.bar.config(mode="indeterminate")
            self.bar.start(12)
        elif not busy:
            if self._busy:
                self.bar.stop()
                self._busy = False
            self.bar.config(mode="determinate")
            self.bar["value"] = pct

    def fail(self, msg):
        self.root.after(0, self._fail, msg)

    def _fail(self, msg):
        tk = self.tk
        if self._busy:
            self.bar.stop()
        self.bar.config(mode="determinate")
        self.bar["value"] = 0
        self.status.config(text=msg, fg=BAD)
        for w in self.buttons.winfo_children():
            w.destroy()
        mk = lambda txt, cmd, bg: tk.Button(self.buttons, text=txt, command=cmd, bg=bg, fg="white", relief="flat",
                                            activebackground=bg, padx=16, pady=5, cursor="hand2", bd=0)
        mk("Try again", self.retry, ACCENT).pack(side="left", padx=6)
        mk("View log", lambda: webbrowser.open(LOG.as_uri()), "#2a2a31").pack(side="left", padx=6)
        mk("Close", self.root.destroy, "#2a2a31").pack(side="left", padx=6)

    def retry(self):
        for w in self.buttons.winfo_children():
            w.destroy()
        self.run()

    def run(self):
        def work():
            try:
                self.result = bootstrap(self)
                self.root.after(900, self.root.destroy)
            except Exception as exc:
                traceback.print_exc()
                self.error = exc
                self.fail(str(exc) or exc.__class__.__name__)
        threading.Thread(target=work, daemon=True).start()

    def mainloop(self):
        self.run()
        self.root.mainloop()
        return self.result


class NoSplash:
    """Fallback if tkinter isn't available: same steps, no window."""
    result = None

    def step(self, text, pct, busy=False):
        print(f"[{pct:3}%] {text}")

    def mainloop(self):
        self.result = bootstrap(self)
        return self.result


def main():
    # SCV_SERVER_ONLY=1 runs the server and nothing else: no loading window, no app
    # window, no background updates. It is how an automated build checks that the
    # packaged app works on a machine with nobody logged in, where anything that
    # tries to draw on screen would hang or fail.
    headless = os.environ.get("SCV_SERVER_ONLY") == "1"
    if headless:
        print("server-only mode")
        splash = NoSplash()
    else:
        try:
            splash = Splash()
        except Exception as exc:
            print("no splash:", exc)
            splash = NoSplash()
    result = splash.mainloop()
    if result is None:  # user closed after an error
        return
    if headless:
        print("server-only mode: the server is up. Waiting until stopped.")
        while True:
            time.sleep(5)
    proc = open_window()
    if result == "running":  # another copy already serves the app; it handles shutdown
        return
    threading.Thread(target=background_update, daemon=True).start()
    threading.Thread(target=auto_rebuild, daemon=True).start()
    wait_until_closed(proc, result)
    finish_downloads(result)
    print("window closed, exiting")
    self_update_on_exit()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
    os._exit(0)
