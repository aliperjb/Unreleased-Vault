"""Licensing for Unreleased Vault: 2-hour free trial, then a license key.

Two ways a key becomes valid:
  * offline:  keys YOU generate with this file ("python license.py --make-keys 10").
              Each key is a signed random number - fakes fail the signature check.
  * online:   keys from your Gumroad product page, verified against Gumroad's API
              at activation (set GUMROAD_PRODUCT below after you create the product).

The trial starts the first time the app runs and never resets by deleting files
(the start time also lives in the registry on Windows / defaults on macOS).
Activated machines work offline forever after.
Keep this file private - anyone holding it can mint keys.
"""
import hmac
import json
import os
import platform
import re
import secrets
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

TRIAL_SECONDS = 2 * 60 * 60          # 2 hours, from the very first launch
# Your Gumroad product permalink (the part after gumroad.com/l/). Leave as-is until
# you create the product; offline keys keep working either way.
GUMROAD_PRODUCT = "nhicva"
GUMROAD_BUY_URL = "https://pertikid.gumroad.com/l/nhicva"
LICENSE_FILE = Path.home() / ".uv_cache" / ".sys"

# ---- secrets (keep private) -------------------------------------------------
MASTER_SECRET = bytes.fromhex(
    "9f2c7a41e6d84b03f5a19c6e2d70b8453ae91f06c8d24b7a5e30c9f1d6a84b23")
MASTER_KEYS = {
    "UV-7QK2M-VDJ4X-8ZRPN-3WTF6": "owner master key",
}
# -----------------------------------------------------------------------------

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"   # 32 chars, no 0/O/1/I/L look-alikes


# ---------------------------------------------------------------- machine id
def _machine_id():
    try:
        sysname = platform.system()
        if sysname == "Windows":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Cryptography") as k:
                return "w:" + winreg.QueryValueEx(k, "MachineGuid")[0]
        if sysname == "Darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                 capture_output=True, text=True, timeout=5).stdout
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
            if m:
                return "m:" + m.group(1)
        for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            p = Path(p)
            if p.exists():
                return "l:" + p.read_text().strip()
    except Exception:
        pass
    return "unknown-machine"


# ------------------------------------------------------------------ key math
def _b32(value, n_chars):
    out = []
    for i in range(n_chars):
        out.append(ALPHABET[(value >> (5 * (n_chars - 1 - i))) & 31])
    return "".join(out)


def _fmt_key(raw20):
    return "UV-" + "-".join(raw20[i:i + 5] for i in (0, 5, 10, 15))


def _norm_key(k):
    s = re.sub(r"[^A-Za-z0-9]", "", str(k or "")).upper()
    if s.startswith("UV"):
        s = s[2:]
    if len(s) != 20 or any(c not in ALPHABET for c in s):
        return None
    return _fmt_key(s)


BODY_CHARS, SIG_CHARS = 8, 12            # 40-bit random id + 60-bit signature


def _sign(body_int):
    mac = hmac.digest(MASTER_SECRET, body_int.to_bytes(5, "big"), "sha256")
    return _b32(int.from_bytes(mac[:8], "big"), SIG_CHARS)


def make_key(note=""):
    body = secrets.randbits(40)
    raw = _b32(body, BODY_CHARS) + _sign(body)
    return {"key": _fmt_key(raw), "made": time.strftime("%Y-%m-%d %H:%M"),
            "note": note}


# ------------------------------------------------------------------- storage
def _load():
    try:
        return json.loads(LICENSE_FILE.read_text())
    except Exception:
        return {}


def _save(rec):
    rec["machine"] = _machine_id()
    try:
        LICENSE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = LICENSE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=1))
        os.replace(tmp, LICENSE_FILE)
        if platform.system() == "Windows":
            subprocess.run(["attrib", "+h", str(LICENSE_FILE)],
                           capture_output=True)
    except Exception:
        pass


def _os_backup_read():
    """A second copy of the trial start, so clearing the file doesn't reset it."""
    try:
        if platform.system() == "Windows":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\UnreleasedVault") as k:
                return float(winreg.QueryValueEx(k, "installed")[0])
        if platform.system() == "Darwin":
            out = subprocess.run(["defaults", "read", "com.unreleasedvault",
                                  "installed"], capture_output=True, text=True,
                                 timeout=5).stdout.strip()
            return float(out)
    except Exception:
        pass
    return 0.0


def _os_backup_write(t):
    try:
        if platform.system() == "Windows":
            import winreg
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\UnreleasedVault")
            winreg.SetValueEx(k, "installed", 0, winreg.REG_SZ, repr(t))
            winreg.CloseKey(k)
        elif platform.system() == "Darwin":
            subprocess.run(["defaults", "write", "com.unreleasedvault",
                            "installed", repr(t)], capture_output=True, timeout=5)
    except Exception:
        pass


# --------------------------------------------------------------------- state
def status():
    """-> {'mode': 'trial', 'seconds_left': n} or {'mode': 'licensed', ...}."""
    rec = _load()
    if rec.get("activated"):
        return {"mode": "licensed", "key": rec.get("key", ""),
                "since": rec.get("since", ""), "source": rec.get("source", "")}
    started = float(rec.get("trial_started") or 0)
    backup = _os_backup_read()
    if backup and (not started or backup < started):
        started = backup            # they wiped the file: the older date wins
    if not started:
        started = time.time()
    rec["trial_started"] = started
    _save(rec)
    _os_backup_write(started)
    return {"mode": "trial", "seconds_left": max(0, int(TRIAL_SECONDS - (time.time() - started))),
            "trial_hours": TRIAL_SECONDS // 3600}


def gate():
    st = status()
    st["ok"] = st["mode"] == "licensed" or st.get("seconds_left", 0) > 0
    return st


# ---------------------------------------------------------------- activation
def _gumroad_ok(key):
    """True/False from Gumroad, or None when no store is wired / offline."""
    if not GUMROAD_PRODUCT or GUMROAD_PRODUCT.startswith("PASTE"):
        return None
    if not getattr(_gumroad_ok, "_down", False):
        try:
            data = urllib.parse.urlencode({"product_permalink": GUMROAD_PRODUCT,
                                           "license_key": key}).encode()
            req = urllib.request.Request("https://api.gumroad.com/v2/licenses/verify",
                                         data=data, headers={"User-Agent": "UnreleasedVault"})
            with urllib.request.urlopen(req, timeout=15) as r:
                out = json.loads(r.read() or b"{}")
            ok = bool(out.get("success")) and not out.get("purchase", {}).get("refunded")
            return ok if ok else False   # a definite "no" only when the API answered
        except Exception:
            pass
    return None                          # offline: let the offline check decide


def activate(key, email=""):
    key = _norm_key(key)
    if not key:
        return {"ok": False,
                "error": "That doesn't look like a license key. It should look like "
                         "UV-XXXXX-XXXXX-XXXXX-XXXXX (check your receipt)."}
    if key in MASTER_KEYS:
        _save({"activated": True, "key": key, "email": email or "owner",
               "since": time.strftime("%Y-%m-%d"), "source": "master"})
        return {"ok": True, "key": key}
    online = _gumroad_ok(key)
    if online is False:
        return {"ok": False, "error": "That key isn't valid (or was refunded). "
                                      "Double-check it on your Gumroad receipt."}
    try:
        raw = key.replace("UV-", "").replace("-", "")
        body = 0
        for ch in raw[:BODY_CHARS]:
            body = (body << 5) | ALPHABET.index(ch)
        offline_ok = _sign(body) == raw[BODY_CHARS:]
    except Exception:
        offline_ok = False
    if not offline_ok and online is not True:
        return {"ok": False, "error": "That key isn't valid. Double-check it on your receipt."}
    _save({"activated": True, "key": key, "email": (email or "").strip(),
           "since": time.strftime("%Y-%m-%d"),
           "source": "gumroad" if online else "key"})
    return {"ok": True, "key": key}


# ----------------------------------------------------------------- CLI tools
if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="license tool - keep this file private")
    p.add_argument("--make-keys", type=int, default=0, metavar="N",
                   help="print N new license keys")
    p.add_argument("--note", default="", help="note stored with made keys")
    p.add_argument("--check", metavar="KEY", help="check if a key is valid offline")
    p.add_argument("--status", action="store_true", help="show this machine's status")
    a = p.parse_args()
    if a.make_keys:
        for _ in range(a.make_keys):
            print(make_key(a.note)["key"])
    elif a.check:
        k = _norm_key(a.check)
        print("valid" if k and activate(k)["ok"] else "NOT valid")
    elif a.status:
        print(json.dumps(status(), indent=2))
    else:
        p.print_help()
