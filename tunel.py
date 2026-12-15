# -*- coding: utf-8 -*-
"""
Acceso desde cualquier lugar (celular con datos móviles ↔ PC en otra red).

1. JARVIS abre un túnel gratuito de Cloudflare (sin cuenta): https://algo.trycloudflare.com → tu PC.
2. Esa dirección cambia en cada arranque, así que la PC la publica CIFRADA en ntfy.sh (un buzón público);
   solo el celular vinculado tiene la clave para leerla.
3. Para vincular, la PC muestra un código (p. ej. K7P2-QX9M). Con ese código el celular encuentra la PC
   (también cifrado) y se empareja. Luego usa un token secreto de 256 bits en cada pedido.
"""
import os, re, json, time, base64, hashlib, secrets, threading, subprocess
import requests
from config import log, DATOS, BASE, SIN_VENTANA, ES_WINDOWS, Almacen

NTFY = "https://ntfy.sh"
CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # sin 0/O ni 1/I para no confundirse


# ---------------------------------------------------------------- cifrado (AES-256-GCM)
def clave_de(texto):
    return hashlib.sha256(("JARVIS|" + texto).encode()).digest()


def cifrar(datos, clave):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    return base64.b64encode(nonce + AESGCM(clave).encrypt(nonce, json.dumps(datos).encode(), None)).decode()


def descifrar(texto, clave):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    crudo = base64.b64decode(texto)
    return json.loads(AESGCM(clave).decrypt(crudo[:12], crudo[12:], None))


def tema_de(texto):
    """Nombre del buzón en ntfy derivado del secreto (no revela el secreto)."""
    return "jarvis-" + hashlib.sha256(("TEMA|" + texto).encode()).hexdigest()[:24]


def codigo_nuevo():
    c = "".join(secrets.choice(ALFABETO) for _ in range(8))
    return c[:4] + "-" + c[4:]


def normalizar_codigo(c):
    return "".join(ch for ch in str(c).upper() if ch in ALFABETO)


def publicar(tema, datos, clave):
    try:
        r = requests.post(f"{NTFY}/{tema}", data=cifrar(datos, clave).encode(),
                          headers={"Title": "JARVIS", "Cache": "yes"}, timeout=10)
        return r.status_code < 300
    except requests.RequestException as e:
        log.warning("No pude publicar la dirección del túnel: %s", e)
        return False


# ---------------------------------------------------------------- túnel
class Tunel:
    def __init__(self, puerto, al_cambiar=None, progreso=None):
        self.puerto = puerto
        self.al_cambiar = al_cambiar or (lambda url: None)
        self.progreso = progreso
        self.url = None
        self.proceso = None
        self.activo = False
        self.parar = False
        self._parar_evt = threading.Event()
        self.canal = Almacen("canal.json", {})
        if not self.canal.datos.get("id"):
            self.canal.datos = {"id": secrets.token_hex(16), "clave": base64.b64encode(secrets.token_bytes(32)).decode()}
            self.canal.guardar()

    @property
    def canal_id(self):
        return self.canal.datos["id"]

    @property
    def canal_clave(self):
        return base64.b64decode(self.canal.datos["clave"])

    # ------------------------------------------------------------ cloudflared
    def ejecutable(self):
        for ruta in (os.path.join(BASE, "cloudflared.exe"), os.path.join(DATOS, "cloudflared.exe")):
            if os.path.exists(ruta):
                return ruta
        from shutil import which
        return which("cloudflared")

    def descargar(self):
        destino = os.path.join(DATOS, "cloudflared.exe")
        parte = destino + ".part"
        log.info("Descargando cloudflared para el acceso remoto...")
        try:
            with requests.get(CLOUDFLARED_URL, stream=True, timeout=(10, 120)) as r:
                r.raise_for_status()
                cabecera = str(r.headers.get("Content-Length") or "")
                total = int(cabecera) if cabecera.isdigit() else 0
                hecho = 0
                with open(parte, "wb") as f:
                    for trozo in r.iter_content(256 * 1024):
                        if not trozo:
                            continue
                        if self.parar:
                            raise RuntimeError("descarga cancelada")
                        f.write(trozo)
                        hecho += len(trozo)
                        if self.progreso and total:
                            self.progreso(hecho / total, "DESCARGANDO ACCESO REMOTO")
            if total and hecho != total:
                raise IOError(f"Descarga incompleta ({hecho} de {total} bytes)")
            with open(parte, "rb") as f:
                if f.read(2) != b"MZ":
                    raise IOError("El archivo descargado no es un ejecutable válido")
            os.replace(parte, destino)
            return destino
        except Exception as e:
            log.error("No pude descargar cloudflared: %s", e)
            try:
                os.remove(parte)
            except OSError:
                pass
            return None
        finally:
            if self.progreso:
                self.progreso(None, "")

    def iniciar(self):
        self.parar = False
        self._parar_evt.clear()
        self._matar_huerfanos()
        threading.Thread(target=self._vigilar, daemon=True).start()

    def _matar_huerfanos(self):
        """Cierra cloudflared que quedaron vivos de ejecuciones anteriores (cada uno ocupa ~35 MB)."""
        try:
            import psutil
            propio = (self.ejecutable() or "").lower()
            if not propio:
                return
            for p in psutil.process_iter(["name", "exe"]):
                try:
                    if (p.info.get("name") or "").lower() == "cloudflared.exe" and \
                       (p.info.get("exe") or "").lower() == propio:
                        p.kill()
                except Exception:
                    pass
        except Exception:
            pass

    def _vigilar(self):
        espera = 5
        while not self.parar:
            exe = self.ejecutable() or (self.descargar() if ES_WINDOWS else None)
            if not exe:
                log.warning("Acceso remoto no disponible (falta cloudflared); reintento en 60 s")
                if self._parar_evt.wait(60):
                    break
                continue
            self.activo = True
            inicio = time.time()
            if self.parar:
                break
            self._ejecutar(exe)
            self.url = None
            if self.parar:
                break
            # si se cayó, se reintenta con espera creciente (máx. 5 min)
            espera = 5 if time.time() - inicio > 600 else min(espera * 2, 300)
            log.warning("El túnel se cerró; reintento en %s s", espera)
            if self._parar_evt.wait(espera):
                break

    def _ejecutar(self, exe):
        if self.parar:
            return
        cmd = [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.puerto}"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="ignore", creationflags=SIN_VENTANA)
        except Exception as e:
            log.error("No pude iniciar cloudflared: %s", e)
            self._parar_evt.wait(30)
            return
        self.proceso = proc
        try:
            if self.parar:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
                return
            for linea in proc.stdout:
                m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", linea)
                if m and m.group(0) != self.url:
                    self.url = m.group(0)
                    log.info("Acceso remoto listo: %s", self.url)
                    threading.Thread(target=self._publicar_periodicamente, args=(self.url,), daemon=True).start()
                    try:
                        self.al_cambiar(self.url)
                    except Exception:
                        pass
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        finally:
            if self.proceso is proc:
                self.proceso = None

    def _publicar_periodicamente(self, url):
        """ntfy guarda los mensajes 12 h: se vuelve a publicar cada 6 h mientras la dirección no cambie."""
        while self.url == url:
            try:
                ok = publicar(tema_de(self.canal_id), {"url": url, "t": int(time.time())}, self.canal_clave)
            except Exception as e:
                log.warning("No pude publicar la dirección del túnel: %s", e)
                ok = False
            espera = 6 * 360 if ok else 60      # si falla (sin red al arrancar), reintentar en un minuto
            for _ in range(espera // 10):
                if self._parar_evt.wait(10) or self.url != url:
                    return

    def anunciar_codigo(self, codigo, extra):
        """Publica (cifrado con el código) cómo encontrar esta PC, para que el celular se vincule desde donde sea."""
        c = normalizar_codigo(codigo)
        datos = dict(extra, url=self.url, t=int(time.time()))
        threading.Thread(target=publicar, args=(tema_de(c), datos, clave_de(c)), daemon=True).start()

    def detener(self):
        self.parar = True
        self._parar_evt.set()
        proc = self.proceso
        try:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
        except Exception:
            pass
