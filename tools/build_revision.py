"""Build one reversible, reviewed same-version Classic player patch."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from zipfile import ZipFile
from build_delta import read_zip, write

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from updater import MAX_BYTES,load_revision,revision_file,sha

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("before");p.add_argument("after")
    p.add_argument("--revision",type=int,required=True,help="Next consecutive revision (1 starts at base)")
    p.add_argument("--approve",type=Path);p.add_argument("--output",type=Path,default=Path("patches"))
    a=p.parse_args()
    if not 1<=a.revision<=9999:raise ValueError("Out-of-range revision")
    with ExitStack() as stack:
        v,old,before=read_zip(stack,a.before);end,new,after=read_zip(stack,a.after)
        if v!=end:raise ValueError("Use the numeric delta builder when the game version changes")
        names=sorted(n for n in old.keys()|new.keys() if old.get(n)!=new.get(n))
        if not names:raise ValueError("No changes")
        if not a.approve:
            print("\n".join(names));return
        if set(names)!=set(a.approve.read_text(encoding="utf-8-sig").splitlines()):
            raise ValueError("Reviewed list does not match the exact changed paths")
        for n in names:revision_file(n)
        import io
        b=io.BytesIO()
        name=f"classic-v{v}-r{a.revision-1}-to-r{a.revision}.zip"
        row={"from":a.revision-1,"to":a.revision,"file":name}
        m={"format":1,"edition":"classic","version":v,"from":row["from"],"to":row["to"],"files":{}}
        with ZipFile(b,"w") as z:
            for n in names:
                m["files"][n]={"old":old.get(n),"new":new.get(n)}
                if n in old:write(z,"old/"+n,before(n))
                if n in new:write(z,"new/"+n,after(n))
            write(z,"revision.json",json.dumps(m,ensure_ascii=False,separators=(",",":")).encode())
        blob=b.getvalue()
        if len(blob)>MAX_BYTES:raise ValueError("Revision too large")
        for reverse in (False,True):
            for n,(_,_,payload) in load_revision(blob,v,row,reverse).items():
                expected = (before(n) if n in old else None) if reverse else (after(n) if n in new else None)
                if payload != expected:
                    raise ValueError("Revision replay did not match: " + n)
        a.output.mkdir(parents=True,exist_ok=True)
        with (a.output/name).open("xb") as f:f.write(blob)
        print(json.dumps({**row,"bytes":len(blob),"sha256":sha(blob),"changed":len(names)},ensure_ascii=False))
if __name__=="__main__":main()
