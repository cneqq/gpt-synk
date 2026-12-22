"""Plan attachment names before modifying incoming chat metadata."""
from pathlib import Path, PurePosixPath
from itertools import count

from snapshot import digest, inventory, plain, read_db, require


def plan(files: dict, current: dict) -> tuple[dict, dict]:
    """Return original -> new file to install, and original -> conflict name."""
    local={n.casefold():h for n,h in current.items() if n.startswith("attachments/")}
    incoming={n.casefold():h for n,h in files.items() if n.startswith("attachments/")}
    writes={}
    aliases={}
    for name,value in files.items():
        if not name.startswith("attachments/"):
            continue
        key=name.casefold()
        if key not in local:
            writes[name]=name
            continue
        if local[key]==value:
            continue
        path=PurePosixPath(name)
        for i in count():
            tag=f" ({value[:12]})" if not i else f" ({value[:12]}-{i})"
            suffix=path.suffix if len(path.suffix)<50 else ""
            stem=path.stem[:max(1,110-len(tag)-len(suffix))]
            candidate=str(path.with_name(stem+tag+suffix))
            target=candidate.casefold()
            if target in local:
                if local[target]!=value:
                    continue
            elif target in incoming:
                if incoming[target]!=value:
                    continue
            else:
                writes[name]=candidate
                incoming[target]=value
            aliases[name]=candidate
            break
    return writes,aliases


def prepare(stage: Path, root: Path, meta: dict, selected, mapper, only: bool) -> dict:
    files=meta["files"]
    names=[n for n in files if n.startswith("attachments/")]
    if not names:
        return {}
    if selected is not None and not only:
        state=next(n for n in files if n.startswith("state_"))
        with read_db(stage/state) as db:
            ids={r[0] for r in db.execute("select id from threads")}
        for name in names:
            owners={key for key in ids if key in name}
            if owners and not owners <= selected:
                del files[name]
    existing={}
    if root.exists():
        existing={n:digest(root/n) for n in inventory(root,archives=False) if n.startswith("attachments/")}
    writes,aliases=plan(files,existing)
    for original,target in aliases.items():
        mapper.attachment(original,target)
    for name in names:
        if name not in writes:
            files.pop(name,None)
    for original,target in writes.items():
        dest=root/target
        if dest.exists() or dest.is_symlink() or dest.is_junction():
            plain(dest)
            raise FileExistsError("Путь вложения занят. Повторите синхронизацию.")
        if target!=original:
            require(not (stage/target).exists(),"Имя копии вложения занято")
            (stage/original).rename(stage/target)
            files[target]=files.pop(original)
    return {old:new for old,new in aliases.items() if new in writes.values()}
