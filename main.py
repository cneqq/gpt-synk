import json
import os
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from PySide6.QtCore import QObject, QSettings, QTimer, Signal, Qt, QLockFile
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow,
    QMessageBox, QProgressBar, QPushButton, QSpinBox, QStackedWidget,
    QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget)
import network
import snapshot
import transfer
from history import History, fingerprints

HOME=Path(os.environ["LOCALAPPDATA"])/"CodexTransfer"


def size(n):
    return f"{n/1048576:.1f} МБ"


def button(text, action):
    b=QPushButton(text)
    b.clicked.connect(lambda: action())
    return b


def row(*items):
    layout=QHBoxLayout()
    for item in items:
        layout.addWidget(item)
    return layout


def ask(parent,title,text):
    box=QMessageBox(parent)
    box.setTextFormat(Qt.PlainText)
    box.setWindowTitle(title)
    box.setText(text)
    yes=box.addButton("Продолжить",QMessageBox.AcceptRole)
    no=box.addButton("Отмена",QMessageBox.RejectRole)
    box.setDefaultButton(no)
    box.exec()
    return box.clickedButton()==yes


class Bridge(QObject):
    done=Signal(object,object)
    alert=Signal(str)
    progress=Signal(int,str)
    question=Signal(object)


class Paths(QDialog):
    def __init__(self,parent,roots):
        super().__init__(parent)
        self.setWindowTitle("Папки проектов")
        self.resize(850,490)
        layout=QVBoxLayout(self)
        layout.addWidget(QLabel("Выберите существующие папки. Пустое поле оставит исходный путь."))
        table=QTableWidget(len(roots),3)
        table.setHorizontalHeaderLabels(["На отправителе","На этом компьютере",""])
        table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(1,QHeaderView.Stretch)
        self.fields={}
        for i,old in enumerate(roots):
            src=Path(old.removeprefix("\\\\?\\"))
            guess=parent.history.mapping(old)
            if not guess and len(src.parts)>3 and src.parts[1].lower()=="users":
                proposed=Path.home().joinpath(*src.parts[3:])
                if proposed.is_dir():
                    guess=str(proposed)
            field=QLineEdit(guess)
            self.fields[old]=field
            item=QTableWidgetItem(old)
            item.setFlags(Qt.ItemIsEnabled)
            table.setItem(i,0,item)
            table.setCellWidget(i,1,field)
            table.setCellWidget(i,2,button("Обзор",lambda f=field: self.pick(f)))
        layout.addWidget(table)
        layout.addLayout(row(button("Отмена",self.reject),button("Применить",self.accept)))

    def pick(self,field):
        value=QFileDialog.getExistingDirectory(self,"Папка проекта")
        if value:
            field.setText(value)


class Window(QMainWindow):
    def __init__(self,home=HOME):
        super().__init__()
        self.setWindowTitle("Codex Transfer   ·   0.1.0")
        self.resize(1010,690)
        self.history=History(home)
        self.cfg=QSettings(str(home/"preferences.ini"),QSettings.IniFormat)
        self.bus=Bridge()
        self.bus.done.connect(self.finish)
        self.bus.alert.connect(self.error)
        self.bus.progress.connect(self.report)
        self.bus.question.connect(self.answer)
        self.busy=False
        self.stop=threading.Event()
        self.pause=threading.Event()
        body=QWidget()
        self.setCentralWidget(body)
        layout=QVBoxLayout(body)
        main=QHBoxLayout()
        self.menu=QListWidget()
        self.menu.setFixedWidth(205)
        self.stack=QStackedWidget()
        self.menu.currentRowChanged.connect(self.stack.setCurrentIndex)
        main.addWidget(self.menu)
        main.addWidget(self.stack,1)
        layout.addLayout(main,1)
        self.status=QLabel("Готово")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.bar=QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.pauseBtn=button("Пауза",self.toggle)
        self.cancel=button("Остановить",self.stop.set)
        self.pauseBtn.hide()
        self.cancel.hide()
        layout.addLayout(row(self.status,self.pauseBtn,self.cancel))
        layout.addWidget(self.bar)

        page=self.page("Главная")
        self.facts=QTextBrowser()
        page.addWidget(self.facts)
        page.addLayout(row(button("Обновить",self.refresh),button("Создать пакет",self.save),
                           button("Открыть пакет",self.open_package)))
        page=self.page("Перенос")
        page.addWidget(QLabel("На старом компьютере"))
        page.addWidget(button("Подготовить снимок и отправить",self.share))
        page.addSpacing(24)
        page.addWidget(QLabel("На новом компьютере"))
        self.ip=QLineEdit()
        self.ip.setPlaceholderText("Локальный IPv4")
        self.code=QLineEdit()
        self.code.setPlaceholderText("Одноразовый код")
        page.addLayout(row(self.ip,button("Найти устройства",self.search)))
        page.addWidget(self.code)
        page.addWidget(button("Получить и проверить",self.pull))
        page.addStretch()
        page=self.page("Синхронизация")
        self.log=QTextBrowser()
        page.addWidget(QLabel(f"{socket.gethostname()}   ·   {self.history.id[:10]}"))
        page.addWidget(self.log)
        page.addLayout(row(button("Предложить снимок",self.share),button("Синхронизировать",self.pull),
                           button("Разобрать пакет",self.open_package)))
        page.addWidget(button("Открыть полученные пакеты",lambda: os.startfile(home)))
        page.addWidget(button("Восстановить резервную копию",self.recover))
        page=self.page("Настройки")
        self.path=QLineEdit(self.cfg.value("root",str(snapshot.DEFAULT)))
        page.addLayout(row(self.path,button("Выбрать папку",self.choose)))
        self.options={}
        for key,label,default in [("attachments","Файлы вложений",True),
                                  ("archives","Архивные чаты",False),
                                  ("settings","Все настройки из глобальной базы SQLite",False)]:
            cb=QCheckBox(label)
            cb.setChecked(self.cfg.value(key,default,type=bool))
            self.options[key]=cb
            page.addWidget(cb)
        info=QLabel("Всегда включены история, сессии, проекты и цели. Исключены логи, кэш, "
                    "ключи авторизации, конфигурация команд и рабочие деревья. "
                    "Передавайте пакеты только между своими ПК.")
        info.setWordWrap(True)
        page.addWidget(info)
        form=QFormLayout()
        self.port=QSpinBox()
        self.port.setRange(1024,65535)
        self.port.setValue(self.cfg.value("port",network.PORT,type=int))
        form.addRow("Порт TLS и поиска",self.port)
        self.interval=QSpinBox()
        self.interval.setRange(0,1440)
        self.interval.setSpecialValueText("Выключено")
        self.interval.setValue(self.cfg.value("interval",0,type=int))
        form.addRow("Предлагать снимок каждые N минут",self.interval)
        page.addLayout(form)
        page.addWidget(QLabel("Подключение и установка всегда требуют подтверждения."))
        page.addWidget(button("Сохранить и проверить",self.configure))
        page.addStretch()
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.schedule)
        self.menu.setCurrentRow(0)
        self.configure()

    def page(self,title):
        self.menu.addItem(title)
        widget=QWidget()
        self.stack.addWidget(widget)
        layout=QVBoxLayout(widget)
        layout.setContentsMargins(26,12,16,12)
        layout.setSpacing(14)
        label=QLabel(title)
        label.setObjectName("title")
        layout.addWidget(label)
        return layout

    def choose(self):
        value=QFileDialog.getExistingDirectory(self,"Профиль Codex")
        if value:
            self.path.setText(value)

    def configure(self):
        if not self.path.text().strip() or not Path(self.path.text()).is_absolute():
            self.error("Укажите полный путь")
            return
        self.root=Path(self.path.text())
        self.opts={k:v.isChecked() for k,v in self.options.items()}
        self.number=self.port.value()
        for k,v in dict(self.opts,root=str(self.root),port=self.number,interval=self.interval.value()).items():
            self.cfg.setValue(k,v)
        self.timer.stop()
        if self.interval.value():
            self.timer.start(self.interval.value()*60000)
        self.menu.setCurrentRow(0)
        self.refresh()

    def schedule(self):
        if not self.busy and not QApplication.activeModalWidget() and self.root.is_dir():
            self.share()

    def refresh(self):
        self.recent()
        self.facts.setPlainText(f"Codex не обнаружен или недоступен\n{self.root}")
        if self.root.is_dir():
            self.run("Анализ профиля",lambda:snapshot.scan(self.root,**self.opts),self.show_scan)

    def show_scan(self,d):
        self.facts.setPlainText(f"Codex обнаружен\n{self.root}\n\nЧаты     {d['chats']}      "
            f"Проекты     {d['projects']}      Вложения     {d['attachments']}\n"
            f"Объём до фильтрации     {size(d['size'])}\n\nБазы SQLite\n"+
            "\n".join(f"{n}     ·     таблиц {len(t)}" for n,t in d["databases"].items()))

    def recent(self):
        lines=[]
        for version,at,peer,kind,path,conflicts in self.history.recent(self.root):
            lines.append(f"№{version}    {at}    {kind}    {peer[:10]}\n{path}")
            lines.extend("Конфликт   "+n for n in json.loads(conflicts))
        self.log.setPlainText("\n".join(lines) or "Ещё нет синхронизаций. Введите адрес и код на вкладке «Перенос».")

    def run(self,label,task,callback,net=False,receiver=False):
        if self.busy:
            return
        self.busy=True
        self.stack.setEnabled(False)
        self.stop.clear()
        self.pause.clear()
        self.pauseBtn.setText("Пауза")
        self.pauseBtn.setVisible(receiver)
        self.cancel.setVisible(net)
        self.report(-1,label)
        self.start=None
        def worker():
            try:
                value=task()
            except Exception as exc:
                self.bus.alert.emit(str(exc) or type(exc).__name__)
            else:
                self.bus.done.emit(callback,value)
        threading.Thread(target=worker,daemon=True).start()

    def reset(self):
        self.busy=False
        self.stack.setEnabled(True)
        self.pauseBtn.hide()
        self.cancel.hide()
        self.report(100,"Готово")

    def finish(self,callback,result):
        self.reset()
        try:
            callback(result)
        except Exception as exc:
            self.error(str(exc))

    def error(self,message):
        self.reset()
        self.report(0,"Операция остановлена")
        QMessageBox.warning(self,"Codex Transfer",message)

    def report(self,percent,text):
        self.bar.setRange(0,0 if percent<0 else 100)
        self.bar.setValue(max(0,percent))
        self.status.setText(text)

    def progress(self,n,total):
        now=time.monotonic()
        if self.start is None:
            self.start=self.last=now
        if n!=total and now-self.last<.15:
            return
        self.last=now
        rate=n/max(.01,now-self.start)
        self.bus.progress.emit(int(n*100/total),f"{size(n)} из {size(total)}    {size(rate)}/с    "
                               f"осталось {int((total-n)/rate)} с")

    def toggle(self):
        if self.pause.is_set():
            self.pause.clear()
            self.pauseBtn.setText("Пауза")
        else:
            self.pause.set()
            self.pauseBtn.setText("Продолжить")

    def confirm(self,host,name,n,key):
        event=threading.Event()
        answer=[]
        self.bus.question.emit((event,answer,f"{name} ({host})\nОбъём {size(n)}\n"
                                f"Сверьте на обоих ПК номер {key}. Он совпадает?"))
        event.wait()
        return answer[0]

    def answer(self,args):
        event,result,text=args
        result.append(ask(self,"Подтверждение устройства",text))
        event.set()

    def save(self):
        path=QFileDialog.getSaveFileName(self,"Новый пакет","","Codex Transfer (*.ctx)")[0]
        if path:
            self.run("Создание снимка",lambda:transfer.export(self.root,Path(path),self.history.id,**self.opts),
                     lambda m:self.report(100,f"Сохранено   {size(m['size'])}   {path}"))

    def open_package(self):
        path=QFileDialog.getOpenFileName(self,"Открыть пакет",str(self.history.home),"Codex Transfer (*.ctx)")[0]
        if path:
            self.review(Path(path))

    def recover(self):
        folder=self.root.parent/"CodexTransfer-Backups"
        journals=sorted([*folder.glob("*/restore.json"),*folder.glob("*/complete.json")],
                        key=lambda p:p.stat().st_mtime,reverse=True)
        choices={}
        for path in journals:
            if json.loads(path.read_bytes())["root"]==str(self.root):
                stamp=time.strftime("%d.%m.%Y %H:%M:%S",time.localtime(path.stat().st_mtime))
                label="Прервано" if path.name=="restore.json" else "Завершено"
                choices[f"{stamp}   {label}   {path.parent.name[:8]}"]=path
        if not choices:
            self.report(0,"Нет копий для выбранного профиля")
            return
        value,ok=QInputDialog.getItem(self,"Восстановление","Состояние до импорта",list(choices),0,False)
        if ok and ask(self,"Откат",f"Вернуть файлы к состоянию до импорта в {self.root}? "
                       "Для прерванного импорта незавершённые изменения будут отменены."):
            self.run("Восстановление",lambda:transfer.restore(choices[value]),lambda _:self.refresh())

    def search(self):
        def found(peers):
            if not peers:
                self.report(0,"Устройств не найдено. Введите IP вручную.")
                return
            choice,ok=QInputDialog.getItem(self,"Локальная сеть","Отправитель",
                                            [f"{ip}   {name}" for ip,name in peers.items()],0,False)
            if ok:
                self.ip.setText(choice.split()[0])
        self.run("Поиск устройств",lambda:network.discover(self.number),found)

    def share(self):
        def work():
            path=self.history.home/(uuid.uuid4().hex+".ctx")
            meta=transfer.export(self.root,path,self.history.id,**self.opts)
            def ready(code):
                addresses=", ".join(str(a.ip) for a in network.interfaces() if not a.ip.is_loopback)
                self.bus.progress.emit(-1,f"{addresses}   ·   {size(meta['size'])}   ·   Код   {code}")
            try:
                network.serve(path,ready,self.confirm,self.stop,self.progress,self.number)
            finally:
                path.unlink(missing_ok=True)
        self.run("Подготовка снимка",work,lambda _:self.report(100,"Пакет передан"),True)

    def pull(self):
        host=self.ip.text().strip()
        code=self.code.text().strip()
        if not host or not code:
            self.menu.setCurrentRow(1)
            self.report(0,"Введите IP и одноразовый код отправителя")
            return
        path=self.history.home/(uuid.uuid4().hex+".ctx")
        def work():
            try:
                network.download(host,code,path,self.confirm,self.stop,self.pause,self.progress,self.number)
            finally:
                path.with_suffix(".partial").unlink(missing_ok=True)
        self.run("Соединение",work,lambda _:self.review(path),True,True)

    def review(self,path):
        def show(result):
            meta,current=result
            delta,conflicts=self.history.compare(self.root,meta,current)
            self.history.record(self.root,meta,path,"Получено",current,conflicts)
            self.recent()
            self.menu.setCurrentRow(2)
            if not delta:
                self.report(100,"У отправителя нет изменений. Локальная версия сохранена.")
                return
            prompt=(f"Чатов {meta['chats']}   ·   Вложений {meta['attachments']}   ·   {size(meta['size'])}\n"
                    f"Изменений {len(delta)}   ·   Возможных конфликтов {len(conflicts)}\n"
                    +"\n".join(conflicts[:6])+f"\n\nУстановить весь снимок в {self.root}?\n"
                    "Совпадающие файлы и базы будут заменены с резервной копией. "
                    "Чтобы оставить локальную версию, нажмите «Отмена». Пакет сохранится отдельно.")
            if not ask(self,"Сравнение версий",prompt):
                return
            mappings={}
            if meta["roots"]:
                dlg=Paths(self,meta["roots"])
                if not dlg.exec():
                    return
                mappings={old:f.text() for old,f in dlg.fields.items() if f.text()}
            def apply():
                transfer.stopped()
                snapshot.require(fingerprints(self.root)==current,"Профиль изменился. Откройте пакет заново")
                save=transfer.install(path,self.root,mappings,meta)
                return save,fingerprints(self.root)
            def complete(result):
                save,after=result
                self.history.db.executemany("insert or replace into paths values(?,?)",mappings.items())
                self.history.record(self.root,meta,save,"Импорт",after,[])
                self.recent()
                self.report(100,f"Установлено. Копия   {save}")
            self.run("Проверка, резервирование и установка",apply,complete)
        self.run("Сравнение снимков",lambda:(transfer.preview(path),fingerprints(self.root)),show)

    def closeEvent(self,event):
        if self.busy:
            event.ignore()
            self.status.setText("Дождитесь завершения операции или остановите передачу")
        else:
            self.history.db.close()
            event.accept()


STYLE="""
QWidget {background:#12161e;color:#e8edf5;font:11pt 'Segoe UI'}
QMainWindow > QWidget {padding:16px}
QLabel#title {font:600 23pt 'Segoe UI';padding:12px 0}
QListWidget,QTextBrowser,QLineEdit,QSpinBox,QTableWidget {background:#1b222e;border:1px solid #303a4b;border-radius:10px;padding:12px}
QListWidget::item {padding:14px;border-radius:7px}
QListWidget::item:selected {background:#233e51;color:#8ce4df}
QPushButton {background:#26384a;color:#c5f6ef;border:1px solid #365669;border-radius:8px;padding:10px}
QPushButton:hover {background:#35556b}
QPushButton:disabled {color:#738496}
QProgressBar {background:#202b39;border:0}
QProgressBar::chunk {background:#65d5c1}
"""

if __name__=="__main__":
    app=QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    HOME.mkdir(parents=True,exist_ok=True)
    lock=QLockFile(str(HOME/"app.lock"))
    if not lock.tryLock(0):
        QMessageBox.warning(None,"Codex Transfer","Приложение уже открыто")
        sys.exit(1)
    window=Window()
    window.show()
    sys.exit(app.exec())
