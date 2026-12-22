"""Per-chat comparison against the last installed pair of versions."""
import hashlib
import sqlite3
import operation
from contextlib import closing
from pathlib import Path
from snapshot import digest, inventory, read_db, schema

CONFLICT="Конфликт"
UNKNOWN="Версии различаются"
REMOTE="Изменён на другом ПК"
LOCAL="Изменён здесь"
NEW="Новый"
SAME="Без изменений"


def signatures(root: Path, files=None):
    if not root.exists():
        return {}
    if files is None:
        files={n:digest(root/n) for n in inventory(root,archives=True) if n.startswith(
               ("sessions/","archived_sessions/","attachments/"))}
    hashes={}
    for path in root.glob("state_*.sqlite"):
        with read_db(path) as db:
            cols=schema(db)["threads"]
            fields=[name for name in ("id","title","name","archived","updated_at_ms","updated_at","preview",
                    "model","is_pinned","project_id","tokens_used") if name in cols]
            for row in db.execute("select "+",".join(fields)+" from threads"):
                hashes[row[0]]=hashlib.sha256(repr(row).encode())
    for name,value in sorted(files.items()):
        if "/" in name:
            for key,h in hashes.items():
                if key in name:
                    h.update((name+value).encode())
    for pattern in ("thread_history_*.sqlite","goals_*.sqlite","state_*.sqlite"):
        for path in root.glob(pattern):
            with read_db(path) as db:
                for table,cols in schema(db).items():
                    if "thread_id" not in cols or table=="thread_read_receipts":
                        continue
                    fields=",".join('"'+c.replace('"','""')+'"' for c in sorted(cols))
                    quoted=table.replace('"','""')
                    # The order of rows can change after a selective import.
                    rows={}
                    for row in db.execute(f'select thread_id,{fields} from "{quoted}"'):
                        operation.check()
                        if row[0] in hashes:
                            rows.setdefault(row[0],[]).append(hashlib.sha256(repr(row).encode()).digest())
                    for key,parts in rows.items():
                        hashes[key].update(table.encode())
                        for part in sorted(parts):
                            hashes[key].update(part)
    return {key:h.hexdigest() for key,h in hashes.items()}


def baseline(home,root,peer,updates=None):
    with closing(sqlite3.connect(home/"journal.sqlite")) as db:
        db.execute("""create table if not exists chat_versions(
          profile text, peer text, chat text, here text, there text, primary key(profile,peer,chat))""")
        if updates:
            db.executemany("insert or replace into chat_versions values(?,?,?,?,?)",
                           [(str(root),peer,k,a,b) for k,(a,b) in updates.items()])
            db.commit()
        return {key:(a,b) for key,a,b in db.execute(
            "select chat,here,there from chat_versions where profile=? and peer=?",(str(root),peer))}


def classify(here,there,previous):
    if here is None:
        return NEW
    if not there:
        return UNKNOWN
    if here==there:
        return SAME
    if not previous:
        return UNKNOWN
    a,b=previous
    if here!=a and there!=b:
        return CONFLICT
    if here!=a:
        return LOCAL
    return REMOTE if there!=b else SAME


def compare(items,here,meta,previous):
    result=[]
    for key,title,exists in items:
        before=previous.get(key)
        reverse=meta.get("previous",{}).get(key)
        if not before and reverse:
            before=tuple(reversed(reverse))
        status=classify(here.get(key),meta.get("versions",{}).get(key),before)
        if status!=SAME:
            result.append((key,title,exists,status))
    return sorted(result,key=lambda r:r[3]!=CONFLICT)
