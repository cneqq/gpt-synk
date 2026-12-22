"""Per-worker cancellation, including rollback-safe sections."""
from contextlib import contextmanager
import threading

VERSION="0.3.1"
worker=threading.local()


class Cancelled(RuntimeError):
    def __init__(self):
        super().__init__("Операция отменена")


@contextmanager
def scope(stop=None, report=None):
    old=getattr(worker,"state",(None,None))
    worker.state=stop,report
    try:
        yield
    finally:
        worker.state=old


def check(message=None):
    stop,report=getattr(worker,"state",(None,None))
    if stop and stop.is_set():
        raise Cancelled()
    if message and report:
        report(message)


def copy(src,dst):
    while block:=src.read(1024*1024):
        check()
        dst.write(block)


def write_file(archive,path,name):
    with path.open("rb") as src,archive.open(name,"w",force_zip64=True) as dst:
        copy(src,dst)
