import json
import os
from html import escape
import sys
import threading
import time
import uuid
from pathlib import Path
from PySide6.QtCore import QObject, QSettings, QTimer, Signal, Qt, QLockFile
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow,
    QMessageBox, QProgressBar, QPushButton, QSpinBox, QStackedWidget,
    QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget)
import network
import operation
import projects
import attachments
import devices
import codex_app
import versions
import snapshot
import transfer
from selection import choices
from profile_paths import Mapper, local_path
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


def ask(parent,title,text,details=None):
    box=QMessageBox(parent)
    box.setTextFormat(Qt.PlainText)
    box.setWindowTitle(title)
    box.setText(text)
    if details:
        box.setDetailedText(details)
    closing=title=="Закрытие Codex"
    yes=box.addButton("Закрыть и продолжить" if closing else "Продолжить",QMessageBox.AcceptRole)
    no=box.addButton("Отмена",QMessageBox.RejectRole)
    box.setDefaultButton(no)
    if closing:
        timeout=QTimer(box)
        timeout.setSingleShot(True)
        timeout.timeout.connect(box.reject)
        timeout.start(175000)
    box.exec()
    return box.clickedButton()==yes


class Bridge(QObject):
    done=Signal(object,object)
    alert=Signal(str)
    progress=Signal(int,str)
    question=Signal(object)
    service=Signal(str)
    incoming=Signal(object)
    released=Signal()
    restart_error=Signal(str)


class Paths(QDialog):
    def __init__(self,parent,roots):
        super().__init__(parent)
        self.setWindowTitle("Папки проектов")
        self.resize(850,490)
        layout=QVBoxLayout(self)
        text=QLabel("Эти папки не найдены. Укажите, где лежат проекты на этом ПК, или оставьте поле пустым. "
                    "История сохранится, но проект может не открыться.")
        text.setWordWrap(True)
        layout.addWidget(text)
        table=QTableWidget(len(roots),3)
        table.setHorizontalHeaderLabels(["На отправителе","На этом компьютере",""])
        table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(1,QHeaderView.Stretch)
        self.fields={}
        for i,(old,guess) in enumerate(roots.items()):
            field=QLineEdit()
            field.setPlaceholderText(guess)
            field.setToolTip(guess)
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


class ChatChoices(QDialog):
    def __init__(self,parent,items):
        super().__init__(parent)
        self.setWindowTitle("Версии чатов")
        self.resize(820,550)
        layout=QVBoxLayout(self)
        layout.addWidget(QLabel("Пропустить — оставить местный чат. Обновить — взять версию с другого ПК."))
        layout.addWidget(QLabel("Прежняя версия сохранится в резервной копии. Новые чаты выбраны автоматически."))
        search=QLineEdit()
        search.setPlaceholderText("Поиск по названию или идентификатору")
        layout.addWidget(search)
        self.items=[tuple(r) if len(r)==4 else (*r,versions.UNKNOWN if r[2] else versions.NEW) for r in items]
        count=sum(r[3]==versions.CONFLICT for r in self.items)
        if count:
            warning=QLabel("Конфликт — чат изменён на обоих ПК. Выберите версию." if count==1 else
                           f"Конфликтов — {count}. Эти чаты изменены на обоих ПК. Выберите версию для каждого.")
            warning.setStyleSheet("color:#ffc079;font-weight:600")
            layout.insertWidget(0,warning)
        self.fields={}
        table=QTableWidget(len(items),3)
        table.setHorizontalHeaderLabels(["Чат","Состояние","Действие"])
        table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        table.setColumnWidth(1,205)
        table.setColumnWidth(2,155)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        for i,(key,title,exists,status) in enumerate(self.items):
            item=QTableWidgetItem(f"{title}   ·   {key[:8]}")
            item.setToolTip(key)
            table.setItem(i,0,item)
            state=QTableWidgetItem(status)
            if status==versions.CONFLICT:
                from PySide6.QtGui import QColor
                state.setForeground(QColor("#ffc079"))
                state.setToolTip("Чат изменён на обоих ПК после синхронизации")
            table.setItem(i,1,state)
            field=QComboBox()
            field.addItems(["Пропустить","Обновить"])
            field.setCurrentIndex(int(status in (versions.NEW,versions.REMOTE)))
            self.fields[key]=field
            table.setCellWidget(i,2,field)
        def filter_rows(text):
            for i,(key,title,_,_) in enumerate(self.items):
                table.setRowHidden(i,text.casefold() not in (title+" "+key).casefold())
        search.textChanged.connect(filter_rows)
        layout.addWidget(table)
        def choose_all(index):
            for field in self.fields.values():
                field.setCurrentIndex(index)
        layout.addLayout(row(button("Пропустить все",lambda:choose_all(0)),
                             button("Обновить все",lambda:choose_all(1)),
                             button("Отмена",self.reject),button("Далее",self.accept)))

    def selected(self):
        return {key for key,field in self.fields.items() if field.currentIndex()==1}


class Window(QMainWindow):
    def __init__(self,home=HOME):
        super().__init__()
        self.setWindowTitle("Codex Transfer   ·   "+operation.VERSION)
        self.resize(960,655)
        self.history=History(home)
        self.trust=home/"device.dpapi"
        self.peer=None
        self.service_stop=None
        self.profile_lock=threading.Lock()
        self.cfg=QSettings(str(home/"preferences.ini"),QSettings.IniFormat)
        self.bus=Bridge()
        self.bus.done.connect(self.finish)
        self.bus.alert.connect(self.error)
        self.bus.progress.connect(self.report)
        self.bus.question.connect(self.answer)
        self.bus.incoming.connect(self.reserve_sender)
        self.bus.released.connect(self.release_sender)
        self.bus.restart_error.connect(lambda text:QMessageBox.warning(self,"Запуск Codex",text))
        self.receiver=None
        self.sender_active=False
        self.busy=False
        self.stop=threading.Event()
        self.pause=threading.Event()
        body=QWidget()
        self.setCentralWidget(body)
        layout=QVBoxLayout(body)
        main=QHBoxLayout()
        self.menu=QListWidget()
        self.menu.setFixedWidth(196)
        self.stack=QStackedWidget()
        self.menu.currentRowChanged.connect(self.stack.setCurrentIndex)
        main.addWidget(self.menu)
        main.addWidget(self.stack,1)
        layout.addLayout(main,1)
        self.status=QLabel("Готово")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.bar=QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.pauseBtn=button("Пауза",self.toggle)
        self.cancel=button("Отмена",self.cancel_operation)
        self.incoming_stop=None
        self.stage=""
        self.poll=QTimer(self)
        self.poll.timeout.connect(self.dismiss_cancelled)
        self.poll.start(200)
        self.pauseBtn.hide()
        self.cancel.hide()
        layout.addLayout(row(self.status,self.pauseBtn,self.cancel))
        layout.addWidget(self.bar)

        page=self.page("Главная")
        self.facts=QTextBrowser()
        self.facts.setFixedHeight(208)
        page.addWidget(self.facts)
        page.addSpacing(15)
        self.link=QLabel()
        self.link.setTextFormat(Qt.PlainText)
        self.link.setWordWrap(True)
        page.addWidget(self.link)
        self.bus.service.connect(self.link.setText)
        self.old=button("Это старое устройство",lambda:self.pair(True))
        self.new=button("Это новое устройство",lambda:self.pair(False))
        self.sync=button("Синхронизировать на этот ПК",self.synchronize)
        self.forget=button("Удалить сопряжение",self.unpair)
        self.sync.setObjectName("primary")
        page.addLayout(row(self.old,self.new,self.sync))
        page.addStretch()
        page=self.page("Разовый перенос")
        page.addWidget(QLabel("Как перенести историю без сопряжения?"))
        self.method=QComboBox()
        self.method.addItems(["Сохранить в файл","Открыть файл","Отправить по коду","Получить по коду"])
        page.addWidget(self.method)
        self.connection=QWidget()
        connection=QVBoxLayout(self.connection)
        connection.setContentsMargins(0,0,0,0)
        self.ip=QLineEdit()
        self.ip.setPlaceholderText("Локальный IPv4")
        self.code=QLineEdit()
        self.code.setPlaceholderText("Одноразовый код")
        connection.addLayout(row(self.ip,button("Найти ПК",self.search)))
        connection.addWidget(self.code)
        page.addWidget(self.connection)
        actions=(self.save,self.open_package,self.share,self.pull)
        self.execute=button("Сохранить",lambda:actions[self.method.currentIndex()]())
        self.execute.setObjectName("primary")
        def mode(index):
            self.connection.setVisible(index==3)
            self.execute.setText(("Сохранить","Выбрать файл","Создать код","Получить")[index])
        self.method.currentIndexChanged.connect(mode)
        mode(0)
        page.addWidget(self.execute)
        page.addStretch()
        page=self.page("История")
        self.log=QTextBrowser()
        page.addWidget(self.log)
        self.repair_button=button("Вернуть названия проектов из последнего пакета",self.repair_projects)
        page.addWidget(self.repair_button)
        page.addLayout(row(button("Полученные файлы",lambda: os.startfile(home)),
                           button("Восстановить копию",self.recover)))
        page=self.page("Настройки")
        page.setSpacing(8)
        self.path=QLineEdit(self.cfg.value("root",str(snapshot.DEFAULT)))
        page.addLayout(row(self.path,button("Выбрать папку",self.choose)))
        self.options={}
        for key,label,default in [("attachments","Файлы вложений",True),
                                  ("archives","Архивные чаты",False),
                                  ("settings","Общие настройки Codex",False)]:
            cb=QCheckBox(label)
            cb.setChecked(self.cfg.value(key,default,type=bool))
            self.options[key]=cb
            page.addWidget(cb)
        self.period=QComboBox()
        self.period.addItems(["Все чаты","Активны за последние","Неактивны дольше"])
        self.days=QSpinBox()
        self.days.setRange(1,3650)
        self.days.setSuffix(" дн.")
        days=self.cfg.value("days",0,type=int)
        self.days.setValue(abs(days) or 5)
        self.period.setCurrentIndex(1 if days>0 else 2 if days<0 else 0)
        self.days.setEnabled(bool(days))
        self.period.currentIndexChanged.connect(lambda i:self.days.setEnabled(bool(i)))
        page.addLayout(row(self.period,self.days))
        info=QLabel("Названия проектов переносятся вместе с чатами. Папки с кодом перенесите отдельно.")
        info.setWordWrap(True)
        page.addWidget(info)
        self.advanced=QCheckBox("Показать дополнительные настройки")
        page.addWidget(self.advanced)
        details=QWidget()
        form=QFormLayout(details)
        self.port=QSpinBox()
        self.port.setRange(1024,65535)
        self.port.setValue(self.cfg.value("port",network.PORT,type=int))
        form.addRow("Порт TLS и поиска",self.port)
        self.interval=QSpinBox()
        self.interval.setRange(0,1440)
        self.interval.setSpecialValueText("Выключено")
        self.interval.setValue(self.cfg.value("interval",0,type=int))
        form.addRow("Предлагать снимок каждые N минут",self.interval)
        form.addRow(row(self.forget,button("Проверить базы",self.details)))
        details.setStyleSheet("QPushButton,QSpinBox {padding:5px}")
        details.setMinimumHeight(145)
        page.addWidget(details)
        details.hide()
        self.advanced.toggled.connect(details.setVisible)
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
        target=Path(self.path.text())
        if self.peer and target!=self.root:
            if not ask(self,"Смена профиля","При смене профиля будет удалено сопряжение. Продолжить?"):
                return
            self.service_stop.set()
            self.trust.unlink(missing_ok=True)
        self.root=target
        self.opts={k:v.isChecked() for k,v in self.options.items()}
        self.opts["days"]=(0,1,-1)[self.period.currentIndex()]*self.days.value()
        self.number=self.port.value()
        self.pair_port=self.number+1 if self.number<65535 else 65534
        for k,v in dict(self.opts,root=str(self.root),port=self.number,interval=self.interval.value()).items():
            self.cfg.setValue(k,v)
        self.timer.stop()
        if self.interval.value():
            self.timer.start(self.interval.value()*60000)
        self.menu.setCurrentRow(0)
        self.listen()
        self.refresh()

    def reserve_sender(self,request):
        stop,event,result=request
        if not (stop.is_set() or self.busy or self.receiver or self.sender_active or QApplication.activeModalWidget()):
            self.sender_active=True
            self.incoming_stop=stop
            self.cancel.show()
            self.start=None
            self.stack.setEnabled(False)
            self.report(-1,"Сопряжённый ПК запрашивает синхронизацию")
            result.append(True)
        event.set()

    def release_sender(self):
        cancelled=self.incoming_stop and self.incoming_stop.is_set()
        self.incoming_stop=None
        self.cancel.hide()
        self.sender_active=False
        self.stack.setEnabled(True)
        self.report(0 if cancelled else 100,"Синхронизация отменена" if cancelled else "Сеанс синхронизации завершён")

    def cancel_operation(self):
        (self.incoming_stop or self.stop).set()
        self.report(-1,"Отмена операции. Дождитесь завершения безопасного отката")

    def dismiss_cancelled(self):
        if (self.busy or self.receiver or self.sender_active) and (self.incoming_stop or self.stop).is_set():
            dialog=QApplication.activeModalWidget()
            if isinstance(dialog,QDialog) and dialog.parentWidget() is self:
                dialog.reject()

    def phase(self,text):
        self.stage=text
        self.bus.progress.emit(-1,text)

    def check_version(self,version):
        if version==operation.VERSION:
            return
        event=threading.Event()
        answer=[]
        other=str(version)[:24] if version else "старая версия без номера"
        self.bus.question.emit((event,answer,
            f"На этом ПК версия {operation.VERSION}, на другом — {other}. "
            "Фильтр чатов, отмена и передача проектов могут работать не полностью. "
            "Рекомендуем обновить оба ПК. Продолжить?","Разные версии"))
        event.wait()
        if not answer[0]:
            raise operation.Cancelled()

    def confirm_close(self,name,peer,stop):
        event=threading.Event()
        answer=[]
        text=(f"Синхронизация с {peer}. Закрыть {name} на этом ПК?\n\n"
              "Закроются все окна приложения. Сохраните изменения и дождитесь завершения задач. "
              "После синхронизации или отмены приложение откроется снова.")
        self.bus.question.emit((event,answer,text,"Закрытие Codex"))
        if not event.wait(180) or stop.is_set() or not answer[0]:
            return False
        self.bus.progress.emit(-1,"Ожидание выхода из Codex. Если он остался в трее, выберите «Выход».")
        return True

    def confirm_force(self,count):
        event=threading.Event()
        answer=[]
        self.bus.question.emit((event,answer,
            f"Codex не вышел. Осталось процессов приложения — {count}. "
            "Принудительное завершение может прервать задачи и потерять несохранённые данные. "
            "Завершить эти процессы и продолжить?","Принудительное завершение Codex"))
        event.wait()
        return answer[0]

    def reopen(self,session):
        try:
            session.finish()
        except Exception:
            self.bus.restart_error.emit("Не удалось открыть Codex. Запустите его вручную.")

    def finish_receiver(self):
        if self.receiver:
            session,finished=self.receiver
            self.receiver=None
            finished.set()
            if session.app:
                try:
                    folder=self.root.parent/"CodexTransfer-Backups"
                    if any(json.loads(p.read_bytes())["root"]==str(self.root)
                           for p in folder.glob("*/restore.json")):
                        raise RuntimeError
                except Exception:
                    self.bus.restart_error.emit("Не удалось подтвердить завершение импорта. "
                                                "Перед запуском Codex проверьте восстановление профиля.")
                    return
                self.reopen(session)

    def listen(self):
        if self.service_stop:
            self.service_stop.set()
        try:
            self.peer=devices.load(self.trust)
            if self.peer and self.peer.get("root")!=str(self.root):
                self.peer=None
        except Exception:
            self.peer=None
            self.link.setText("Сопряжение недоступно. Выполните его заново.")
        for b in (self.old,self.new):
            b.setVisible(not self.peer)
        for b in (self.sync,self.forget):
            b.setVisible(bool(self.peer))
        if not self.peer:
            self.link.setText("Подключите оба компьютера к одной сети. Начните со старого ПК, затем выберите новый."
                              if not self.trust.exists() else "Сопряжение недоступно. Выполните его заново.")
            return
        data=self.peer
        root,opts,port=self.root,self.opts,self.pair_port
        stop=self.service_stop=threading.Event()
        name=data["peer"]["name"]
        self.sync.setText("Синхронизировать на этот ПК" if any(root.glob("state_*.sqlite"))
                          else "Перенести данные на этот ПК")
        home,device=self.history.home,self.history.id
        self.link.setText(f"Сопряжено с {name}  ·  Приём запросов")
        sender=None
        request_stop=None
        request_days=0
        def begin(cancel,hello):
            nonlocal request_stop,request_days
            request_stop=cancel
            request_days=hello.get("days",0)
            snapshot.require(type(request_days)==int and abs(request_days)<=3650,"Неверный период")
            if opts["days"] and request_days and opts["days"]!=request_days:
                raise ValueError("Разные фильтры активности. Выберите один период на обоих ПК или отключите фильтр на одном.")
            if hello.get("version")!=operation.VERSION:
                self.check_version(hello.get("version"))
        def prepare(path):
            nonlocal sender
            event=threading.Event()
            accepted=[]
            self.bus.incoming.emit((request_stop,event,accepted))
            event.wait()
            if not accepted:
                raise RuntimeError("На компьютере выполняется другая операция. Повторите позже.")
            sender=codex_app.Session()
            if not self.profile_lock.acquire(False):
                raise RuntimeError("Идёт установка данных. Повторите позже.")
            try:
                operation.check("Проверка и закрытие Codex")
                sender.prepare(transfer.stopped,lambda app:self.confirm_close(app,name,request_stop),request_stop,
                               force_confirm=self.confirm_force)
                snapshot.require(not stop.is_set(),"Синхронизация отменена")
                self.bus.service.emit(f"Синхронизация с {name}")
                previous=versions.baseline(home,root,data["peer"]["device"])
                transfer.export(root,path,device,previous=previous,**dict(opts,days=request_days or opts["days"]))
                transfer.stopped()
                self.bus.progress.emit(-1,"Снимок готов. Ожидание завершения синхронизации на другом ПК")
            finally:
                self.profile_lock.release()
        def release():
            nonlocal sender
            if sender is not None:
                self.reopen(sender)
                sender=None
                self.bus.released.emit()
                if not stop.is_set():
                    self.bus.service.emit(f"Сопряжено с {name}  ·  Приём запросов")
        def serve():
            path=home/(uuid.uuid4().hex+".outgoing")
            try:
                ctx=devices.context(data,True)
                for retry in range(5):
                    try:
                        network.serve(path,lambda _:None,None,stop,self.progress,port,
                                      trusted=ctx,prepare=prepare,release=release,begin=begin,status=self.phase)
                        break
                    except OSError:
                        if retry==4 or stop.wait(.4):
                            raise
            except Exception:
                if self.service_stop is stop:
                    self.bus.service.emit("Не удалось запустить приём запросов. Проверьте порт и перезапустите приложение.")
            finally:
                path.unlink(missing_ok=True)
        threading.Thread(target=serve,daemon=True).start()

    def unpair(self):
        if ask(self,"Удалить сопряжение","Отключить доступ этого ПК к снимкам и удалить ключ сопряжения?"):
            self.service_stop.set()
            self.trust.unlink(missing_ok=True)
            self.listen()

    def pair(self,server):
        port=self.pair_port
        def found(peers):
            choices=[f"{ip}   {name}" for ip,name in peers.items()]
            if len(choices)==1:
                connect(choices[0].split()[0])
                return
            host,ok=QInputDialog.getItem(self,"Старое устройство","Выберите устройство или введите IPv4",
                                         choices,0,True)
            if ok and host.strip():
                connect(host.split()[0])
        def confirm(host,name,key):
            event=threading.Event()
            result=[]
            self.bus.question.emit((event,result,f"{name}  ·  {host}\nНомер сопряжения   {key}\n\n"
                "Сверьте номер на обоих ПК. После подтверждения каждый из них сможет запрашивать "
                "историю другого, пока приложение открыто. Разрешить доступ?"))
            event.wait()
            return result[0] and not self.stop.is_set()
        def ready():
            ips=", ".join(str(a.ip) for a in network.interfaces() if not a.ip.is_loopback)
            self.bus.progress.emit(-1,f"На втором ПК нажмите «Это новое устройство»   ·   {ips}")
        def paired(data):
            data["role"]="old" if server else "new"
            data["root"]=str(self.root)
            devices.store(self.trust,data)
            self.listen()
            self.report(100,"Сопряжение сохранено. Запустите синхронизацию на принимающем ПК.")
        def connect(host):
            self.run("Сопряжение",lambda:devices.pair(server,host,port,self.history.id,confirm,
                                                     self.stop,ready),paired,True)
        if server:
            connect("")
        else:
            self.run("Поиск старого ПК в локальной сети",lambda:network.discover(port),found)

    def synchronize(self):
        if self.busy or self.sender_active or self.receiver:
            return
        if not self.peer:
            self.menu.setCurrentRow(0)
            self.report(0,"Сначала выберите роль на обоих компьютерах")
            return
        path=self.history.home/(uuid.uuid4().hex+".ctx")
        data=self.peer
        session=codex_app.Session()
        finished=threading.Event()
        self.receiver=(session,finished)
        self.stop=threading.Event()
        def work():
            ctx=devices.context(data,False)
            host=devices.locate(data,self.pair_port,ctx,self.check_version)
            session.prepare(transfer.stopped,lambda app:self.confirm_close(app,data["peer"]["name"],self.stop),self.stop,
                            force_confirm=self.confirm_force)
            snapshot.require(not self.stop.is_set(),"Синхронизация отменена")
            self.phase("Проверьте запрос на другом ПК. Ожидание снимка")
            try:
                network.download(host,"",path,None,self.stop,self.pause,self.progress,
                                 self.pair_port,trusted=ctx,finished=finished,status=self.phase,
                                 stage=lambda:self.stage,days=self.opts["days"])
                snapshot.require(transfer.preview(path)["device"]==data["peer"]["device"],
                                 "Идентификатор устройства изменился")
            finally:
                path.with_suffix(".partial").unlink(missing_ok=True)
            return host
        def received(host):
            data["host"]=host
            devices.store(self.trust,data)
            self.review(path,True)
        self.run("Поиск сопряжённого ПК",work,received,True,True)

    def schedule(self):
        if not self.busy and not self.sender_active and not self.receiver and not QApplication.activeModalWidget() and self.root.is_dir():
            self.share()

    def refresh(self):
        self.recent()
        self.facts.setPlainText(f"Codex не обнаружен или недоступен\n{self.root}")
        if self.root.is_dir():
            self.run("Анализ профиля",lambda:snapshot.scan(self.root,**self.opts),self.show_scan)

    def show_scan(self,d):
        total=f"{d['size']/1073741824:.1f} ГБ" if d["size"]>=1073741824 else size(d["size"])
        stats=[("Чаты",d["chats"]),("Проекты",d["projects"]),("Вложения",d["attachments"]),("Объём",total)]
        cells="".join(f'<td width="25%"><span style="white-space:pre;color:#afbfce">{label}     </span>'
                      f'<b>{value}</b></td>' for label,value in stats)
        days=self.opts["days"]
        period=(f" · активны за {days} дн." if days>0 else f" · неактивны более {-days} дн." if days else "")
        self.facts.setHtml(f'<p style="color:#8ce4df;font-size:15pt"><b>Codex на этом ПК{period}</b></p>'
                           f'<p>{escape(str(self.root))}</p><br><table width="100%"><tr>{cells}</tr></table>')

    def details(self):
        def show(data):
            self.show_scan(data)
            QMessageBox.information(self,"Базы Codex","\n".join(
                f"{n}     ·     таблиц {len(t)}" for n,t in data["databases"].items()) or "Базы не найдены")
        self.run("Проверка структуры баз",lambda:snapshot.scan(self.root,**self.opts),show)

    def recent(self):
        self.repair_button.setVisible(any(self.history.home.glob("*.ctx")))
        lines=[]
        for version,at,peer,kind,path,conflicts in self.history.recent(self.root):
            lines.append(f"{at}    {kind}\n{path}")
            lines.extend("Конфликт   "+n for n in json.loads(conflicts))
        self.log.setPlainText("\n".join(lines) or "Здесь появится история переносов и резервных копий.")

    def run(self,label,task,callback,net=False,receiver=False):
        if self.busy:
            return
        self.busy=True
        self.stack.setEnabled(False)
        if not self.receiver:
            self.stop=threading.Event()
        self.stage=label
        self.pause.clear()
        self.pauseBtn.setText("Пауза")
        self.pauseBtn.setVisible(receiver)
        self.cancel.setVisible(label not in ("Восстановление","Обновление данных"))
        self.report(-1,label)
        self.start=None
        def worker():
            try:
                with operation.scope(self.stop,self.phase):
                    operation.check()
                    value=task()
            except Exception as exc:
                self.bus.alert.emit("Операция отменена" if self.stop.is_set() else str(exc) or type(exc).__name__)
            else:
                self.bus.done.emit(callback,value)
        threading.Thread(target=worker,daemon=True).start()

    def reset(self):
        self.busy=False
        self.stack.setEnabled(True)
        if self.peer:
            self.link.setText(f"Сопряжено с {self.peer['peer']['name']}  ·  Приём запросов")
        self.pauseBtn.hide()
        self.cancel.hide()
        self.report(100,"Готово")

    def finish(self,callback,result):
        self.reset()
        try:
            callback(result)
        except Exception as exc:
            self.error(str(exc))
        finally:
            if not self.busy:
                self.finish_receiver()

    def error(self,message):
        self.reset()
        self.finish_receiver()
        if message=="Операция отменена":
            self.report(0,message)
            return
        self.report(0,"Операция остановлена")
        QMessageBox.warning(self,"Codex Transfer",message)

    def report(self,percent,text):
        self.bar.setRange(0,0 if percent<0 else 100)
        self.bar.setValue(max(0,percent))
        self.status.setText(text)

    def progress(self,n,total):
        self.stage="Передача данных"
        now=time.monotonic()
        if self.start is None:
            self.start=self.last=now
        if n!=total and now-self.last<.15:
            return
        self.last=now
        rate=n/max(.01,now-self.start)
        self.bus.progress.emit(int(n*100/total),f"Передача  ·  {size(n)} из {size(total)}    {size(rate)}/с    "
                               f"осталось {int((total-n)/rate)} с")

    def toggle(self):
        if self.pause.is_set():
            self.pause.clear()
            self.pauseBtn.setText("Пауза")
        else:
            self.pause.set()
            self.pauseBtn.setText("Продолжить")
            self.report(self.bar.value(),"Передача приостановлена")

    def confirm(self,host,name,n,key):
        event=threading.Event()
        answer=[]
        self.bus.question.emit((event,answer,f"{name} ({host})\nОбъём {size(n)}\n"
                                f"Сверьте на обоих ПК номер {key}. Он совпадает?"))
        event.wait()
        return answer[0]

    def answer(self,args):
        event,result,text,*title=args
        result.append(ask(self,title[0] if title else "Подтверждение устройства",text,*title[1:]))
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

    def repair_projects(self):
        packages=list(self.history.home.glob("*.ctx"))
        if not packages:
            self.report(0,"Нет сохранённых пакетов")
            return
        path=max(packages,key=lambda p:p.stat().st_mtime)
        stamp=time.strftime("%d.%m.%Y %H:%M",time.localtime(path.stat().st_mtime))
        if not ask(self,"Названия проектов",f"Восстановить проекты из пакета от {stamp}? "
                   "Будут обновлены названия, пути и связи чатов с проектами. Переписка останется прежней."):
            return
        session=codex_app.Session()
        self.receiver=(session,threading.Event())
        self.stop=threading.Event()
        saved=dict(self.history.db.execute("select old,new from paths"))
        def work():
            meta=transfer.preview(path)
            session.prepare(transfer.stopped,lambda app:self.confirm_close(app,"локальным пакетом",self.stop),
                            self.stop,force_confirm=self.confirm_force)
            mappings={k:v for k,v in saved.items() if k in meta["roots"] and local_path(v) and Path(v).is_dir()}
            with self.profile_lock:
                save=transfer.install(path,self.root,mappings,meta,projects_only=True,selected=set())
            return meta,save
        def complete(result):
            meta,save=result
            self.history.record(self.root,meta,save,"Восстановление проектов",{},[])
            self.recent()
            self.report(100,"Названия проектов восстановлены. Переписка сохранена.")
        self.run("Восстановление названий проектов",work,complete)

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
            def rollback():
                with self.profile_lock:
                    transfer.restore(choices[value])
            self.run("Восстановление",rollback,lambda _:self.refresh())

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
                network.serve(path,ready,self.confirm,self.stop,self.progress,self.number,
                              version_check=self.check_version,status=self.phase)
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
                network.download(host,code,path,self.confirm,self.stop,self.pause,self.progress,self.number,
                                 version_check=self.check_version,status=self.phase)
            finally:
                path.with_suffix(".partial").unlink(missing_ok=True)
        self.run("Соединение",work,lambda _:self.review(path),True,True)

    def review(self,path,trusted=False):
        def show(result):
            meta,current,items,previous,repair=result
            self.stage="Выбор чатов и подтверждение переноса"
            delta,conflicts=self.history.compare(self.root,meta,current)
            if items is not None:
                conflicts=[title for _,title,_,status in items if status==versions.CONFLICT]
            self.history.record(self.root,meta,path,"Получено",current,conflicts)
            self.recent()
            has_profile=any(n.startswith("state_") for n in current)
            only=items==[] or (items is None and has_profile and not meta["chats"])
            pending=attachments.plan(meta["files"],current)[0] if only else {}
            if only and not pending and not repair:
                self.report(100,"Чаты совпадают. Изменений нет.")
                return
            if items is None and has_profile and not only:
                self.report(0,"Нет чатов для сравнения или не совпадает версия базы. Профиль не изменён.")
                return
            if not delta and not items and not pending and not repair:
                self.report(100,"У отправителя нет изменений. Локальная версия сохранена.")
                return
            selected=set() if only else None
            copies={}
            saved=dict(self.history.db.execute("select old,new from paths"))
            mapper=Mapper(meta,self.root)
            mappings={}
            missing={}
            for old in (() if only and not repair else meta["roots"]):
                proposed=mapper.translate(old)
                chosen=saved.get(old) or proposed
                if saved.get(old) and (not local_path(chosen) or not Path(chosen).is_dir()):
                    chosen=proposed
                if local_path(chosen) and Path(chosen).is_dir():
                    mappings[old]=chosen
                else:
                    missing[old]=proposed
            automatic=(trusted and previous and items and
                       all(r[3] in (versions.NEW,versions.REMOTE) for r in items) and
                       not missing)
            if items:
                if automatic:
                    selected={r[0] for r in items}
                else:
                    dialog=ChatChoices(self,items)
                    if not dialog.exec():
                        return
                    selected=dialog.selected()
                if not selected and not repair:
                    self.report(100,"Все чаты пропущены. Профиль не изменён.")
                    return
                if not selected:
                    only=True
            prompt=(f"Чатов {meta['chats']}   ·   Вложений {meta['attachments']}   ·   {size(meta['size'])}\n"
                    f"Изменений {len(delta)}   ·   Возможных конфликтов {len(conflicts)}\n"
                    +"\n".join(conflicts[:6])+f"\n\nУстановить весь снимок в {self.root}?\n"
                    "Совпадающие файлы и базы будут заменены с резервной копией. "
                    "Чтобы оставить локальную версию, нажмите «Отмена». Пакет сохранится отдельно.")
            if only:
                automatic=trusted and bool(previous) and not repair
                prompt=("Обновить список и названия проектов без замены переписки?" if repair else
                        f"Чаты совпадают. Сохранить вложения ({len(pending)})? "
                        "Если содержимое отличается, обе версии останутся на этом ПК.")
            elif selected is not None:
                prompt=(f"Обновить чатов — {len(selected)}. Пропустить — {len(items)-len(selected)}.\n"
                        f"Профиль {self.root}\nСуществующие версии выбранных чатов будут заменены "
                        "после резервного копирования. Общие настройки останутся местными.")
            if repair and not only:
                automatic=False
                prompt+="\nНазвания проектов будут обновлены по данным отправителя."
            if not automatic and not ask(self,"Сравнение версий",prompt):
                return
            if missing:
                dlg=Paths(self,missing)
                if not dlg.exec():
                    return
                mappings.update({old:f.text().strip() for old,f in dlg.fields.items() if f.text().strip()})
            def confirm_paths(warnings):
                event=threading.Event()
                answer=[]
                text=(f"Не удалось проверить некоторые пути ({len(warnings)}). "
                      "Часть проектов или вложений может не открыться.\n\n"+"\n".join(warnings[:6]))
                if len(warnings)>6:
                    text+=f"\nИ ещё {len(warnings)-6}"
                self.bus.question.emit((event,answer,text+"\n\nПродолжить перенос?","Проверка путей",
                                        "\n".join(warnings) if len(warnings)>6 else None))
                event.wait()
                return answer[0]
            def apply():
                with self.profile_lock:
                    transfer.stopped()
                    snapshot.require(fingerprints(self.root)==current,"Профиль изменился. Откройте пакет заново")
                    save=transfer.install(path,self.root,mappings,meta,selected=selected,confirm_paths=confirm_paths,
                                          copies=copies,attachments_only=only and not repair,projects_only=only and repair,
                                          include_files=bool(pending))
                    with operation.scope():
                        after=fingerprints(self.root)
                        local=versions.signatures(self.root,after)
                    updates={k:(local[k],v) for k,v in meta.get("versions",{}).items()
                             if k in local and (selected is None or k in selected)}
                    versions.baseline(self.history.home,self.root,meta["device"],updates)
                    return save,after
            def complete(result):
                save,after=result
                self.sync.setText("Синхронизировать на этот ПК")
                self.history.db.executemany("insert or replace into paths values(?,?)",
                    [(old,mappings.get(old,"")) for old in meta["roots"] if not only or repair])
                kind="Импорт" if selected is None else f"Обновлено чатов — {len(selected)}"
                if only:
                    kind="Обновление проектов" if repair else "Перенос вложений"
                if copies:
                    kind+=f" · Сохранены обе версии вложений — {len(copies)}"
                self.history.record(self.root,meta,save,kind,after,list(copies.values()))
                self.recent()
                self.menu.setCurrentRow(0)
                def refreshed(data):
                    self.show_scan(data)
                    if copies:
                        self.report(100,f"Сохранены обе версии вложений — {len(copies)}. "
                                    "Проверьте ссылки в чатах. Имена копий есть в разделе «История».")
                    else:
                        self.report(100,"Перенос завершён. Резервная копия доступна в разделе «История».")
                self.run("Обновление данных",lambda:snapshot.scan(self.root,**self.opts),refreshed)
            self.run("Проверка, резервирование и установка",apply,complete)
        def compare():
            meta=transfer.preview(path)
            current=fingerprints(self.root)
            legacy=[]
            rows=choices(path,self.root,meta,legacy)
            catalog=meta.get("projects_data",legacy)
            if meta.get("options",{}).get("days"):
                catalog=[p for p in catalog if p["threads"]]
            repair=projects.pending(self.root,dict(meta,projects_data=catalog),Mapper(meta,self.root,saved_paths))
            previous=versions.baseline(self.history.home,self.root,meta["device"])
            if not rows:
                return meta,current,None,previous,repair
            here=versions.signatures(self.root,current)
            items=versions.compare(rows,here,meta,previous)
            equal={k:(v,v) for k,v in here.items() if meta.get("versions",{}).get(k)==v}
            versions.baseline(self.history.home,self.root,meta["device"],equal)
            return meta,current,items,previous,repair
        saved_paths={old:new for old,new in self.history.db.execute("select old,new from paths")
                     if local_path(new) and Path(new).is_dir()}
        self.run("Сравнение снимков",compare,show)

    def closeEvent(self,event):
        if self.busy or self.sender_active or self.receiver:
            event.ignore()
            self.status.setText("Дождитесь завершения операции или остановите передачу")
        else:
            if self.service_stop:
                self.service_stop.set()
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
QPushButton#primary {background:#25665f;border-color:#388a81;color:#ffffff}
QPushButton#primary:hover {background:#317b73}
QComboBox {background:#1b222e;border:1px solid #365669;border-radius:6px;padding:4px 8px}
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
