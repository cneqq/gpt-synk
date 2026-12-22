"""Translate Windows paths only in known metadata fields on staged copies."""
import json
import re
import sqlite3
import operation
from compression import zstd
from contextlib import closing
from pathlib import Path, PureWindowsPath

from snapshot import check, schema


def clean(value):
    return str(value).replace("/", "\\").removeprefix("\\\\?\\")


def local_path(value):
    path=clean(value)
    return bool(re.match(r"^[A-Za-z]:\\",path)) and ".." not in PureWindowsPath(path).parts


def user_dir(value):
    parts=PureWindowsPath(clean(value)).parts
    if len(parts)>=3 and parts[1].casefold()=="users" and re.fullmatch(r"[a-zA-Z]:\\",parts[0]):
        return str(PureWindowsPath(*parts[:3]))
    return ""


class Mapper:
    def __init__(self,meta,root,mappings=None):
        self.root=Path(root)
        source=meta["source"]
        old=user_dir(source) or meta.get("source_home","")
        new=user_dir(root) or str(Path.home())
        self.rules={}
        self.old=old
        self.new=new
        self.refs=set()
        self.warnings=set()
        self.changed=0
        self.sessions={}
        self.attachment_names={}
        if old and len(PureWindowsPath(clean(old)).parts)>=2:
            self.add(old,new)
        for key,value in (mappings or {}).items():
            self.add(key,value)
        self.add(source,root)

    def add(self,old,new):
        self.rules[clean(old).rstrip("\\").casefold()]=clean(new)

    def attachment(self,original,target):
        self.attachment_names[clean(original).casefold()]=target
        self.rules[clean(self.root/original).casefold()]=str(self.root/target)

    def translate(self,value):
        if not isinstance(value,str):
            return value
        path=clean(value)
        relative=self.attachment_names.get(path.casefold())
        if relative:
            return relative if "/" in value else clean(relative)
        if not re.match(r"^[A-Za-z]:\\",path):
            return value
        parts=PureWindowsPath(path).parts
        if ".." in parts:
            self.warnings.add("Неоднозначный путь — "+value)
            return value
        for length in range(len(parts),0,-1):
            prefix=str(PureWindowsPath(*parts[:length])).rstrip("\\").casefold()
            if prefix in self.rules:
                new=str(PureWindowsPath(self.rules[prefix],*parts[length:]))
                if self.attachment_names and Path(new).is_relative_to(self.root):
                    name=clean(Path(new).relative_to(self.root)).casefold()
                    if name in self.attachment_names:
                        new=str(self.root/self.attachment_names[name])
                return value if new.casefold()==path.casefold() else new
        return value

    def path(self,value,kind="path"):
        if not isinstance(value,str):
            return value
        new=self.translate(value)
        if new!=value:
            self.changed+=1
        if re.match(r"^[A-Za-z]:\\",clean(new)):
            self.refs.add((kind,clean(new)))
        return new

    def verify(self,stage,files):
        available={n.casefold() for n in files}
        for kind,name in self.refs:
            p=Path(name)
            if self.old and self.old.casefold()!=self.new.casefold() and (
                    name.casefold()==self.old.casefold() or name.casefold().startswith(self.old.casefold()+"\\")):
                self.warnings.add("Старый профиль — "+name)
            elif user_dir(name) and user_dir(name).casefold()!=self.new.casefold():
                self.warnings.add("Другой профиль Windows — "+name)
            if kind=="path":
                continue
            if ".." in p.parts:
                continue
            if kind=="project":
                if not p.is_dir():
                    self.warnings.add("Нет папки проекта — "+name)
                continue
            if p.is_relative_to(self.root):
                rel=p.relative_to(self.root).as_posix().casefold()
                if (rel in available and (stage/rel).is_file()) or (
                        kind=="session" and rel+".zst" in available and (stage/(rel+".zst")).is_file()):
                    continue
            if not p.is_file() and not (kind=="session" and Path(name+".zst").is_file()):
                self.warnings.add(("Нет сессии — " if kind=="session" else "Нет вложения — ")+name)
        return sorted(self.warnings)

    def fields(self,data,attachment=False):
        if not isinstance(data,dict):
            return
        for key in ("cwd","sourceCwd","workspaceRoot","workspace_root","projectPath","project_path","root"):
            if key in data:
                data[key]=self.path(data[key],"project")
        for key in ("runtime_workspace_roots","runtimeWorkspaceRoots","projectSources","workspace_roots"):
            if isinstance(data.get(key),list):
                data[key]=[self.path(v,"project") for v in data[key]]
        for key in ("attachment_path","attachmentPath","local_path","localPath","file_path","filePath","image_path","imagePath","path"):
            if key in data:
                data[key]=self.path(data[key],"attachment" if attachment or key!="path" else "path")
        for key,value in data.items():
            if (isinstance(value,str) and key.lower().endswith(("path","directory","root"))
                    and self.translate(value)!=value):
                self.warnings.add("Осталась ссылка в метаданных — "+value)
        for key in ("attachments","files","local_images","images","content","changes","commandActions"):
            values=data.get(key)
            if isinstance(values,list):
                for i,item in enumerate(values):
                    is_file=key not in ("changes","commandActions")
                    if isinstance(item,dict):
                        self.fields(item,is_file)
                    elif key in ("attachments","files","local_images","images"):
                        values[i]=self.path(item,"attachment")
        for key in ("attachment","file","image","thread_settings","applied","workspace"):
            self.fields(data.get(key),key in ("attachment","file","image"))

    def database(self,p):
        with closing(sqlite3.connect(p)) as db:
            db.execute("pragma trusted_schema=off")
            db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,False)
            tables=schema(db)
            for table,field,kind in (
                ("threads","cwd","project"),("threads","rollout_path","session"),
                ("project_roots","path","project"),("turns","rollout","session"),
                ("rollout_migration_skipped_rollouts","rollout_path","session"),
                ("thread_attachments","path","attachment"),("attachments","path","attachment"),
                ("attachments","file_path","attachment")):
                if field not in tables.get(table,set()):
                    continue
                def mapped(value):
                    return self.path(value,kind)
                db.create_function("mapped",1,mapped)
                db.execute(f'update "{table}" set "{field}"=mapped("{field}") where typeof("{field}")="text"')
            if {"id","rollout_path"}<=tables.get("threads",set()):
                for key,path in db.execute("select id,rollout_path from threads where rollout_path is not null"):
                    self.sessions[clean(path).casefold().removesuffix(".zst")]=key
            for table,col in (("thread_attachments","payload"),("projects","metadata"),
                              ("thread_items","item_json"),("thread_realtime_items","item_json"),
                              ("settings","value")):
                if col not in tables.get(table,set()):
                    continue
                def update(raw):
                    operation.check()
                    if not isinstance(raw,str) or not (":/" in raw or ":\\" in raw or "attachments" in raw.lower()):
                        return raw
                    try:
                        data=json.loads(raw)
                    except (ValueError,RecursionError):
                        return raw
                    before=self.changed
                    self.fields(data,table=="thread_attachments")
                    return raw if self.changed==before else json.dumps(data,ensure_ascii=False,separators=(",",":"))
                db.create_function("rewrite_metadata",1,update)
                db.execute(f'update "{table}" set "{col}"=rewrite_metadata("{col}") '
                           f'where typeof("{col}")="text" and (instr("{col}",?) or instr("{col}",?) or "{col}" like \'%attachments%\') '
                           f'and "{col}"!=rewrite_metadata("{col}")',(":\\",":/"))
            db.commit()
            check(db)

    def session(self,p,stage):
        temp=p.with_suffix(".tmp")
        opener=zstd.open if p.suffix==".zst" else open
        offsets={0:0}
        old=new=0
        modified=False
        with opener(p,"rb") as src,opener(temp,"xb") as dst:
            for line in src:
                operation.check()
                old+=len(line)
                row=json.loads(line)
                data=row.get("payload")
                before=self.changed
                if isinstance(data,dict):
                    if row.get("type") in ("session_meta","turn_context","event_msg","response_item"):
                        self.fields(data)
                        self.fields(data.get("item"))
                    elif row.get("type")=="world_state":
                        state=data.get("state",{})
                        if isinstance(state,dict):
                            env=state.get("environments")
                            if isinstance(env,dict) and isinstance(env.get("environments"),dict):
                                self.fields(env["environments"].get("local"))
                if before!=self.changed:
                    modified=True
                    line=json.dumps(row,ensure_ascii=False,separators=(",",":")).encode()+b"\n"
                dst.write(line)
                new+=len(line)
                offsets[old]=new
        if modified:
            temp.replace(p)
            name=str(self.root/p.relative_to(stage)).casefold().removesuffix(".zst")
            key=self.sessions.get(name)
            if key and old!=new:
                self.adjust_offsets(stage,key,offsets)
        else:
            temp.unlink()

    def adjust_offsets(self,stage,key,offsets):
        for dbfile in stage.glob("thread_history_*.sqlite"):
            with closing(sqlite3.connect(dbfile)) as db:
                db.execute("pragma trusted_schema=off")
                db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,False)
                tables=schema(db)
                for table,fields in (("thread_turns",("rollout_byte_offset","rollout_end_byte_offset")),
                                     ("thread_history_projection_state",("next_rollout_byte_offset","items_revision_byte_offset"))):
                    cols=tables.get(table,set())
                    if "thread_id" not in cols:
                        continue
                    for field in set(fields)&cols:
                        def shift(n):
                            if n is not None and n not in offsets:
                                self.warnings.add("Не удалось проверить позицию сообщения — "+str(key))
                            return offsets.get(n,n)
                        db.create_function("shift_offset",1,shift)
                        db.execute(f'update "{table}" set "{field}"=shift_offset("{field}") where thread_id=?',(key,))
                db.commit()

    def remap(self,stage):
        for path in stage.glob("*.sqlite"):
            self.database(path)
        for folder in ("sessions","archived_sessions"):
            for p in (stage/folder).rglob("*.jsonl*"):
                self.session(p,stage)
        for dbfile in stage.glob("thread_history_*.sqlite"):
            with closing(sqlite3.connect(dbfile)) as db:
                db.execute("pragma trusted_schema=off")
                check(db)
