"""Build a reviewed patch from two authorized, complete Classic release ZIPs."""
import argparse
import base64
from contextlib import ExitStack
from difflib import SequenceMatcher
from hashlib import sha256
import json
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from updater import MAX_BYTES, VERSION, load_patch, patched, safe, sha, version

def read_zip(stack, path):
    z = stack.enter_context(ZipFile(path))
    members = [x.filename for x in z.infolist() if not x.is_dir()]
    if len(set(members)) != len(members):
        raise ValueError("Duplicate ZIP entry")
    (ver,) = [n for n in members if n == VERSION or n.endswith("/" + VERSION)]
    prefix = ver[:-len(VERSION)]
    if not all(n.startswith(prefix) for n in members):
        raise ValueError("Mixed ZIP roots")
    meta = json.loads(z.read(ver).decode("utf-8-sig"))
    v = meta["offlineVersion"]
    version(v)
    if meta["name"] != f"經典版 v{v}":
        raise ValueError("Not a Classic release")
    paths = [n[len(prefix):] for n in members]
    if len(paths) != len({n.casefold() for n in paths}):
        raise ValueError("ZIP paths collide on Windows")
    return v, {n: sha256(z.read(prefix+n)).hexdigest() for n in paths}, lambda n: z.read(prefix+n)

def edits(a, b):
    aa, bb = a.splitlines(keepends=True), b.splitlines(keepends=True)
    offsets = [0]
    for line in aa:
        offsets.append(offsets[-1] + len(line))
    out = []
    for tag,i,j,k,l in SequenceMatcher(None, aa, bb).get_opcodes():
        if tag == "equal":
            continue
        start, end = offsets[i], offsets[j]
        x, y = a[start:end], b"".join(bb[k:l])
        prefix = 0
        for left,right in zip(x,y):
            if left != right:
                break
            prefix += 1
        x,y = x[prefix:],y[prefix:]
        suffix = 0
        for left,right in zip(reversed(x),reversed(y)):
            if left != right:
                break
            suffix += 1
        out.append([start+prefix,end-suffix,base64.b64encode(y[:-suffix] if suffix else y).decode("ascii")])
    return out

def write(z, n, b):
    i = ZipInfo(n, (2020,1,1,0,0,0))
    z.writestr(i,b,compress_type=ZIP_DEFLATED,compresslevel=9)

def main():
    p = argparse.ArgumentParser()
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("--approve", type=Path, help="UTF-8 reviewed list, one changed path per line")
    p.add_argument("--output", type=Path, default=Path("patches"))
    args=p.parse_args()
    with ExitStack() as stack:
        src, a, ar = read_zip(stack,args.before)
        dest, b, br = read_zip(stack,args.after)
        if version(dest) <= version(src):
            raise ValueError("Not an upgrade")
        names = sorted(n for n in a.keys() | b.keys() if a.get(n)!=b.get(n))
        if not args.approve:
            print("\n".join(names))
            return
        approved = set(args.approve.read_text(encoding="utf-8-sig").splitlines())
        if set(names) != approved:
            raise ValueError(f"Unreviewed or missing changes: {set(names)^approved}")
        args.output.mkdir(parents=True,exist_ok=True)
        path=args.output/f"classic-v{src}-to-v{dest}.zip"
        import io
        buf=io.BytesIO()
        m={"format":2,"edition":"classic","from":src,"to":dest,"files":{}}
        with ZipFile(buf,"w") as z:
            for n in names:
                safe(n)
                old,new=a.get(n),b.get(n)
                d=m["files"][n]={"old":old,"new":new}
                if old is None:
                    write(z,"files/"+n,br(n))
                elif new is not None:
                    d["edits"]=edits(ar(n),br(n))
            write(z,"patch.json",json.dumps(m,ensure_ascii=False,separators=(",",":")).encode())
        blob=buf.getvalue()
        for n, (old,new,payload) in load_patch(blob,src,dest).items():
            result=patched(ar(n) if old is not None else None,payload)
            assert result==(br(n) if new is not None else None), n
        with path.open("xb") as f:
            f.write(blob)
        print(json.dumps({"from":src,"to":dest,"file":path.name,"bytes":len(blob),"sha256":sha(blob),"changed":len(names)},ensure_ascii=False))
if __name__=="__main__":
    main()
