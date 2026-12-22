import hashlib
import os
import re
import sqlite3
import time
import operation
from contextlib import closing
from pathlib import Path

DEFAULT = Path(os.getenv("CODEX_HOME") or Path.home()/".codex")
DATABASE = re.compile(r"(state|thread_history|turn_metadata|goals)_\d+\.sqlite")
GROUPS = {"sessions", "attachments", "archived_sessions"}
SETTINGS = ".codex-global-state.sqlite"


def require(ok, message: str) -> None:
    if not ok:
        raise ValueError(message)


def digest(path: Path) -> str:
    h=hashlib.sha256()
    with path.open("rb") as stream:
        while chunk:=stream.read(1024*1024):
            operation.check()
            h.update(chunk)
    return h.hexdigest()


def read_db(path: Path):
    db = sqlite3.connect(path.absolute().as_uri()+"?mode=ro", uri=True)
    db.execute("pragma trusted_schema=off")
    return closing(db)


def schema(db: sqlite3.Connection) -> dict:
    return {name: {c[1] for c in db.execute("select * from pragma_table_info(?)",(name,))}
            for name, in db.execute("select name from sqlite_master where type='table'")
            if not name.startswith("sqlite_")}


def check(db: sqlite3.Connection) -> None:
    require(db.execute("pragma integrity_check").fetchall()==[("ok",)], "Повреждена база SQLite")
    require(not db.execute("pragma foreign_key_check").fetchone(), "Нарушены связи SQLite")


def backup(source: Path, target: Path) -> None:
    deadline = time.monotonic()+180
    def progress(status, remaining, total):
        operation.check()
        if time.monotonic()>deadline:
            raise TimeoutError("База занята или слишком долго меняется")
    with read_db(source) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst, pages=512, progress=progress)
        dst.execute("pragma trusted_schema=off")
        dst.execute("pragma journal_mode=delete")
        check(dst)


def plain(p: Path) -> None:
    require(not (p.is_symlink() or p.is_junction() or
                 getattr(p.lstat(),"st_file_attributes",0)&1024), "Ссылка или облачный файл")


def allowed(name: str) -> bool:
    parts = name.split("/")
    if len(parts)==1:
        return bool(DATABASE.fullmatch(name) or name in {SETTINGS,"session_index.jsonl"})
    return (parts[0] in GROUPS and (parts[0]=="attachments" or name.endswith((".jsonl",".jsonl.zst")))
            and not parts[-1].lower().endswith((".tmp",".lock","-wal","-shm",".sqlite",".db",".pem",".key"))
            and not parts[-1].lower().startswith((".env","auth.json","id_rsa","id_ed25519")))


def inventory(root: Path, archives=False, attachments=True, settings=False, days=0) -> dict:
    require(root.is_dir(), "Папка Codex не найдена")
    plain(root)
    files = {}
    def visit(folder):
        for p in folder.iterdir():
            operation.check()
            name = p.relative_to(root).as_posix()
            if folder==root:
                if name=="archived_sessions" and not archives or name=="attachments" and not attachments:
                    continue
                if name==SETTINGS and not settings:
                    continue
                if name not in GROUPS and not allowed(name):
                    continue
            plain(p)
            if p.is_dir():
                visit(p)
            elif allowed(name):
                stat=p.stat()
                files[name]=(stat.st_size, stat.st_mtime_ns)
                if name.endswith(".sqlite"):
                    wal=Path(str(p)+"-wal")
                    if wal.exists():
                        plain(wal)
                        files[name]+=(wal.stat().st_size,wal.stat().st_mtime_ns)
    visit(root)
    return files


def inactive(db,days):
    if not days:
        return set()
    cols=schema(db)["threads"]
    fields=[key+("/1000.0" if key.endswith("_ms") else "") for key in
            ("updated_at_ms","updated_at","created_at_ms","created_at") if key in cols]
    require(fields,"В базе нет даты активности. Отключите фильтр чатов.")
    cutoff=time.time()-abs(days)*86400
    stamp="coalesce("+",".join(fields)+",0)"
    return {k for k,t in db.execute("select id,"+stamp+" from threads")
            if not t or (t<cutoff if days>0 else t>=cutoff)}


def scan(root: Path, **options) -> dict:
    files=inventory(root,**options)
    chats=0
    projects=0
    roots=set()
    databases={}
    for p in [*root.glob("*.sqlite"), *root.glob("sqlite/*.sqlite"), *root.glob("*.db")]:
        plain(p)
        with read_db(p) as db:
            tables=schema(db)
            databases[p.name]=sorted(tables)
            if p.name not in files:
                continue
            cols=tables.get("threads",set())
            period=options.get("days",0)
            if "projects" in tables and not period:
                projects+=db.execute("select count(*) from projects").fetchone()[0]
            if cols:
                where=" where archived=0" if "archived" in cols and not options.get("archives") else ""
                excluded=inactive(db,period)
                included={key for key, in db.execute("select id from threads"+where) if key not in excluded}
                chats+=len(included)
                if "cwd" in cols:
                    roots.update(cwd for key,cwd in db.execute("select id,cwd from threads"+where)
                                 if cwd and key in included)
                if period and "projects" in tables:
                    from projects import catalog
                    for project in catalog(db,root/SETTINGS):
                        if included.intersection(project["threads"]):
                            projects+=1
                            roots.update(project["roots"])
            if not period and "path" in tables.get("project_roots",set()):
                roots.update(r[0] for r in db.execute("select path from project_roots") if r[0])
    return dict(chats=chats, projects=projects, roots=sorted(roots), databases=databases,
                attachments=sum(n.startswith("attachments/") for n in files),
                size=sum(v[0]+(v[2] if len(v)>2 else 0) for v in files.values()))


def sanitize(path: Path, hidden: set[str]) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("pragma trusted_schema=off")
        db.execute("pragma secure_delete=on")
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,False)
        tables=schema(db)
        if "remote_control_enrollments" in tables:
            db.execute("delete from remote_control_enrollments")
        if hidden:
            db.execute("create temp table excluded(id text primary key)")
            db.executemany("insert into excluded values(?)",[(i,) for i in hidden])
            for table,cols in tables.items():
                fields=cols & {"thread_id","session_id","parent_thread_id","child_thread_id"}
                if table=="threads":
                    fields={"id"}
                for field in fields:
                    db.execute('delete from "'+table.replace('"','""')+f'" where "{field}" in (select id from excluded)')
            if {"rollout","id"}<=tables.get("turns",set()):
                db.execute("create temp table removed as select id from turns where exists "
                           "(select 1 from excluded where instr(turns.rollout,excluded.id)>0)")
                if "turn" in tables.get("facts",set()):
                    db.execute("delete from facts where turn in (select id from removed)")
                db.execute("delete from turns where id in (select id from removed)")
        db.commit()
        db.execute("vacuum")
        check(db)
