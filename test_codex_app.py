import os
import socket
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import codex_app
import devices


class Lifecycle(unittest.TestCase):
    def test_closed_and_declined(self):
        session=codex_app.Session()
        confirm=Mock(return_value=False)
        with patch.object(codex_app,"desktop") as find:
            session.prepare(lambda:None,confirm,threading.Event())
            session.finish()
            find.assert_not_called()
            confirm.assert_not_called()
            find.return_value.path=Path("Codex.exe")
            with self.assertRaises(RuntimeError):
                session.prepare(Mock(side_effect=RuntimeError),confirm,threading.Event())
            session.finish()
            find.return_value.close.assert_not_called()
            find.return_value.reopen.assert_not_called()

    def test_timeout_and_no_duplicate(self):
        app=codex_app.Desktop(Path("Codex.exe"),"Codex.exe",[])
        session=codex_app.Session()
        with patch.object(codex_app,"desktop",return_value=app),patch.object(app,"running",return_value=True), \
                patch.object(os,"startfile") as launch:
            with self.assertRaisesRegex(RuntimeError,"не завершил"):
                session.prepare(Mock(side_effect=RuntimeError),lambda _:True,threading.Event(),timeout=0)
            session.finish()
            launch.assert_not_called()

    def test_window_targets(self):
        self.assertTrue(codex_app.packaged(Path("C:/Program Files/WindowsApps/OpenAI.Codex_123/app/ChatGPT.exe")))
        self.assertFalse(codex_app.packaged(Path("C:/Other/ChatGPT.exe")))
        proc=Mock(pid=8)
        app=codex_app.Desktop(Path("Codex.exe"),"Codex.exe",[(11,proc),(12,proc)])
        with patch.object(codex_app.win32gui,"IsWindow",return_value=True), \
                patch.object(codex_app.win32process,"GetWindowThreadProcessId",side_effect=[(1,8),(2,9)]), \
                patch.object(codex_app.win32gui,"PostMessage") as post:
            app.close()
            post.assert_called_once_with(11,codex_app.win32con.WM_CLOSE,0,0)

    def test_paired_sync_lifecycle(self):
        import main
        import transfer
        os.environ["QT_QPA_PLATFORM"]="offscreen"
        app=main.QApplication.instance() or main.QApplication([])
        with TemporaryDirectory() as temp:
            home=Path(temp)
            def window(name):
                folder=home/name
                folder.mkdir()
                root=folder/"profile"
                root.mkdir()
                cfg=main.QSettings(str(folder/"preferences.ini"),main.QSettings.IniFormat)
                cfg.setValue("root",str(root))
                cfg.sync()
                return main.Window(folder)

            sender,receiver=window("sender"),window("receiver")
            def wait(predicate):
                end=time.monotonic()+10
                while not predicate() and time.monotonic()<end:
                    app.processEvents()
                    time.sleep(.01)
                self.assertTrue(predicate())
            wait(lambda:not sender.busy and not receiver.busy)
            with closing(sqlite3.connect(sender.root/"state_5.sqlite")) as db:
                db.executescript("create table threads(id text,archived int);insert into threads values('chat',0);")
            left,right=devices.credentials(),devices.credentials()
            for data,other,win,peer in ((left,right,sender,receiver),(right,left,receiver,sender)):
                data.update(host="127.0.0.1",root=str(win.root),
                            peer=dict(name="PC",cert=other["cert"],device=peer.history.id))
            with socket.socket() as test:
                test.bind(("127.0.0.1",0))
                receiver.pair_port=sender.pair_port=test.getsockname()[1]
            devices.store(sender.trust,left)
            receiver.peer=right
            opened=[]
            prompts=[]
            def desktop():
                fake=Mock(path=Path("ChatGPT.exe"))
                fake.close.side_effect=lambda:opened.append("closed")
                fake.reopen.side_effect=lambda:opened.append("opened")
                return fake
            def ask(parent,title,text):
                prompts.append((parent,title))
                if title=="Сравнение версий":
                    self.assertEqual(opened,["closed","closed"])
                return True
            original=transfer.install
            def isolated(*args,**kwargs):
                return original(*args,guard=lambda:None,**kwargs)
            with patch.object(main,"ask",side_effect=ask),patch.object(codex_app,"desktop",side_effect=desktop), \
                    patch.object(main.QMessageBox,"warning") as errors,patch.object(transfer,"install",isolated), \
                    patch.object(transfer,"stopped",side_effect=[RuntimeError(),None,RuntimeError(),None,None,None]):
                sender.listen()
                def listening():
                    try:
                        with socket.create_connection(("127.0.0.1",sender.pair_port),.1):
                            return True
                    except OSError:
                        return False
                wait(listening)
                try:
                    receiver.sync.click()
                    wait(lambda:not receiver.busy and not sender.sender_active)
                    errors.assert_not_called()
                    self.assertEqual(prompts[:2],[(receiver,"Закрытие Codex"),(sender,"Закрытие Codex")])
                    self.assertEqual(opened,["closed","closed","opened","opened"])
                    self.assertTrue((receiver.root/"state_5.sqlite").exists())
                    opened.clear()
                    errors.reset_mock()
                    transfer.stopped.side_effect=[RuntimeError(),None,RuntimeError()]
                    main.ask.side_effect=lambda win,*_:win==receiver
                    receiver.sync.click()
                    wait(lambda:not receiver.busy and not sender.sender_active)
                    self.assertEqual(opened,["closed","opened"])
                    errors.assert_called_once()
                finally:
                    sender.close()
                    receiver.close()
                    time.sleep(1)
