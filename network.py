import datetime as dt
from contextlib import ExitStack, contextmanager
import select
import operation
from operation import VERSION
import hashlib
import ipaddress as ip
import json
import secrets
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
import psutil
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from snapshot import digest, require

PORT=42861
BLOCK=1024*1024
PROBE=b"CodexTransfer/1"
LAN=[ip.ip_network(n) for n in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16","127.0.0.0/8")]


def interfaces():
    for addresses in psutil.net_if_addrs().values():
        for a in addresses:
            if a.family==socket.AF_INET and a.netmask and any(ip.ip_address(a.address) in n for n in LAN):
                yield ip.ip_interface(a.address+"/"+a.netmask)


def local(host: str) -> bool:
    addr=ip.IPv4Address(host)
    return any(addr in n for n in LAN) and any(addr in a.network for a in interfaces())


def discover(port=PORT):
    result={}
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
        sock.settimeout(.3)
        for a in interfaces():
            try:
                sock.sendto(PROBE,(str(a.network.broadcast_address),port))
            except OSError:
                pass
        end=time.monotonic()+2
        while time.monotonic()<end:
            try:
                msg,(host,p)=sock.recvfrom(128)
                if local(host) and p==port and msg.startswith(PROBE):
                    result[host]=msg[len(PROBE):].decode(errors="replace")
            except TimeoutError:
                continue
    return result


def advertise(port,stop):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.bind(("",port))
        sock.settimeout(.4)
        while not stop.is_set():
            try:
                msg,peer=sock.recvfrom(64)
                if msg==PROBE and local(peer[0]):
                    sock.sendto(PROBE+socket.gethostname().encode(),peer)
            except OSError:
                continue


def identity():
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    key=ec.generate_private_key(ec.SECP256R1())
    name=x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,"Codex Transfer")])
    now=dt.datetime.now(dt.timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-dt.timedelta(minutes=1)).not_valid_after(now+dt.timedelta(days=1))
          .sign(key,hashes.SHA256()))
    with tempfile.TemporaryDirectory() as tmp:
        password=secrets.token_bytes(32).hex().encode()
        pem=Path(tmp)/"tls.pem"
        pem.write_bytes(key.private_bytes(ser.Encoding.PEM,ser.PrivateFormat.PKCS8,
                        ser.BestAvailableEncryption(password))+cert.public_bytes(ser.Encoding.PEM))
        ctx.load_cert_chain(pem,password=password)
    return ctx,cert.fingerprint(hashes.SHA256()).hex()


def send(sock, data):
    sock.sendall(json.dumps(data).encode()+b"\n")


def receive(stream):
    line=stream.readline(4096)
    if not line.endswith(b"\n"):
        raise ConnectionError("Соединение прервано")
    return json.loads(line)


def pairing(sock):
    return hashlib.sha256(sock.get_channel_binding()).hexdigest()[:10]


@contextmanager
def watch(sock,stop,preparing=None):
    done=threading.Event()
    def monitor():
        while not done.wait(.15):
            try:
                if preparing and preparing.is_set() and select.select([sock],[],[],0)[0]:
                    stop.set()
                if stop.is_set():
                    sock.shutdown(socket.SHUT_RDWR)
                    return
            except (OSError,ValueError):
                return
    thread=threading.Thread(target=monitor,daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(1)


def serve(path: Path, ready, confirm, stop: threading.Event, progress, port=PORT, *, trusted=None, prepare=None, release=None,
          begin=None,status=None,version_check=None):
    ctx,pin=(trusted,"") if trusted else identity()
    if not trusted:
        size=path.stat().st_size
        sha=digest(path)
    token=secrets.token_hex(32)
    paired=False
    with socket.socket() as listener:
        listener.bind(("",port))
        listener.listen(3)
        listener.settimeout(.5)
        udp=threading.Thread(target=advertise,args=(port,stop),daemon=True)
        udp.start()
        try:
            ready(pin[:12])
            while not stop.is_set():
                try:
                    raw,(host,_)=listener.accept()
                except TimeoutError:
                    continue
                cancel=None
                try:
                    with raw, ExitStack() as session:
                        if not local(host):
                            continue
                        raw.settimeout(8)
                        with ctx.wrap_socket(raw,server_side=True) as sock, sock.makefile("rb") as stream:
                            hello=receive(stream)
                            if trusted and hello.get("probe"):
                                if hello.get("version"):
                                    send(sock,{"version":VERSION})
                                continue
                            modern=hello.get("version")==VERSION
                            cancel=threading.Event() if trusted else stop
                            preparing=threading.Event()
                            session.enter_context(watch(sock,cancel,preparing))
                            def report(message):
                                if status:
                                    status(message)
                                if modern and preparing.is_set():
                                    send(sock,{"stage":message})
                            if trusted and not hello.get("token"):
                                if stop.is_set():
                                    break
                                paired=False
                                token=secrets.token_hex(32)
                                path.unlink(missing_ok=True)
                                try:
                                    if release:
                                        session.callback(release)
                                    preparing.set()
                                    if begin:
                                        begin(cancel,hello)
                                    with operation.scope(cancel,report):
                                        prepare(path)
                                        operation.check("Проверка контрольной суммы")
                                        size=path.stat().st_size
                                        sha=digest(path)
                                    preparing.clear()
                                except Exception as exc:
                                    send(sock,{"error":str(exc) if isinstance(exc,(ValueError,RuntimeError))
                                               else "Не удалось создать снимок на другом ПК"})
                                    continue
                                if stop.is_set():
                                    break
                            elif trusted and not paired:
                                send(sock,{"error":"Передача завершена или отменена"})
                                continue
                            elif not trusted and not paired and version_check:
                                version_check(hello.get("version"))
                            if paired and not secrets.compare_digest(hello.get("token",""),token):
                                continue
                            sock.settimeout(180)
                            send(sock,dict(name=socket.gethostname(),size=size,sha=sha,version=VERSION))
                            if not paired:
                                if not trusted and not confirm(host,hello["name"],size,pairing(sock)):
                                    continue
                                if receive(stream)!="accept":
                                    continue
                                paired=True
                            send(sock,token)
                            with path.open("rb") as f:
                                while not stop.is_set() and not cancel.is_set():
                                    offset=receive(stream)
                                    if modern and isinstance(offset,dict) and "stage" in offset:
                                        if status:
                                            status("Получатель · "+str(offset["stage"])[:160])
                                        send(sock,"ok")
                                        continue
                                    if offset=="done":
                                        if not trusted:
                                            return
                                        paired=False
                                        break
                                    if offset=="pause":
                                        if status:
                                            status("Передача приостановлена")
                                        continue
                                    require(type(offset)==int and 0<=offset<size,"Неверное смещение")
                                    f.seek(offset)
                                    data=f.read(BLOCK)
                                    sock.sendall(hashlib.sha256(data).digest()+data)
                                    progress(offset+len(data),size)
                            if trusted and not paired:
                                path.unlink(missing_ok=True)
                except (OSError,ValueError,TypeError,KeyError,AttributeError):
                    continue
                finally:
                    if trusted and cancel and cancel.is_set():
                        paired=False
            if not trusted:
                raise InterruptedError("Передача остановлена")
        finally:
            stop.set()
            udp.join(1)


def _hold_sender(resources,sock,stream,finished,stop,modern,stage):
    # Keep the authenticated channel alive through conflict review and installation.
    with resources:
        try:
            while not finished.wait(.5 if modern else 5):
                if modern:
                    send(sock,{"stage":stage() if stage else "Проверка и установка"})
                    if receive(stream)!="ok":
                        break
                else:
                    send(sock,"pause")
            send(sock,"done")
        except OSError:
            if not finished.is_set():
                stop.set()


def download(host: str, code: str, path: Path, confirm, stop, pause, progress, port=PORT, *, trusted=None, finished=None,
             version_check=None,status=None,stage=None,days=0):
    require(local(host) and (trusted or len(code)==12),"Проверьте локальный IPv4 и код")
    ctx=trusted or ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if not trusted:
        ctx.check_hostname=False
        ctx.verify_mode=ssl.CERT_NONE
    token=""
    failures=0
    partial=path.with_suffix(".partial")
    with partial.open("xb") as f:
        while not stop.is_set():
            try:
                with ExitStack() as resources:
                    raw=resources.enter_context(socket.create_connection((host,port),8))
                    sock=resources.enter_context(ctx.wrap_socket(raw))
                    resources.enter_context(watch(sock,stop))
                    stream=resources.enter_context(sock.makefile("rb"))
                    pin=hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
                    require(trusted or secrets.compare_digest(pin[:12],code.lower()),"Неверный код устройства")
                    sock.settimeout(600 if trusted else 180)
                    send(sock,dict(name=socket.gethostname(),token=token,version=VERSION,days=days))
                    meta=receive(stream)
                    while "stage" in meta:
                        if status:
                            status("Отправитель · "+str(meta["stage"])[:160])
                        meta=receive(stream)
                    if "error" in meta:
                        raise RuntimeError("Другой ПК. "+meta["error"])
                    size=meta["size"]
                    if not token:
                        if version_check:
                            version_check(meta.get("version"))
                        require(trusted or confirm(host,meta["name"],size,pairing(sock)),"Подключение отменено")
                        send(sock,"accept")
                        sha=meta["sha"]
                    require(meta["sha"]==sha,"Снимок изменился")
                    token=receive(stream)
                    sock.settimeout(20)
                    bad=0
                    while f.tell()<size and not stop.is_set():
                        if pause.is_set():
                            send(sock,"pause")
                            stop.wait(1)
                            continue
                        send(sock,f.tell())
                        length=min(BLOCK,size-f.tell())
                        checksum=stream.read(32)
                        data=stream.read(length)
                        if len(data)!=length:
                            raise ConnectionError("Обрыв блока")
                        if hashlib.sha256(data).digest()!=checksum:
                            bad+=1
                            require(bad<=3,"Повторное повреждение блока")
                            continue
                        f.write(data)
                        failures=0
                        progress(f.tell(),size)
                    if stop.is_set():
                        break
                    f.flush()
                    require(digest(partial)==sha,"Ошибка SHA-256")
                    if trusted and finished is not None:
                        threading.Thread(target=_hold_sender,args=(resources.pop_all(),sock,stream,finished,stop,
                                         meta.get("version")==VERSION,stage),
                                         daemon=True).start()
                    else:
                        send(sock,"done")
                    break
            except OSError:
                if stop.is_set():
                    raise operation.Cancelled()
                failures+=1
                if not token or failures>5:
                    raise
                stop.wait(1)
        require(not stop.is_set(),"Получение остановлено")
    partial.rename(path)
