"""Import project names without replacing account or device settings."""
import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import PureWindowsPath
from profile_paths import clean
from snapshot import SETTINGS, backup, check, plain, read_db, schema


def norm(path):
    return str(PureWindowsPath(clean(path))).casefold()


def identity(paths,mapper=None):
    return frozenset(norm(mapper.translate(r) if mapper else r) for r in paths)


def setting(db,key,default):
    row=db.execute("select value from settings where scope='global' and key=?",(key,)).fetchone()
    return json.loads(row[0]) if row else default


def catalog(db,settings=None):
    tables=schema(db)
    if not {"projects","project_roots","threads"}<=tables.keys():
        return []
    if not {"id","name"}<=tables["projects"] or not {"project_id","path"}<=tables["project_roots"]:
        return []
    data={}
    for pid,name,path in db.execute("select p.id,p.name,r.path from projects p join project_roots r on p.id=r.project_id"):
        if path:
            data.setdefault(pid,dict(id=pid,name=name,roots=[],threads=[]))["roots"].append(path)
    by_root={}
    for p in data.values():
        for r in p["roots"]:
            key=norm(r)
            by_root[key]=p if key not in by_root else None
    by_set={identity(p["roots"]):p for p in data.values()}
    assigned={}
    if settings and settings.is_file():
        plain(settings)
        with read_db(settings) as local:
            if {"scope","key","value"}<=schema(local).get("settings",set()):
                legacy=setting(local,"local-projects",{})
                mapped={}
                for key,info in legacy.items():
                    project=by_set.get(identity(info.get("rootPaths",[])))
                    if project:
                        mapped[key]=project
                        project["name"]=info.get("name") or project["name"]
                for thread,link in setting(local,"thread-project-assignments",{}).items():
                    if isinstance(link,dict) and link.get("projectId") in mapped:
                        assigned[thread]=mapped[link["projectId"]]
    cols=tables["threads"]
    fields=["id"]+[k if k in cols else "null" for k in ("cwd","project_id")]
    for key,cwd,pid in db.execute("select "+",".join(fields)+" from threads"):
        project=data.get(pid) or assigned.get(key) or by_root.get(norm(cwd))
        if project:
            project["threads"].append(key)
    return list(data.values())


def pending(root,meta,mapper):
    incoming=meta.get("projects_data",[])
    if not incoming:
        return False
    state=next(root.glob("state_*.sqlite"),None)
    if not state:
        return False
    with read_db(state) as db:
        existing=catalog(db)
    names={identity(p["roots"]):p["name"] for p in existing}
    global_path=root/SETTINGS
    if global_path.is_file():
        plain(global_path)
        with read_db(global_path) as db:
            if {"scope","key","value"}<=schema(db).get("settings",set()):
                local=setting(db,"local-projects",{})
                if local:
                    names_ui={identity(p.get("rootPaths",[])):p["name"] for p in local.values()}
                    if any(names_ui.get(identity(p["roots"],mapper))!=p["name"] for p in incoming):
                        return True
    return any(names.get(identity(p["roots"],mapper))!=p["name"] for p in incoming)


def apply(stage,root,meta,mapper,selected):
    projects=meta.get("projects_data",[])
    if not projects:
        return
    state=next(stage.glob("state_*.sqlite"))
    now=int(time.time()*1000)
    records=[]
    with closing(sqlite3.connect(state)) as db:
        db.execute("pragma trusted_schema=off")
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,False)
        tables=schema(db)
        if not {"projects","project_roots"}<=tables.keys():
            return
        groups={}
        for pid,r in db.execute("select project_id,path from project_roots"):
            groups.setdefault(pid,[]).append(r)
        matches={identity(paths,mapper):pid for pid,paths in groups.items()}
        known={row[0] for row in db.execute("select id from threads")}
        for p in projects:
            paths=[mapper.translate(r) for r in p["roots"]]
            keys=set(p["threads"])&known
            if not paths or not p["name"]:
                continue
            pid=matches.get(identity(paths),p["id"])
            roots=set(identity(groups.get(pid,[]),mapper))
            if not db.execute("select 1 from projects where id=?",(pid,)).fetchone():
                values=dict(id=pid,name=p["name"],position=db.execute("select count(*) from projects").fetchone()[0],
                            created_at_ms=now,updated_at_ms=now,metadata="{}")
                cols=[k for k in values if k in tables["projects"]]
                db.execute("insert into projects("+",".join(cols)+") values("+",".join("?"*len(cols))+")",
                           [values[k] for k in cols])
            else:
                db.execute("update projects set name=? where id=?",(p["name"],pid))
            for old, in db.execute("select path from project_roots where project_id=?",(pid,)).fetchall():
                new=mapper.translate(old)
                if new!=old:
                    db.execute("update project_roots set path=? where project_id=? and path=?",(new,pid,old))
            for path in paths:
                if norm(path) in roots:
                    continue
                if "position" in tables["project_roots"]:
                    db.execute("insert into project_roots(project_id,path,position) select ?,?,coalesce(max(position),-1)+1 "
                               "from project_roots where project_id=?",(pid,path,pid))
                else:
                    db.execute("insert into project_roots(project_id,path) values(?,?)",(pid,path))
                roots.add(norm(path))
            records.append((pid,p["name"],paths,keys))
        db.commit()
        check(db)
    if not records:
        return
    target=stage/SETTINGS
    if SETTINGS not in meta["files"] and (root/SETTINGS).is_file():
        plain(root/SETTINGS)
        backup(root/SETTINGS,target)
    if not target.is_file():
        return
    with closing(sqlite3.connect(target)) as db:
        db.execute("pragma trusted_schema=off")
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,False)
        if not {"scope","key","value"}<=schema(db).get("settings",set()):
            return
        local=setting(db,"local-projects",{})
        order=setting(db,"project-order",[])
        assignments=setting(db,"thread-project-assignments",{})
        hosts=setting(db,"thread-project-membership-host-ids",{})
        map_key="app-server-project-id-by-legacy-project-id-by-host"
        maps=setting(db,map_key,{})
        current_ids={p["id"] for p in projects}
        with read_db(state) as state_db:
            current_ids.update(row[0] for row in state_db.execute("select id from projects"))
        active=[m for m in maps.values() if isinstance(m,dict) and current_ids.intersection(m.values())]
        by_root={identity(info.get("rootPaths",[]),mapper):key for key,info in local.items()}
        for pid,name,paths,keys in records:
            key=by_root.get(identity(paths)) or str(uuid.uuid4())
            info=local.setdefault(key,dict(id=key,createdAt=now))
            existing=[mapper.translate(r) for r in info.get("rootPaths",[])]
            info.update(name=name,rootPaths=list(dict.fromkeys(paths+existing)),updatedAt=now)
            if key not in order:
                order.append(key)
            for m in active:
                m[key]=pid
            for thread in keys:
                if thread not in assignments or selected is None or thread in selected:
                    assignments[thread]=dict(projectKind="local",projectId=key)
                    hosts[thread]="local"
        for key,value in (("local-projects",local),("project-order",order),("thread-project-assignments",assignments),
                          ("thread-project-membership-host-ids",hosts),(map_key,maps)):
            db.execute("insert or replace into settings(scope,key,value) values('global',?,?)",
                       (key,json.dumps(value,ensure_ascii=False)))
        db.commit()
        check(db)
    meta["files"][SETTINGS]="staged"
