"""RO Classic delta updater. Standard library only; never reads browser saves."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from urllib.request import urlopen
from zipfile import ZipFile

BASE = "https://raw.githubusercontent.com/cadence-jameds/gameupdate/main/"
VERSION = "game/version.json"
RECEIPT = ".classic-update"
MAX_BYTES = 50 * 1024 * 1024
PROTECT = re.compile(r"(^|/)(save[^/]*|backup[^/]*|credentials?|profiles?|cookies|logs?)(/|$)", re.I)

def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"(0|[1-9][0-9]*)\.[0-9]\.[0-9]", value):
        raise ValueError(f"Invalid Classic version: {value}")
    return tuple(map(int, value.split(".")))

def sha(data):
    return hashlib.sha256(data).hexdigest()

def safe(name):
    parts = name.split("/")
    if (not name or PROTECT.search(name) or any(
        not p or p.startswith(".") or p.endswith((" ", ".")) or
        re.search(r'[\\:<>"|?*\x00-\x1f]', p) or
        re.fullmatch(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", p, re.I)
        for p in parts)):
        raise ValueError(f"Protected or invalid path: {name}")
    return parts

def target(root, name):
    p = root
    for part in safe(name):
        p /= part
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 1024:
            raise ValueError(f"Linked path refused: {p}")
    return p

def put(path, data, scratch):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = scratch / "replace.tmp"
    temp.write_bytes(data)
    os.replace(temp, path)

def read_version(root):
    meta = json.loads(target(root, VERSION).read_text(encoding="utf-8-sig"))
    value = meta["offlineVersion"]
    version(value)
    if meta["name"] != f"經典版 v{value}":
        raise ValueError("This updater only supports RO Classic.")
    return value

def load_patch(blob, source, dest):
    if len(blob) > MAX_BYTES:
        raise ValueError("Patch exceeds size limit")
    with ZipFile(io.BytesIO(blob)) as z:
        entries = z.infolist()
        if len(entries) > 4000 or sum(i.file_size for i in entries) > MAX_BYTES:
            raise ValueError("Patch uncompressed size exceeds limit")
        names = [i.filename for i in entries]
        if len(names) != len({n.casefold() for n in names}):
            raise ValueError("Duplicate archive entries")
        m = json.loads(z.read("patch.json"))
        if (m["format"], m["edition"], m["from"], m["to"]) != (2, "classic", source, dest) or version(dest) <= version(source):
            raise ValueError("Patch edition/version mismatch")
        result = {}
        expected = {"patch.json"}
        for n, info in m["files"].items():
            safe(n)
            old, new = info["old"], info["new"]
            if old == new or any(h is not None and not re.fullmatch(r"[a-f0-9]{64}", h) for h in (old, new)):
                raise ValueError(f"Invalid hashes: {n}")
            if old is None:
                member = "files/" + n
                expected.add(member)
                payload = z.read(member)
                if sha(payload) != new:
                    raise ValueError(f"File hash mismatch: {n}")
            elif new is None:
                payload = None
            else:
                payload = info["edits"]
            result[n] = (old, new, payload)
        if len(result) != len({n.casefold() for n in result}):
            raise ValueError("Case-colliding targets")
        if set(names) != expected or VERSION not in result:
            raise ValueError("Unexpected archive entries or missing version")
        return result

def patched(current, payload):
    if not isinstance(payload, list):
        return payload
    pos = 0
    size = 0
    out = []
    for start, end, code in payload:
        if not (type(start) is type(end) is int and pos <= start <= end <= len(current)):
            raise ValueError("Invalid patch offsets")
        insert = base64.b64decode(code, validate=True)
        size += start - pos + len(insert)
        if size > MAX_BYTES:
            raise ValueError("Patched file is too large")
        out.extend((current[pos:start], insert))
        pos = end
    if size + len(current) - pos > MAX_BYTES:
        raise ValueError("Patched file is too large")
    out.append(current[pos:])
    return b"".join(out)

def recover(root):
    work = root / RECEIPT
    if not work.is_dir() or work.is_symlink() or getattr(work.lstat(), "st_file_attributes", 0) & 1024:
        raise ValueError("Invalid recovery folder")
    log = work / "pending.json"
    journal = json.loads(log.read_text(encoding="utf-8"))
    for n, backup in journal.items():
        p = target(root, n)
        if backup is None:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        else:
            if not re.fullmatch(r"[0-9]+", backup):
                raise ValueError("Invalid recovery entry")
            put(p, (work / backup).read_bytes(), work)
    log.unlink()
    shutil.rmtree(work)

def apply(root, changes, destination):
    work = root / RECEIPT
    if work.exists() or work.is_symlink():
        raise ValueError("A previous update requires inspection/recovery")
    work.mkdir()
    journal = {}
    staged = {}
    log = work / "pending.json"
    try:
        for n, (old, new, payload) in changes.items():
            path = target(root, n)
            current = path.read_bytes() if path.exists() else None
            if (None if current is None else sha(current)) != old:
                raise ValueError(f"Local file differs; no files updated: {n}")
            data = patched(current, payload)
            if (None if data is None else sha(data)) != new:
                raise ValueError(f"Output hash mismatch: {n}")
            staged[n] = data
            idx = None if current is None else str(len(journal))
            if idx is not None:
                (work / idx).write_bytes(current)
            journal[n] = idx
        if json.loads(staged[VERSION].decode("utf-8-sig"))["offlineVersion"] != destination:
            raise ValueError("Wrong destination version")
        # Version is committed last and the recovery journal before any game writes.
        put(log, json.dumps(journal, ensure_ascii=False).encode("utf-8"), work)
        for n in sorted(changes, key=lambda n: (n == VERSION, n)):
            data = staged[n]
            path = target(root, n)
            if data is None:
                path.unlink()
            else:
                put(path, data, work)
        for n, data in staged.items():
            path = target(root, n)
            actual = path.read_bytes() if path.exists() else None
            if actual != data:
                raise ValueError(f"Post-write verification failed: {n}")
        log.unlink()
    except BaseException:
        if log.exists():
            recover(root)
        else:
            shutil.rmtree(work)
        raise
    shutil.rmtree(work)

def fetch(path, limit):
    with urlopen(BASE + path, timeout=30) as response:
        data = response.read(limit+1)
    if len(data) > limit:
        raise ValueError("Download exceeds limit")
    return data

def plan(index, current):
    if index["format"] != 1 or index["edition"] != "classic":
        raise ValueError("Not the Classic update index")
    latest = index["latest"]
    if version(current) > version(latest):
        raise ValueError(f"{current} is newer than this channel; no downgrade")
    while current != latest:
        rows = [r for r in index["patches"] if r["from"] == current]
        if len(rows) != 1:
            raise ValueError(f"No unique update from {current}")
        row = rows[0]
        dest = row["to"]
        if not version(current) < version(dest) <= version(latest):
            raise ValueError("Invalid version chain")
        name = f"classic-v{current}-to-v{dest}.zip"
        if row["file"] != name:
            raise ValueError("Invalid patch name")
        yield row
        current = dest

def cli():
    p = argparse.ArgumentParser()
    p.add_argument("--game", type=Path, default=Path(__file__).resolve().parents[2])
    p.add_argument("--local", type=Path, help="local mirror, for offline validation")
    p.add_argument("--recover", action="store_true")
    args = p.parse_args()
    root = args.game.resolve()
    if args.recover:
        recover(root)
        print("Restored the pre-update files.")
        return
    if (root / RECEIPT / "pending.json").is_file():
        raise ValueError("Interrupted update. Close the game and run updater.py --recover.")
    current = read_version(root)
    read = fetch if args.local is None else (lambda path, limit: (args.local / path).read_bytes())
    index = json.loads(read("updates.json", 1024**2))
    rows = list(plan(index, current))
    if not rows:
        print(f"Classic v{current} is up to date.")
        return
    for row in rows:
        b = read("patches/" + row["file"], MAX_BYTES)
        if len(b) != row["bytes"] or sha(b) != row["sha256"]:
            raise ValueError("Download hash/size mismatch")
        if read_version(root) != row["from"]:
            raise ValueError("Installed version changed")
        apply(root, load_patch(b, row["from"], row["to"]), row["to"])
        print(f"Classic v{row['from']} -> v{row['to']} ({len(b):,} bytes)")

if __name__ == "__main__":
    try:
        cli()
    except Exception as e:
        print(f"Update stopped: {e}", file=sys.stderr)
        sys.exit(1)
