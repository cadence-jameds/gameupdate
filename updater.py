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
import threading
from contextlib import contextmanager
from queue import Queue, Empty
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import urlopen
from urllib.error import HTTPError
from zipfile import ZipFile

BASE = "https://raw.githubusercontent.com/cadence-jameds/gameupdate/main/"
VERSION = "game/version.json"
RECEIPT = ".classic-update"
MAX_BYTES = 50 * 1024 * 1024
LAUNCH_LOCK = ".classic-launch.lock"
NETWORK_BUDGET = 300  # seconds per batch, not per entire update
NETWORK_ATTEMPT_TIMEOUT = 20
NETWORK_ATTEMPTS = 3
LEGACY_FILES = {
    'tools/classic-update/updater.py': 'f2f9a1ae0d3685908d5177d3522ef8f60e83d26a0fbcfa173ab94cbf37439289',
    'tools/classic-update/打開小檔更新.bat': '6639690bcf8a8e5ba61a77042869e330cf0d5ab063fc053bade3a88b9b4a7137'
}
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

def durable_write(path, data):
    with path.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())

def put(path, data, scratch):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = scratch / "replace.tmp"
    durable_write(temp, data)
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

def verified_text_baseline(name, data, expected):
    """Accept only encoding/newline differences proven identical by SHA-256."""
    if data is None or expected is None or not name.lower().endswith(
        (".py", ".js", ".mjs", ".json", ".css", ".html", ".md", ".txt", ".bat")
    ):
        return data
    if b"\x00" in data:
        return data
    try:
        body = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data
    normal = body.replace("\r\n", "\n")
    for text in (body, normal, normal.replace("\n", "\r\n")):
        for encoding in ("utf-8", "utf-8-sig"):
            trial = text.encode(encoding)
            if sha(trial) == expected:
                return trial
    return data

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
    if log.is_symlink() or getattr(log.lstat(), "st_file_attributes", 0) & 1024:
        raise ValueError("Linked recovery journal refused")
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
            source = work / backup
            if source.is_symlink() or getattr(source.lstat(), "st_file_attributes", 0) & 1024:
                raise ValueError("Linked rollback copy refused")
            put(p, source.read_bytes(), work)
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
                durable_write(work / idx, current)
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

def fetch(path, limit, timeout=4):
    with urlopen(BASE + path, timeout=timeout) as response:
        url = urlsplit(response.geturl())
        if url.scheme != "https" or url.hostname != "raw.githubusercontent.com" or not url.path.startswith("/cadence-jameds/gameupdate/main/"):
            raise ValueError("Unexpected update download source")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Download exceeds limit")
    return data

def network_reader():
    deadline = monotonic() + NETWORK_BUDGET
    def begin_batch():
        nonlocal deadline
        deadline = monotonic() + NETWORK_BUDGET
    def read(path, limit):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("GitHub update time limit")
        result = Queue(maxsize=1)
        def download():
            for attempt in range(NETWORK_ATTEMPTS):
                try:
                    left = deadline - monotonic()
                    if left <= 0:
                        raise TimeoutError("GitHub update time limit")
                    result.put((fetch(path, limit, min(left, NETWORK_ATTEMPT_TIMEOUT)), None))
                    return
                except OSError as exc:
                    if isinstance(exc, HTTPError) and 400 <= exc.code < 500 and exc.code not in (408, 429):
                        result.put((None, exc))
                        return
                    if attempt + 1 == NETWORK_ATTEMPTS or monotonic() >= deadline:
                        result.put((None, exc))
                        return
                except Exception as exc:
                    result.put((None, exc))
                    return
        threading.Thread(target=download, daemon=True).start()
        try:
            data, exc = result.get(timeout=remaining)
        except Empty:
            raise TimeoutError("GitHub update time limit")
        if exc is not None:
            raise exc
        return data
    read.begin_batch = begin_batch
    return read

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

def clean_interrupted(root):
    work = root / RECEIPT
    if not (work.exists() or work.is_symlink()):
        return
    if work.is_symlink() or not work.is_dir() or getattr(work.lstat(), "st_file_attributes", 0) & 1024:
        raise ValueError("Invalid update recovery directory")
    journal = work / "pending.json"
    if journal.exists() or journal.is_symlink():
        recover(root)
        print("已還原上次中斷的小檔更新。", flush=True)
    else:
        entries = list(work.iterdir())
        if any(not re.fullmatch(r"[0-9]+|replace\.tmp", p.name) or not p.is_file() or p.is_symlink() for p in entries):
            raise ValueError("Unrecognized update recovery files")
        # Without the journal there are either only staged backups, or a completed commit.
        shutil.rmtree(work)

@contextmanager
def launch_lock(root):
    # One lock for installation + server startup across both modes and bootstrap.
    p = root / LAUNCH_LOCK
    if p.is_symlink() or (p.exists() and getattr(p.lstat(), "st_file_attributes", 0) & 1024):
        raise ValueError("Invalid launcher lock")
    with p.open("a+b") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"\0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

REVISION_STATE = "game/classic-patch-revision.json"

def revision_file(name):
    safe(name)
    # Same-version fixes target gameplay/text, not the update mechanism,
    # origins, version metadata, or immutable asset-cache keys.
    if name not in {"說明.txt", "game/index.html"} and not (
        name.startswith(("game/build/", "patches/")) and
        name.endswith((".js", ".mjs", ".json", ".css", ".py"))
    ):
        raise ValueError("This file requires a numbered Classic release: " + name)

def installed_revision(root, current):
    marker = target(root, REVISION_STATE)
    if not marker.exists():
        return 0
    if marker.stat().st_size > 256:
        raise ValueError("Invalid local revision state")
    m = json.loads(marker.read_bytes())
    if (m.get("version") != current or type(m.get("revision")) is not int
            or not 1 <= m["revision"] <= 9999
            or set(m) != {"version", "revision"}):
        raise ValueError("Invalid local revision state")
    return m["revision"]

def revision_rows(index, numeric):
    rows = index.get("revisions", {}).get(numeric, [])
    if not isinstance(rows, list) or len(rows) > 9999:
        raise ValueError("Invalid Classic revisions list")
    for i, row in enumerate(rows, 1):
        expected = f"classic-v{numeric}-r{i-1}-to-r{i}.zip"
        if (type(row["from"]) is not int or type(row["to"]) is not int
                or row["from"] != i-1 or row["to"] != i or row["file"] != expected):
            raise ValueError("Non-contiguous Classic revision chain")
    return rows

def load_revision(blob, version_name, row, reverse=False):
    with ZipFile(io.BytesIO(blob)) as z:
        members = z.infolist()
        names = [i.filename for i in members]
        if (len(names) > 4000 or len(names) != len({n.casefold() for n in names})
                or sum(i.file_size for i in members) > MAX_BYTES):
            raise ValueError("Invalid revision ZIP")
        m = json.loads(z.read("revision.json"))
        if (m["format"], m["edition"], m["version"], m["from"], m["to"]) != (
            1, "classic", version_name, row["from"], row["to"]
        ) or not isinstance(m["files"], dict) or not m["files"]:
            raise ValueError("Wrong revision edition or route")
        expected = {"revision.json"}
        result = {}
        for name, hashes in m["files"].items():
            revision_file(name)
            old, new = hashes["old"], hashes["new"]
            if old == new or any(h is not None and not (
                       isinstance(h, str) and re.fullmatch(r"[a-f0-9]{64}", h)) for h in (old, new)):
                raise ValueError("Invalid same-version file hashes")
            blobs = {}
            for side, wanted in (("old", old), ("new", new)):
                if wanted is None:
                    blobs[side] = None
                else:
                    member = side + "/" + name
                    expected.add(member)
                    blobs[side] = z.read(member)
                    if sha(blobs[side]) != wanted:
                        raise ValueError("Same-version file hash mismatch")
            result[name] = (new, old, blobs["old"]) if reverse else (old, new, blobs["new"])
        if set(names) != expected:
            raise ValueError("Unexpected revision ZIP paths")
        return result

UPDATE_INDEX = "updates-v2.json"
LEGACY_INDEX = "updates.json"
# Historical 3.7.6 asset transport. The old asset_pack.py installer used a
# 40 MiB archive cap and 64 MiB expansion cap. Preserve the exact digest,
# per-file and entry limits. Expand into the current transaction instead of
# leaving the next numeric patch to see unmaterialized assets.
ASSET_TRANSPORT = "cache/classic-v3.7.6-assets.zip"
ASSET_TRANSPORT_SHA = "7e58bd8018d3881e036c417ebc1295a9820c9bf275eb24b625c0a3a2e9e72d57"
ASSET_MAX_PACK = 40 * 1024 * 1024
ASSET_MAX_OUTPUT = 64 * 1024 * 1024
ASSET_MAX_FILES = 1000
ASSET_MAX_FILE = 8 * 1024 * 1024

def read_index(read):
    # Old mirrors are still valid. Fall back only when the new index is
    # genuinely absent, never on corrupted data, timeout or access errors.
    try:
        data = read(UPDATE_INDEX, 1024**2)
    except (FileNotFoundError, HTTPError) as exc:
        if isinstance(exc, HTTPError) and exc.code != 404:
            raise
        data = read(LEGACY_INDEX, 1024**2)
    if len(data) > 1024**2:
        raise ValueError("Update index exceeds size limit")
    index = json.loads(data)
    if index.get("format") != 1 or index.get("edition") != "classic":
        raise ValueError("Not the Classic update index")
    version(index["latest"])
    return index

def planned_operations(index, current, current_revision):
    """A durable state is (numeric version, revision). A numeric delta
    starts at r0; a reverse revision changes the saved marker only after
    that reverse revision's files have verified successfully."""
    rows = list(plan(index, current))
    current_steps = revision_rows(index, current)
    if len(current_steps) < current_revision:
        raise ValueError("Channel is missing this installed revision; no files changed")
    out = []
    if rows:
        for r in reversed(current_steps[:current_revision]):
            out.append(("reverse", current, r["from"], r))
        for r in rows:
            out.append(("numeric", r["to"], 0, r))
        start_rev = 0
    else:
        start_rev = current_revision
    latest = index["latest"]
    for r in revision_rows(index, latest)[start_rev:]:
        out.append(("forward", latest, r["to"], r))
    # Verify the ENTIRE route before changing the disk. A single oversize
    # package cannot be solved by grouping; reject with an actionable name.
    for _, _, _, row in out:
        size = row.get("bytes")
        if type(size) is not int or not 0 < size <= MAX_BYTES:
            raise ValueError("Single patch exceeds 50 MiB limit or invalid size: " + row["file"])
        if not isinstance(row.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"]):
            raise ValueError("Invalid patch SHA-256: " + row["file"])
    return out

def take_batch(ops):
    """Greedy longest prefix; 50 MiB exactly is permitted."""
    count = total = 0
    for _, _, _, row in ops:
        if total + row["bytes"] > MAX_BYTES:
            break
        total += row["bytes"]
        count += 1
    if not count and ops:
        raise ValueError("Single patch exceeds size limit")
    return ops[:count], total

def expand_staged_transport(load_local, staged):
    """In-transaction expansion of the one historical verified asset pack."""
    pack = load_local(ASSET_TRANSPORT)
    if pack is None:
        return 0
    if len(pack) > ASSET_MAX_PACK or sha(pack) != ASSET_TRANSPORT_SHA:
        raise ValueError("Historical asset transport hash/size mismatch")
    with ZipFile(io.BytesIO(pack)) as z:
        entries = z.infolist()
        names = [e.filename for e in entries]
        if (len(entries) > ASSET_MAX_FILES + 1
                or sum(e.file_size for e in entries) > ASSET_MAX_OUTPUT
                or any(e.file_size > ASSET_MAX_FILE for e in entries)
                or len(names) != len({n.casefold() for n in names})):
            raise ValueError("Historical asset transport limits exceeded")
        manifest = json.loads(z.read("manifest.json"))
        if (manifest.get("format"), manifest.get("edition"), manifest.get("version")) != (1, "classic", "3.7.6"):
            raise ValueError("Historical asset transport version mismatch")
        files = manifest["files"]
        if (not 0 < len(files) <= ASSET_MAX_FILES
                or len(files) != len({n.casefold() for n in files})
                or sum(v["bytes"] for v in files.values()) > ASSET_MAX_OUTPUT):
            raise ValueError("Historical asset manifest exceeds limits")
        expected = {"manifest.json"}
        for name, row in files.items():
            safe(name)
            if (not name.startswith("cache/assets/")
                    or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"])
                    or type(row["bytes"]) is not int
                    or not 0 <= row["bytes"] <= ASSET_MAX_FILE):
                raise ValueError("Invalid historical asset path/size")
            key = "payload/" + row["sha256"]
            expected.add(key)
            if z.getinfo(key).file_size != row["bytes"]:
                raise ValueError("Historical asset size mismatch: " + name)
            present = load_local(name)
            if present is not None:
                if sha(present) != row["sha256"]:
                    raise ValueError("Local asset differs; no files updated: " + name)
            else:
                data = z.read(key)
                if sha(data) != row["sha256"]:
                    raise ValueError("Historical asset hash mismatch: " + name)
                staged[name] = data
        if set(names) != expected:
            raise ValueError("Unexpected historical asset entries")
    staged[ASSET_TRANSPORT] = None
    return len(files)

def apply_batch(root, read, initial, batch, expected_size):
    current, revision = initial
    original, staged = {}, {}
    size = 0
    def load_local(name):
        if name not in staged:
            path = target(root, name)
            original[name] = staged[name] = path.read_bytes() if path.exists() else None
        return staged[name]
    def stage(changes):
        for name, (old, new, payload) in changes.items():
            present = load_local(name)
            if (None if present is None else sha(present)) != old:
                present = verified_text_baseline(name, present, old)
            if (None if present is None else sha(present)) != old:
                actual = "missing" if present is None else sha(present)
                raise ValueError(f"Local file differs; no files updated in this batch: {name} | expected SHA256={old}, actual={actual}")
            data = patched(present, payload)
            if (None if data is None else sha(data)) != new:
                raise ValueError(f"Output hash mismatch: {name}")
            staged[name] = data
    # A prior old client could leave a verified unexpanded pack; safely
    # materialize it in this transaction before applying later deltas.
    expanded = expand_staged_transport(load_local, staged)
    for kind, dest, dest_rev, row in batch:
        count = row["bytes"]
        if size + count > MAX_BYTES:
            raise ValueError("Batch exceeds 50 MiB limit")
        print(f"正在驗證 {row['file']}…", flush=True)
        blob = read("patches/" + row["file"], count)
        if len(blob) != count or sha(blob) != row["sha256"]:
            raise ValueError("Download hash/size mismatch")
        size += len(blob)
        if kind == "numeric":
            if revision != 0 or row["from"] != current:
                raise ValueError("Invalid numeric checkpoint")
            changes = load_patch(blob, current, dest)
            if REVISION_STATE.casefold() in {n.casefold() for n in changes}:
                raise ValueError("Numeric release cannot ship a local revision marker")
            if "原有測試模式.bat" in changes:
                if (row["from"], row["to"], row["sha256"]) != (
                    "2.9.0", "2.9.1", "f8ca915e598a1e00e9f32f86900f8cac016440d95fe4849311a4e2085ded522d"
                ):
                    raise ValueError("Unexpected test launcher change")
                changes.pop("原有測試模式.bat")
            stage(changes)
            meta = json.loads(staged[VERSION].decode("utf-8-sig"))
            if meta["offlineVersion"] != dest or meta["name"] != "經典版 v" + dest:
                raise ValueError("Wrong destination version/edition")
            # Expand any historical transport before the next patch in this
            # same batch, so later updates see the canonical installed tree.
            if ASSET_TRANSPORT in changes:
                expanded += expand_staged_transport(load_local, staged)
        else:
            if dest != current or revision != row["to" if kind == "reverse" else "from"]:
                raise ValueError("Invalid revision checkpoint")
            stage(load_revision(blob, current, row, reverse=kind == "reverse"))
        current, revision = dest, dest_rev
    if size != expected_size:
        raise ValueError("Batch size mismatch")
    if not batch and not expanded:
        return initial, 0
    load_local(REVISION_STATE)
    staged[REVISION_STATE] = (json.dumps({"version": current, "revision": revision}, separators=(",", ":")).encode() if revision else None)
    load_local(VERSION)
    changes = {n: (None if original[n] is None else sha(original[n]),
                   None if data is None else sha(data), data)
               for n, data in staged.items() if original[n] != data or n == VERSION}
    if len(changes) != len({n.casefold() for n in changes}):
        raise ValueError("Case-colliding update chain")
    # The original transaction and write-ahead recovery remain authoritative.
    apply(root, changes, current)
    if read_version(root) != current or installed_revision(root, current) != revision:
        raise ValueError("Committed checkpoint mismatch")
    if expanded:
        print(f"第二章新增素材：{expanded} 檔已校驗並隨批次安裝。", flush=True)
    return (current, revision), size

def update(root, read):
    root = Path(root)
    current = read_version(root)
    index = read_index(read)
    latest = index["latest"]
    if version(current) > version(latest):
        return current, 0
    total = batches = 0
    while True:
        current = read_version(root)
        revision = installed_revision(root, current)
        ops = planned_operations(index, current, revision)
        if not ops:
            # Handle a stranded historical transport even if already latest.
            if target(root, ASSET_TRANSPORT).exists():
                apply_batch(root, read, (current, revision), [], 0)
            return current, total
        batch, expected = take_batch(ops)
        batches += 1
        reset = getattr(read, "begin_batch", None)
        if callable(reset):
            reset()
        dest, rev = batch[-1][1:3]
        print(f"第 {batches} 批：v{current} r{revision} → v{dest} r{rev}，下載 {expected:,} bytes。", flush=True)
        reached, used = apply_batch(root, read, (current, revision), batch, expected)
        if reached != (dest, rev) or reached == (current, revision):
            raise ValueError("Batch did not advance the update checkpoint")
        total += used
        print(f"第 {batches} 批驗證完成：v{dest} r{rev}，後續自動繼續。", flush=True)
        # Re-read durable version/revision and replan; the next batch has
        # a fresh download budget, staging area and recovery journal.

def clean_legacy(root):
    for name, expected in LEGACY_FILES.items():
        try:
            p = target(root, name)
            if p.is_file() and sha(p.read_bytes()) == expected:
                p.unlink()
        except (OSError, ValueError):
            # The obsolete tool is optional and not part of the game transaction.
            continue
    try:
        target(root, "tools/classic-update").rmdir()
    except (OSError, ValueError):
        pass

def cli():
    p = argparse.ArgumentParser()
    p.add_argument("--game", type=Path, default=Path(__file__).resolve().parents[2])
    p.add_argument("--local", type=Path, help="local mirror, for offline validation")
    p.add_argument("--recover", action="store_true")
    args = p.parse_args()
    root = args.game.resolve()
    with launch_lock(root):
        if any(local_server_running(port) for port in (8381, 8382, 8396)):
            raise ValueError("請關閉所有遊戲啟動視窗後重試。")
        if args.recover:
            clean_interrupted(root)
            return
        clean_interrupted(root)
        read = network_reader() if args.local is None else (lambda path, limit: (args.local / path).read_bytes())
        latest, size = update(root, read)
        if version(latest) >= (2, 9, 1):
            clean_legacy(root)
        print(f"經典版 v{latest}" + (f"：已更新（{size:,} bytes）" if size else "：無須更新。"))

def local_server_running(port):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.12):
            return True
    except OSError:
        return False

if __name__ == "__main__":
    try:
        cli()
    except Exception as e:
        print(f"更新未完成：{e}", file=sys.stderr)
        sys.exit(1)
