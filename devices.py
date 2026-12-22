"""One paired Windows user per profile. No listening outside the application."""
import datetime as dt
import json
import secrets
import socket
import ssl
import tempfile
import threading
import uuid
from pathlib import Path

import win32crypt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec

import network
from snapshot import require


def credentials():
    key=ec.generate_private_key(ec.SECP256R1())
    name=x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,uuid.uuid4().hex)])
    now=dt.datetime.now(dt.timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-dt.timedelta(days=1)).not_valid_after(now+dt.timedelta(days=3650))
          .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),critical=False)
          .sign(key,hashes.SHA256()))
    return dict(cert=cert.public_bytes(ser.Encoding.PEM).decode(),
                key=key.private_bytes(ser.Encoding.PEM,ser.PrivateFormat.PKCS8,ser.NoEncryption()).decode())


def store(path: Path, data: dict):
    tmp=path.with_suffix(".tmp")
    tmp.write_bytes(win32crypt.CryptProtectData(json.dumps(data).encode(),"Codex Transfer",None,None,None,1))
    tmp.replace(path)


def load(path: Path):
    if path.exists():
        return json.loads(win32crypt.CryptUnprotectData(path.read_bytes(),None,None,None,1)[1])


def context(data,server):
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    if not server:
        ctx.check_hostname=False
    ctx.minimum_version=ssl.TLSVersion.TLSv1_3
    ctx.load_verify_locations(cadata=data["peer"]["cert"])
    ctx.verify_mode=ssl.CERT_REQUIRED
    private=ser.load_pem_private_key(data["key"].encode(),None)
    password=secrets.token_hex(32).encode()
    with tempfile.TemporaryDirectory() as tmp:
        pem=Path(tmp)/"device.pem"
        pem.write_bytes(data["cert"].encode()+private.private_bytes(
            ser.Encoding.PEM,ser.PrivateFormat.PKCS8,ser.BestAvailableEncryption(password)))
        ctx.load_cert_chain(pem,password=password)
    return ctx


def exchange(sock,host,device,confirm):
    data=credentials()
    network.send(sock,dict(name=socket.gethostname(),device=device,cert=data["cert"]))
    with sock.makefile("rb") as stream:
        peer=network.receive(stream)
        require(peer["device"]!=device,"Выберите другой компьютер")
        require(isinstance(peer["name"],str) and 0<len(peer["name"])<=63 and
                all(c.isalnum() or c in "-_." for c in peer["name"]),"Недопустимое имя ПК")
        cert=x509.load_pem_x509_certificate(peer["cert"].encode())
        require(not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca,
                "Недопустимый сертификат")
        peer["cert"]=cert.public_bytes(ser.Encoding.PEM).decode()
        sock.settimeout(180)
        accepted=confirm(host,peer["name"],network.pairing(sock))
        network.send(sock,accepted)
        require(accepted and network.receive(stream) is True,"Сопряжение отменено")
        data.update(peer=peer,host=host)
        return data


def pair(server,host,port,device,confirm,stop,ready):
    if not server:
        require(network.local(host),"Укажите локальный IPv4")
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname=False
        ctx.verify_mode=ssl.CERT_NONE
        with socket.create_connection((host,port),8) as raw,ctx.wrap_socket(raw) as sock:
            return exchange(sock,host,device,confirm)
    ctx,_=network.identity()
    with socket.socket() as listener:
        listener.bind(("",port))
        listener.listen(3)
        listener.settimeout(.5)
        udp=threading.Thread(target=network.advertise,args=(port,stop),daemon=True)
        udp.start()
        try:
            ready()
            while not stop.is_set():
                try:
                    raw,(host,_)=listener.accept()
                except TimeoutError:
                    continue
                with raw:
                    if not network.local(host):
                        continue
                    raw.settimeout(10)
                    with ctx.wrap_socket(raw,server_side=True) as sock:
                        return exchange(sock,host,device,confirm)
            raise InterruptedError("Сопряжение остановлено")
        finally:
            stop.set()
            udp.join(1)


def locate(data,port,ctx,version_check=None):
    # Discovery is only a hint. Authenticate before requesting a snapshot.
    def valid(host):
        try:
            if network.local(host):
                with socket.create_connection((host,port),2) as raw,ctx.wrap_socket(raw) as sock:
                    network.send(sock,{"probe":True,"version":network.VERSION})
                    if version_check:
                        try:
                            with sock.makefile("rb") as stream:
                                version=network.receive(stream).get("version")
                        except (ConnectionError,TimeoutError):
                            version=None
                        version_check(version)
                    return True
        except (OSError,ValueError):
            pass
        return False
    if valid(data["host"]):
        return data["host"]
    for host in network.discover(port):
        if valid(host):
            return host
    raise ConnectionError("Сопряжённый ПК недоступен. Откройте GPT-Synk на обоих ПК в одной сети.")
