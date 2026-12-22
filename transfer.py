import json
import re
import os
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
import attachments
from profile_paths import Mapper
from codex_app import stopped
from snapshot import (inventory, scan, backup, read_db, require, sanitize, check,
                      schema, digest, allowed, plain, DATABASE, SETTINGS)


def export(root: Path, output: Path, device="local", *, previous=None, **options) -> dict:
    root=root.resolve()
    require(not output.resolve().is_relative_to(root), "Сохраните пакет вне Codex")
    before=inventory(root,**options)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage=Path(tmp)
        hidden=set()
        for name in before:
            if name.endswith(".sqlite"):
                backup(root/name,stage/name)
        states=list(stage.glob("state_*.sqlite"))
        require(len(states)==1,"Нужна одна распознанная база state")
        with read_db(states[0]) as db:
            require({"id","archived"}<=schema(db).get("threads",set()),"Неизвестная схема threads")
            if not options.get("archives"):
                hidden={r[0] for r in db.execute("select id from threads where archived!=0")}
        for name in before:
            dest=stage/name
            if name.endswith(".sqlite"):
                sanitize(dest,hidden)
                continue
            if any(i in name for i in hidden):
                continue
            dest.parent.mkdir(parents=True,exist_ok=True)
            with (root/name).open("rb") as src, dest.open("wb") as out:
                if name=="session_index.jsonl":
                    for line in src:
                        if json.loads(line).get("id") not in hidden:
                            out.write(line)
                else:
                    require(src.read(16)!=b"SQLite format 3\0","Вложенная база требует отдельного снимка")
                    src.seek(0)
                    shutil.copyfileobj(src,out)
        require(inventory(root,**options)==before,"Данные менялись. Закройте Codex и повторите")
        info=scan(stage,**options)
        info.pop("databases")
        info.update(version=1,device=device,source=str(root),source_home=str(Path.home()),options=options,
                    files={n:digest(stage/n) for n in before if (stage/n).is_file()})
        import versions
        info["versions"]=versions.signatures(stage,info["files"])
        if previous:
            info["previous"]={key:pair for key,pair in previous.items() if key in info["versions"]}
        package=stage/"package"
        with zipfile.ZipFile(package,"x") as z:
            for n in info["files"]:
                z.write(stage/n,n)
            z.writestr("manifest.json",json.dumps(info))
        with zipfile.ZipFile(package) as z:
            require(z.testzip() is None,"Ошибка проверки пакета")
        package.rename(output)
        return info


def manifest(z: zipfile.ZipFile) -> dict:
    require(z.getinfo("manifest.json").file_size<32_000_000,"Слишком большой манифест")
    m=json.loads(z.read("manifest.json"))
    names=m["files"]
    require(m["version"]==1 and len(z.namelist())==len(names)+1 and
            set(z.namelist())==set(names)|{"manifest.json"} and
            len(set(n.casefold() for n in names))==len(names),"Неверный манифест")
    require(sum(n.startswith("state_") and bool(DATABASE.fullmatch(n)) for n in names)==1,
            "Нет единственной базы state")
    for n in names:
        require(allowed(n) and "\\" not in n and all(
            part not in {"",".",".."} and not os.path.isreserved(part) and
            not part.endswith((".", " ")) and ":" not in part and "~" not in part
            for part in n.split("/")), "Недопустимый путь в пакете")
        item=z.getinfo(n)
        require(item.compress_type==zipfile.ZIP_STORED and item.file_size==item.compress_size,
                "Недопустимое сжатие")
    return m


def preview(path: Path) -> dict:
    with zipfile.ZipFile(path) as z:
        return manifest(z)


def install(package: Path, root: Path, mappings: dict, expected: dict, guard=stopped, *,
            selected=None, confirm_paths=None, copies=None, attachments_only=False) -> Path:
    guard()
    require(root.is_absolute() and root.parent.is_dir() and root.parent!=root,"Проверьте папку назначения")
    if root.exists():
        plain(root)
        require(root.is_dir() and (not any(root.iterdir()) or any(root.glob("state_*.sqlite"))),
                "Выберите пустую папку или профиль Codex")
    require(all(Path(p).is_dir() for p in mappings.values()),"Папка проекта не существует")
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        stage=Path(tmp)
        with zipfile.ZipFile(package) as z:
            m=manifest(z)
            require(m==expected,"Пакет изменился после просмотра")
            require(sum(i.file_size for i in z.infolist())<shutil.disk_usage(stage).free,"Недостаточно места")
            for n,h in m["files"].items():
                p=stage/n
                p.parent.mkdir(parents=True,exist_ok=True)
                with z.open(n) as src,p.open("xb") as dst:
                    shutil.copyfileobj(src,dst)
                require(digest(p)==h,"Не совпадает SHA-256")
                if n.endswith(".sqlite"):
                    with read_db(p) as db:
                        check(db)
        mapper=Mapper(m,root,mappings)
        guard()
        if not attachments_only:
            for p in root.glob("*.sqlite"):
                if DATABASE.fullmatch(p.name):
                    require(p.name in m["files"],"Несовместимый набор версий баз")
        for n in m["files"]:
            p=root/n
            for parent in [p,*p.parents]:
                if parent==root:
                    break
                if parent.exists() or parent.is_symlink() or parent.is_junction():
                    plain(parent)
            if not attachments_only and n.endswith(".sqlite") and p.exists():
                with read_db(p) as db,read_db(stage/n) as incoming:
                    require(schema(db)==schema(incoming),"Схемы баз различаются")
        conflicts=attachments.prepare(stage,root,m,selected,mapper,attachments_only)
        if attachments_only:
            m["files"]={n:h for n,h in m["files"].items() if n.startswith("attachments/")}
        else:
            mapper.remap(stage)
        if selected is not None and not attachments_only:
            from selection import merge
            m["files"]=merge(stage,root,m["files"],selected)
        names=[n+s for n in m["files"] for s in
               (("", "-wal","-shm","-journal") if n.endswith(".sqlite") else ("",))]
        warnings=mapper.verify(stage,m["files"])
        if warnings and confirm_paths is not None:
            require(confirm_paths(warnings),"Перенос отменён. Файлы профиля не изменены.")
        verified={n:digest(stage/n) for n in m["files"]}
        guard()
        root.mkdir(exist_ok=True)
        folder=root.parent/"CodexTransfer-Backups"
        folder.mkdir(exist_ok=True)
        plain(folder)
        for pending in folder.glob("*/restore.json"):
            if json.loads(pending.read_bytes())["root"]==str(root):
                raise RuntimeError(f"Незавершённый импорт. Сначала восстановите копию {pending.parent}")
        save=folder/uuid.uuid4().hex
        save.mkdir()
        original=[]
        for n in names:
            p=root/n
            if n not in m["files"] and p.exists():
                require(any((root/key).exists() and n.startswith(key+"-") for key in m["files"]),
                        "Обнаружен журнал без базы")
            if p.exists():
                plain(p)
                require(not n.startswith("attachments/"),"Вложение изменилось. Повторите синхронизацию.")
                dest=save/n
                dest.parent.mkdir(parents=True,exist_ok=True)
                if n.endswith(".sqlite"):
                    backup(p,dest)
                elif n in m["files"]:
                    shutil.copy2(p,dest)
                    require(digest(dest)==digest(p),"Ошибка резервной копии")
                if n in m["files"]:
                    original.append(n)
        journal=save/"restore.json"
        journal.write_text(json.dumps(dict(root=str(root),original=original,files=names,
            attachment_copies=conflicts,hashes={n:digest(save/n) for n in original})),encoding="utf8")
        guard()
        try:
            for n in names:
                if n not in m["files"]:
                    (root/n).unlink(missing_ok=True)
            for n in m["files"]:
                p=root/n
                p.parent.mkdir(parents=True,exist_ok=True)
                (stage/n).replace(p)
            for n,expected_hash in verified.items():
                require(digest(root/n)==expected_hash,"Файл изменился после установки. Выполняется откат.")
                if n.endswith(".sqlite"):
                    with read_db(root/n) as db:
                        check(db)
            journal.rename(save/"complete.json")
        except Exception:
            restore(journal,guard)
            raise
        if copies is not None:
            copies.update(conflicts)
        return save


def restore(journal: Path,guard=stopped) -> None:
    guard()
    data=json.loads(journal.read_text(encoding="utf8"))
    root=Path(data["root"])
    require(root.is_absolute() and journal.parent.parent==root.parent/"CodexTransfer-Backups",
            "Неверное расположение копии")
    plain(root)
    for n in data["files"]:
        base=re.sub(r"(?<=\.sqlite)-(wal|shm|journal)$","",n)
        require(allowed(base) and "\\" not in n and all(
            part not in {"",".",".."} and not os.path.isreserved(part) for part in n.split("/")),
            "Неверный путь восстановления")
        for p in (root/n,journal.parent/n):
            require(p.resolve().is_relative_to(root.resolve() if p==root/n else journal.parent.resolve()),
                    "Путь вне профиля")
        if n in data["original"]:
            require(digest(journal.parent/n)==data["hashes"][n],"Копия повреждена")
    # Keep a snapshot of later edits when the user rolls back a completed import.
    rescue=journal.parent/("before-restore-"+uuid.uuid4().hex)
    for n in data["files"] if journal.name=="complete.json" else []:
        p=root/n
        if p.exists() and allowed(n):
            plain(p)
            (rescue/n).parent.mkdir(parents=True,exist_ok=True)
            if n.endswith(".sqlite"):
                backup(p,rescue/n)
            else:
                shutil.copy2(p,rescue/n)
    guard()
    for n in data["files"]:
        if n in data["original"]:
            (root/n).parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(journal.parent/n,root/n)
        else:
            (root/n).unlink(missing_ok=True)
    journal.rename(journal.with_name("recovered.json"))
