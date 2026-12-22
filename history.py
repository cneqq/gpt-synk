import json
import sqlite3
import uuid
from pathlib import Path
from snapshot import digest, inventory, require


def fingerprints(root: Path) -> dict:
    if not root.exists():
        return {}
    options=dict(archives=True,settings=True)
    before=inventory(root,**options)
    hashes={}
    for name in before:
        p=root/name
        hashes[name]=digest(p)
        if name.endswith(".sqlite"):
            wal=Path(str(p)+"-wal")
            if wal.exists() and wal.stat().st_size:
                hashes[name]+=digest(wal)
    require(before==inventory(root,**options),"Профиль меняется, повторите после закрытия Codex")
    return hashes


class History:
    def __init__(self,home: Path):
        self.home=home
        home.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(home/"journal.sqlite")
        self.db.executescript("""
        create table if not exists identity(id text);
        create table if not exists events(version integer primary key, at text default(datetime('now','localtime')),
        profile text, peer text, kind text, package text, remote text, local text, conflicts text);
        create table if not exists paths(old text primary key, new text);
        """)
        if not self.db.execute("select 1 from identity").fetchone():
            self.db.execute("insert into identity values(?)",(uuid.uuid4().hex,))
            self.db.commit()
        self.id=self.db.execute("select id from identity").fetchone()[0]

    def compare(self,root,meta,current):
        row=self.db.execute("select remote,local from events where profile=? and peer=? and kind='Импорт' "
                            "order by version desc limit 1",(str(root),meta["device"])).fetchone()
        remote,local=map(json.loads,row) if row else ({},{})
        files=meta["files"]
        delta={n for n in files.keys()|remote.keys() if files.get(n)!=remote.get(n)}
        changed={n for n in current.keys()|local.keys() if current.get(n)!=local.get(n)}
        conflicts={n for n in changed if current.get(n)!=files.get(n)}
        # A session and its index can be changed independently. Review them as a unit.
        return sorted(delta), sorted(conflicts)

    def record(self,root,meta,path,kind,local,conflicts):
        self.db.execute("insert into events(profile,peer,kind,package,remote,local,conflicts) values(?,?,?,?,?,?,?)",
                        (str(root),meta["device"],kind,str(path),json.dumps(meta["files"]),
                         json.dumps(local),json.dumps(conflicts)))
        self.db.commit()

    def recent(self,root):
        return self.db.execute("select version,at,peer,kind,package,conflicts from events where profile=? "
                               "order by version desc limit 20",(str(root),)).fetchall()

    def mapping(self,old):
        row=self.db.execute("select new from paths where old=?",(old,)).fetchone()
        return row[0] if row else ""
