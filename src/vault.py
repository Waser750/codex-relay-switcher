"""Dedicated Windows profile. No imports from an existing Codex installation."""
import ctypes as ct
from ctypes import wintypes as wt
import getpass
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit
import warnings

NAME = "CodexRelaySwitcher"
FILENAME = "route.dpapi"


def data_dir():
    return Path(os.environ["LOCALAPPDATA"]).resolve() / NAME


def ensure_layout(root):
    if not root.is_absolute() or root.name != NAME or root.resolve() != root:
        raise ValueError("Unexpected data directory")
    for part in ("home", "home/config.toml", "desktop", FILENAME, "choices.sqlite", "handshake.txt"):
        if (root / part).resolve() != root / part:
            raise ValueError("Profile redirects are not supported")


def validate_url(text):
    if (not text.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in text)
            or any(c in text for c in "\\?#@%") or len(text) > 1024):
        raise ValueError("Use a clean HTTPS API base URL with no credentials or query")
    url = urlsplit(text)
    if (url.scheme != "https" or not url.hostname or url.port == 0
            or not re.fullmatch(r"[A-Za-z0-9_.-]+(?::[0-9]+)?", url.netloc)
            or not re.fullmatch(r"[/A-Za-z0-9._~-]*", url.path)
            or set(url.path.split("/")) & {".", ".."}
            or url.path.rstrip("/").endswith("/responses")):
        raise ValueError("Expected an HTTPS base URL such as https://relay.example/v1")
    return text.rstrip("/")


def settings(url, label, models, key):
    label = label.strip()
    if (not re.fullmatch(r"[\w .-]{1,24}", label)
            or label.casefold() in {"official", "openai", "官方"}):
        raise ValueError("Choose a distinct relay name (1-24 characters)")
    if not isinstance(models, list) or not 1 <= len(models) <= 100:
        raise ValueError("Enter 1-100 native model IDs")
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,126}", m) for m in models):
        raise ValueError("Invalid model ID")
    if not re.fullmatch(r"[!-~]{1,4096}", key):
        raise ValueError("Expected a non-empty ASCII bearer key without spaces")
    return dict(base_url=validate_url(url), label=label, models=list(dict.fromkeys(models)), key=key)


class Blob(ct.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ct.POINTER(ct.c_ubyte))]


def protect(data, *, decrypt=False):
    if not data or len(data) > 65536:
        raise ValueError("Invalid profile size")
    buf = (ct.c_ubyte * len(data)).from_buffer_copy(data)
    source = Blob(len(data), buf)
    result = Blob()
    library = ct.WinDLL("crypt32", use_last_error=True)
    func = library.CryptUnprotectData if decrypt else library.CryptProtectData
    func.argtypes = [ct.POINTER(Blob), ct.c_void_p, ct.c_void_p, ct.c_void_p,
                     ct.c_void_p, wt.DWORD, ct.POINTER(Blob)]
    func.restype = wt.BOOL
    # CRYPTPROTECT_UI_FORBIDDEN, current Windows user scope.
    if not func(ct.byref(source), None, None, None, None, 1, ct.byref(result)):
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.string_at(result.pbData, result.cbData)
    finally:
        ct.windll.kernel32.LocalFree(ct.cast(result.pbData, ct.c_void_p))


def load(root):
    ensure_layout(root)
    obj = json.loads(protect((root / FILENAME).read_bytes(), decrypt=True))
    return settings(obj["base_url"], obj["label"], obj["models"], obj["key"])


def save(root, profile):
    ensure_layout(root)
    path = root / FILENAME
    profile = settings(profile["base_url"], profile["label"], profile["models"], profile["key"])
    # A different recipient must never inherit existing thread choices.
    if path.exists() and load(root)["base_url"] != profile["base_url"]:
        raise ValueError("Endpoint is bound to existing chats. Use a fresh profile.")
    if not path.exists() and ((root / "choices.sqlite").exists() or (root / "home").exists()):
        raise ValueError("Missing key for existing history. Restore the original profile.")
    root.mkdir(parents=True, exist_ok=True)
    data = protect(json.dumps(profile).encode())
    if json.loads(protect(data, decrypt=True)) != profile:
        raise ValueError("Profile verification failed")
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        if path.exists():
            backup = root / "previous.dpapi"
            if backup.resolve() != backup:
                raise ValueError("Unexpected backup path")
            backup.write_bytes(path.read_bytes())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    if load(root) != profile:
        raise ValueError("Saved profile verification failed")


def configure(root):
    if not sys.stdin.isatty():
        raise ValueError("Run setup in an interactive Windows terminal")
    ensure_layout(root)
    if (root / FILENAME).exists():
        old = load(root)
        url = old["base_url"]
        print("This profile is bound to", url)
    else:
        old = {"label": "Relay", "models": []}
        url = validate_url(input("HTTPS API base URL (without /responses): ").strip())
    label = input("Relay name [" + old["label"] + "]: ").strip() or old["label"]
    print("Only IDs also available in the native catalog appear in the relay menu.")
    print("Use the model slug, for example gpt-6.3-astra, only if supported by both providers.")
    current = ",".join(old["models"])
    names = input("Native model IDs, comma separated [" + current + "]: ").strip() or current
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("Relay API key (hidden): ")
    profile = settings(url, label, [s.strip() for s in names.split(",")], token)
    print("Selected relay chats can send history, files, tool output and predictions to", url)
    print("New chats default to OpenAI. Never use an untrusted gateway.")
    if input("Type SAVE to store this profile for this Windows user: ") != "SAVE":
        raise SystemExit("Cancelled")
    save(root, profile)
    print("Saved and verified. No remote request was made.")
