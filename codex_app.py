"""Close the desktop app and optionally stop only its verified process tree."""
import ctypes
import os
import time
from dataclasses import dataclass
from pathlib import Path

import psutil
import win32api
import win32con
import win32gui
import win32process
import operation


def packaged(path: Path) -> bool:
    return (path.parent.name.lower()=="app" and
            path.parent.parent.name.lower().startswith("openai.codex_") and
            path.parent.parent.parent.name.lower()=="windowsapps")


def processes():
    for proc in psutil.process_iter(["name"]):
        name=(proc.info["name"] or "").lower()
        if name in {"codex.exe","codex-desktop.exe","codex"}:
            yield proc
        elif name=="chatgpt.exe":
            try:
                if packaged(Path(proc.exe())):
                    yield proc
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                raise RuntimeError("Не удалось проверить процесс ChatGPT. Закройте его вручную.")


def stopped():
    if next(processes(),None) is not None:
        raise RuntimeError("Закройте Codex и его процессы перед установкой")


def launch_target(pid: int, path: Path) -> str:
    if not packaged(path):
        return str(path)
    handle=win32api.OpenProcess(0x1000,False,pid)
    length=ctypes.c_uint(256)
    value=ctypes.create_unicode_buffer(length.value)
    status=ctypes.windll.kernel32.GetApplicationUserModelId(
        ctypes.c_void_p(int(handle)),ctypes.byref(length),value)
    if status or not value.value.startswith("OpenAI.Codex_"):
        raise RuntimeError("Не удалось определить способ запуска Codex. Закройте приложение вручную.")
    return "shell:AppsFolder\\"+value.value


@dataclass
class Desktop:
    path: Path
    target: str
    windows: list

    def owned(self):
        parents={p.pid for _,p in self.windows if p.is_running()}
        result=[]
        for proc in processes():
            try:
                exe=Path(proc.exe())
                ancestry={p.pid for p in proc.parents()}
                if (proc.pid in parents or parents.intersection(ancestry)
                        or (packaged(self.path) and exe==self.path)):
                    proc.create_time()
                    result.append(proc)
            except psutil.NoSuchProcess:
                continue
        return result

    def close(self):
        for hwnd,proc in self.windows:
            if (proc.is_running() and win32gui.IsWindow(hwnd) and
                    win32process.GetWindowThreadProcessId(hwnd)[1]==proc.pid):
                win32gui.PostMessage(hwnd,win32con.WM_CLOSE,0,0)

    def running(self):
        for proc in processes():
            try:
                if Path(proc.exe())==self.path:
                    return True
            except psutil.NoSuchProcess:
                continue
        return False

    def reopen(self):
        if not self.running():
            os.startfile(self.target)


def desktop():
    apps={}
    for proc in processes():
        try:
            path=Path(proc.exe())
            if path.parent.name.lower()!="resources":
                apps[proc.pid]=(proc,path)
        except psutil.NoSuchProcess:
            continue
    windows=[]
    def visit(hwnd,_):
        pid=win32process.GetWindowThreadProcessId(hwnd)[1]
        if (pid in apps and win32gui.IsWindowVisible(hwnd)
                and not win32gui.GetWindow(hwnd,win32con.GW_OWNER)
                and win32gui.GetClassName(hwnd).startswith("Chrome_WidgetWin_")):
            windows.append((hwnd,apps[pid][0]))
        return True
    win32gui.EnumWindows(visit,None)
    paths={apps[proc.pid][1] for _,proc in windows}
    if not paths:
        for pid,(proc,path) in apps.items():
            if packaged(path):
                return Desktop(path,launch_target(pid,path),[])
    if len(paths)!=1:
        raise RuntimeError("Нет единственного приложения Codex с видимым окном. "
                           "Проверьте трей и терминалы. Закройте Codex вручную и повторите.")
    path=paths.pop()
    return Desktop(path,launch_target(windows[0][1].pid,path),windows)


class Session:
    def __init__(self):
        self.app=None

    def prepare(self,guard,confirm,stop,timeout=45,force_confirm=None):
        try:
            guard()
            return
        except RuntimeError:
            pass
        app=desktop()
        name="ChatGPT с Codex" if app.path.name.lower()=="chatgpt.exe" else "Codex"
        if not confirm(name) or stop.is_set():
            raise RuntimeError("Закрытие Codex отменено. Синхронизация остановлена.")
        self.app=app
        owned=app.owned() if force_confirm else []
        app.close()
        deadline=time.monotonic()+(min(timeout,10) if force_confirm else timeout)
        while True:
            try:
                guard()
                return
            except RuntimeError:
                if time.monotonic()>=deadline:
                    if stop.is_set():
                        raise operation.Cancelled()
                    alive=[p for p in owned if p.is_running()]
                    if alive and force_confirm:
                        if not force_confirm(len(alive)) or stop.is_set():
                            raise operation.Cancelled()
                        for proc in reversed(alive):
                            try:
                                if proc.is_running():
                                    proc.terminate()
                            except psutil.NoSuchProcess:
                                continue
                        force_confirm=None
                        deadline=time.monotonic()+8
                        continue
                    raise RuntimeError("Codex не завершил работу. Проверьте трей, открытые задачи "
                                       "и терминалы. Синхронизация остановлена.")
                # WM_CLOSE is asynchronous. Even on cancellation wait for the exit
                # before deciding whether an instance needs to be relaunched.
                time.sleep(.25)

    def finish(self):
        if self.app:
            app,self.app=self.app,None
            app.reopen()
