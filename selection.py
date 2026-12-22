"""Selective imports operate only on temporary database snapshots."""
import json
import shutil
import sqlite3
import tempfile
import zipfile
from compression import zstd
from contextlib import closing
from pathlib import Path

from snapshot import DATABASE, SETTINGS, backup, check, digest, read_db, require, schema


def choices(package: Path, root: Path, meta: dict, legacy_projects=None) -> list:
    state = next(n for n in meta["files"] if n.startswith("state_"))
    if not (root/state).exists():
        return []
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/state
        with zipfile.ZipFile(package) as z, z.open(state) as src, path.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        require(digest(path) == meta["files"][state], "Повреждена база чатов")
        with read_db(root/state) as local, read_db(path) as incoming:
            if legacy_projects is not None and "projects_data" not in meta:
                from projects import catalog
                legacy_projects.extend(catalog(incoming))
            existing = {r[0] for r in local.execute("select id from threads")}
            cols = schema(incoming)["threads"]
            label = "title" if "title" in cols else "id"
            return [(key, str(title or key), key in existing)
                    for key, title in incoming.execute(f"select id,{label} from threads order by {label}")]


def merge_turns(db):
    # Numeric IDs are local to each database. Allocate fresh IDs and rebind facts.
    db.execute("delete from facts where turn in (select id from turns where rollout in chosen)")
    db.execute("delete from turns where rollout in chosen")
    db.execute("insert into turns(rollout,turn_id,position,final_agent_ordinal) "
               "select rollout,turn_id,position,final_agent_ordinal from src.turns where rollout in chosen")
    db.execute("""insert into facts(turn,ordinal,fact_index,item_id,payload)
        select dest.id,f.ordinal,f.fact_index,f.item_id,f.payload from src.facts f
        join src.turns t on t.id=f.turn join main.turns dest
        on dest.rollout=t.rollout and dest.turn_id=t.turn_id where t.rollout in chosen""")


def merge_db(local: Path, incoming: Path, selected: set[str]) -> None:
    result = incoming.with_suffix(".merged")
    if local.exists():
        backup(local, result)
    else:
        shutil.copyfile(incoming, result)
    with closing(sqlite3.connect(result)) as db:
        db.execute("pragma trusted_schema=off")
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
        db.execute("pragma foreign_keys=off")
        tables = schema(db)
        db.execute("attach database ? as src", (str(incoming),))
        db.execute("create temp table chosen(id text primary key)")
        db.executemany("insert into chosen values(?)", [(key,) for key in selected])
        project_ids={}
        if "threads" in tables:
            require(not db.execute("select id from chosen except select id from src.threads").fetchone(),
                    "Список чатов изменился")
            for table, field in (("projects","project_id"), ("thread_sections","thread_section_id")):
                if field not in tables["threads"] or table not in tables:
                    continue
                if table == "projects" and "project_roots" in tables:
                    from projects import merge_ids
                    project_ids=merge_ids(db,tables)
                    db.create_function("local_project",1,project_ids.get)
                    continue
                ids = f"select {field} from src.threads where id in chosen and {field} not in (select id from main.{table})"
                db.execute(f"insert into {table} select * from src.{table} where id in ({ids})")
        for table, cols in tables.items():
            field = next((f for f in ("thread_id","session_id","child_thread_id") if f in cols), None)
            if table == "threads":
                field = "id"
            if not field:
                continue
            quoted = '"'+table.replace('"','""')+'"'
            fields = ",".join('"'+c.replace('"','""')+'"' for c in sorted(cols))
            if local.exists():
                db.execute(f"delete from main.{quoted} where {field} in chosen")
            else:
                db.execute(f"delete from main.{quoted}")
            source=fields
            if table=="threads" and project_ids:
                source=source.replace('"project_id"','local_project("project_id")')
            db.execute(f"insert into main.{quoted}({fields}) select {source} from src.{quoted} where {field} in chosen")
        if "turns" in tables:
            require(tables["turns"] == {"id","rollout","turn_id","position","final_agent_ordinal"}
                    and tables.get("facts") == {"turn","ordinal","fact_index","item_id","payload"},
                    "Неизвестный формат метаданных чатов")
            if not local.exists():
                db.execute("delete from facts")
                db.execute("delete from turns")
            merge_turns(db)
        db.commit()
        check(db)
    result.replace(incoming)


def merge(stage: Path, root: Path, files: dict, selected: set[str]) -> dict:
    require(selected, "Нет выбранных чатов")
    state = next(n for n in files if n.startswith("state_"))
    require((root/state).exists(), "Исходный профиль изменился")
    with read_db(stage/state) as db:
        ids = {r[0] for r in db.execute("select id from threads")}
    kept = {}
    for name in files:
        p = stage/name
        if DATABASE.fullmatch(name):
            merge_db(root/name, p, selected)
        elif name == SETTINGS:
            continue
        elif name == "session_index.jsonl":
            index = root/name
            with p.with_suffix(".merged").open("xb") as out:
                for source, take in ((index, False), (p, True)):
                    if source.exists():
                        with source.open("rb") as stream:
                            for line in stream:
                                if (json.loads(line)["id"] in selected) == take:
                                    out.write(line.rstrip(b"\r\n")+b"\n")
            p.with_suffix(".merged").replace(p)
        elif not name.startswith("attachments/"):
            owners = {key for key in ids if key in name}
            if not owners:
                opener = zstd.open if p.suffix == ".zst" else open
                with opener(p,"rb") as stream:
                    row = json.loads(stream.readline())
                    key = row.get("payload",{}).get("id")
                    require(key in ids, "Не удалось связать файл с чатом")
                    owners = {key}
            if owners and not owners <= selected:
                continue
        kept[name] = digest(p)
    return kept
