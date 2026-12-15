# -*- coding: utf-8 -*-
"""
Enlace con el celular (app JARVIS para Android).

- En la misma WiFi el celular se conecta directo (y encuentra la PC solo por UDP: "JARVIS?").
- Desde cualquier lugar (datos móviles) entra por un túnel de Cloudflare cuya dirección se publica cifrada (tunel.py).
- El celular se vincula una vez con un código que muestra la PC (p. ej. K7P2-QX9M); luego usa un token secreto.

API (JSON, con cabecera  Authorization: Bearer <token>):
  POST /api/emparejar   {"pin", "dispositivo"}            -> {"token", "pc", "canal_id", "canal_clave", "url", ...}
  GET  /api/estado                                         -> CPU, RAM, batería, volumen, clima, núcleo
  POST /api/orden       {"texto", "hablar_en_pc", "confirmado"} -> {"respuestas": [...], "pregunta"?}
  POST /api/accion      {"tipo", "valor", ..., "confirmado"}      -> igual que /api/orden
  GET  /api/pantalla?ancho=1000&calidad=60                 -> imagen JPEG de la pantalla
  POST /api/raton       {"dx","dy"} | {"clic": "izq|der|doble"} | {"rueda": n}
  POST /api/teclado     {"texto"} | {"teclas": "ctrl+c"}
  GET  /api/apps                                           -> nombres de las apps instaladas
  GET  /api/portapapeles  |  POST /api/portapapeles {"texto"} -> leer / copiar texto en la PC
  POST /api/compartir     {"texto"}                        -> un enlace se abre en la PC; un texto se copia
  POST /api/voz           {"texto"}                        -> MP3 con la voz de JARVIS (el celular suena igual)
"""
import io, json, time, socket, secrets, datetime, threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from config import log, VERSION, Almacen
import tunel as tun

PUERTO = 47654
PUERTO_DESCUBRIR = 47655
PIN_MINUTOS = 5

_contexto = threading.local()       # datos del pedido remoto en curso (por hilo)


def es_remoto():
    return getattr(_contexto, "activo", False)


def capturar(texto):
    """Lo que JARVIS dice durante un pedido remoto se devuelve al celular."""
    if es_remoto():
        _contexto.respuestas.append(texto)
        return True
    return False


def hablar_en_pc():
    return getattr(_contexto, "hablar_en_pc", False)


def confirmar_remoto(pregunta):
    """En pedidos remotos la confirmación se hace con un botón en el celular."""
    if getattr(_contexto, "confirmado", False):
        return True
    _contexto.pregunta = pregunta
    return False


def ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


class Enlace:
    def __init__(self, nucleo):
        self.n = nucleo                     # instancia de Jarvis
        self.dispositivos = Almacen("dispositivos.json", {})
        self.pin = None
        self.pin_vence = 0.0
        self.fallos = 0
        self.bloqueado_hasta = 0.0
        self.pin_lock = threading.Lock()     # protege el PIN y el contador de intentos
        self.lock = threading.Lock()        # una orden remota a la vez
        self.tunel_lock = threading.RLock()  # enciende/apaga el túnel sin carreras
        self.activo = False
        self.tunel = None
        self.servidor = None

    # ------------------------------------------------------------ arranque
    def iniciar(self):
        try:
            self.servidor = ThreadingHTTPServer(("0.0.0.0", PUERTO), self._manejador())
            self.servidor.daemon_threads = True
            threading.Thread(target=self.servidor.serve_forever, daemon=True).start()
            threading.Thread(target=self._responder_descubrimiento, daemon=True).start()
            self.activo = True
            log.info("Enlace con el celular activo en %s:%s", ip_local(), PUERTO)
            self.aplicar_acceso_remoto()
        except OSError as e:
            log.error("No pude abrir el enlace con el celular (puerto %s): %s", PUERTO, e)

    def aplicar_acceso_remoto(self):
        """Enciende o apaga el túnel de Cloudflare según la configuración (sin reiniciar JARVIS)."""
        with self.tunel_lock:
            quiere = bool(self.n.cfg.get("acceso_remoto", True))
            if quiere and self.tunel is None and self.activo:
                self.tunel = tun.Tunel(PUERTO, al_cambiar=self._url_nueva, progreso=self.n.hud.progreso)
                self.tunel.iniciar()
            elif not quiere and self.tunel is not None:
                try:
                    self.tunel.detener()
                except Exception:
                    pass
                self.tunel = None

    def detener(self):
        """Cierra el servidor y el túnel (si no, cloudflared queda vivo ocupando ~35 MB)."""
        self.activo = False
        with self.tunel_lock:
            try:
                if self.tunel:
                    self.tunel.detener()
            except Exception:
                pass
            self.tunel = None
        try:
            if self.servidor:
                self.servidor.shutdown()
                self.servidor.server_close()
        except Exception:
            pass
        self.servidor = None

    def nuevo_pin(self):
        """Código de vinculación (válido 5 min). Sirve en la misma WiFi y también por internet."""
        with self.pin_lock:
            self.pin = tun.codigo_nuevo()
            self.pin_vence = time.time() + PIN_MINUTOS * 60
            self.fallos = 0
        self._anunciar_codigo()
        return self.pin

    def _datos_conexion(self):
        return {"ip": ip_local(), "puerto": PUERTO, "pc": socket.gethostname()}

    def _anunciar_codigo(self):
        with self.pin_lock:
            pin, vence = self.pin, self.pin_vence
        if self.tunel and pin and time.time() < vence:
            self.tunel.anunciar_codigo(pin, self._datos_conexion())

    def _url_nueva(self, url):
        self._anunciar_codigo()          # si estabas vinculando, el celular recibe la dirección nueva
        self.n.hud.registrar("JARVIS", "Acceso desde internet listo.")

    def url_remota(self):
        with self.tunel_lock:
            return self.tunel.url if self.tunel else None

    def _responder_descubrimiento(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", PUERTO_DESCUBRIR))
        except OSError as e:
            log.warning("Sin descubrimiento automático: %s", e)
            return
        while True:
            try:
                datos, origen = s.recvfrom(256)
                if datos.strip() == b"JARVIS?":
                    info = {"jarvis": True, "pc": socket.gethostname(), "puerto": PUERTO, "version": VERSION}
                    s.sendto(json.dumps(info).encode(), origen)
            except Exception:
                time.sleep(0.5)

    # ------------------------------------------------------------ lógica
    def emparejar(self, pin, dispositivo):
        ahora = time.time()
        pin, dispositivo = str(pin or ""), str(dispositivo or "Celular")
        with self.pin_lock:
            if ahora < self.bloqueado_hasta:
                return 429, {"error": "Demasiados intentos. Espera unos minutos."}
            if not self.pin or ahora > self.pin_vence:
                return 403, {"error": "En la PC: clic derecho en el reactor → Conectar celular, para ver el PIN."}
            if not secrets.compare_digest(tun.normalizar_codigo(pin), tun.normalizar_codigo(self.pin)):
                self.fallos += 1
                if self.fallos >= 5:
                    self.bloqueado_hasta = ahora + 300
                    self.pin = None
                return 403, {"error": "PIN incorrecto."}
            token = secrets.token_urlsafe(32)
            nombre = (dispositivo or "Celular")[:60]
            with self.dispositivos.lock:
                self.dispositivos.datos[token] = {"nombre": nombre,
                                                  "desde": datetime.datetime.now().isoformat(timespec="seconds")}
                self.dispositivos.guardar()
            self.pin = None
        cfg = self.n.cfg
        respuesta = {"token": token, "version": VERSION, "trato": cfg.get("trato", "señor"), **self._datos_conexion()}
        if self.tunel:
            respuesta.update(canal_id=self.tunel.canal_id, canal_clave=self.tunel.canal.datos["clave"],
                             url=self.tunel.url)
        if cfg.get("compartir_clave_con_celular", True) and cfg.get("groq_api_key"):
            respuesta["groq_api_key"] = cfg["groq_api_key"]      # para el modo asistente sin PC
        self.n.hud.cerrar_pin()
        self.n.hud.registrar("JARVIS", f"{nombre} conectado.")
        threading.Thread(target=self.n.decir, args=(f"{nombre} vinculado correctamente, {cfg.get('trato', 'señor')}.",),
                         daemon=True).start()
        return 200, respuesta

    def desvincular_todos(self):
        with self.dispositivos.lock:
            self.dispositivos.datos.clear()
            self.dispositivos.guardar()

    def autorizado(self, cabecera):
        token = (cabecera or "").removeprefix("Bearer ").strip()
        if not token:
            return False
        with self.dispositivos.lock:
            return token in self.dispositivos.datos

    def ejecutar_remoto(self, funcion, hablar_en_pc=False, confirmado=False):
        with self.lock:
            _contexto.activo = True
            _contexto.respuestas = []
            _contexto.pregunta = None
            _contexto.confirmado = confirmado
            _contexto.hablar_en_pc = hablar_en_pc
            try:
                funcion()
            finally:
                _contexto.activo = False
            salida = {"respuestas": list(_contexto.respuestas)}
            if _contexto.pregunta:
                salida["pregunta"] = _contexto.pregunta
            return salida

    def estado(self):
        import psutil
        n = self.n
        bat = psutil.sensors_battery()
        porcentaje = round(bat.percent) if bat and bat.percent is not None else None
        datos = {"pc": socket.gethostname(), "version": VERSION, "cpu": psutil.cpu_percent(interval=0.2),
                 "ram": psutil.virtual_memory().percent, "bateria": porcentaje,
                 "cargando": bool(bat.power_plugged) if bat else None, "silencio": n.silencio,
                 "clima": getattr(n, "clima_largo", None), "volumen": None, "nucleo": None,
                 "voz": n.voz.nombre() if n.voz else n.cfg.get("voz"), "velocidad_voz": n.cfg.get("velocidad_voz"), "tono_voz": n.cfg.get("tono_voz")}
        try:
            vol = n.hab._volumen()
            datos["volumen"] = round(vol.GetMasterVolumeLevelScalar() * 100)
            datos["mudo"] = bool(vol.GetMute())
        except Exception:
            pass
        c = n.cerebro
        datos["nucleo"] = (f"Groq {c.groq_principal}" if c.motor == "groq" else c.modelo) or "desconectado"
        return datos

    def pantalla(self, ancho=1000, calidad=60):
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=False)
        if img.width > ancho:
            img = img.resize((ancho, int(img.height * ancho / img.width)))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=max(20, min(90, calidad)))
        return buf.getvalue()

    def raton(self, d):
        import pyautogui
        if "dx" in d or "dy" in d:
            pyautogui.moveRel(float(d.get("dx", 0)), float(d.get("dy", 0)), _pause=False)
        clic = d.get("clic")
        if clic == "izq":
            pyautogui.click(_pause=False)
        elif clic == "der":
            pyautogui.click(button="right", _pause=False)
        elif clic == "doble":
            pyautogui.doubleClick(_pause=False)
        if d.get("rueda"):
            pyautogui.scroll(int(d["rueda"]) * 120, _pause=False)

    # ------------------------------------------------------------ HTTP
    def _manejador(self):
        enlace = self

        class Manejador(BaseHTTPRequestHandler):
            server_version = "JARVIS/" + VERSION

            def log_message(self, formato, *args):
                pass

            def _json(self, codigo, datos):
                cuerpo = json.dumps(datos, ensure_ascii=False).encode("utf-8")
                self.send_response(codigo)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)

            def _leer(self):
                try:
                    largo = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    return {}
                if largo <= 0 or largo > 1_000_000:
                    return {}
                try:
                    datos = json.loads(self.rfile.read(largo) or b"{}")
                except Exception:
                    return {}
                return datos if isinstance(datos, dict) else {}

            def do_GET(self):
                url = urlparse(self.path)
                if url.path == "/api/hola":
                    return self._json(200, {"jarvis": True, "pc": socket.gethostname(), "version": VERSION})
                if not enlace.autorizado(self.headers.get("Authorization")):
                    return self._json(401, {"error": "Este celular no está vinculado."})
                try:
                    if url.path == "/api/estado":
                        return self._json(200, enlace.estado())
                    if url.path == "/api/pantalla":
                        q = parse_qs(url.query)
                        try:
                            ancho = max(240, min(2560, int(q.get("ancho", [1000])[0])))
                            calidad = max(20, min(90, int(q.get("calidad", [60])[0])))
                        except (TypeError, ValueError):
                            ancho, calidad = 1000, 60
                        datos = enlace.pantalla(ancho, calidad)
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(datos)))
                        self.end_headers()
                        return self.wfile.write(datos)
                    if url.path == "/api/portapapeles":
                        import pyperclip
                        return self._json(200, {"texto": (pyperclip.paste() or "")[:20000]})
                    if url.path == "/api/apps":
                        apps = sorted({v[0] for v in enlace.n.hab.apps.apps.values()}, key=str.lower)
                        return self._json(200, {"apps": apps})
                except Exception as e:
                    log.exception("Error en %s", url.path)
                    return self._json(500, {"error": str(e)})
                self._json(404, {"error": "No existe"})

            def do_POST(self):
                url = urlparse(self.path)
                d = self._leer()
                if url.path == "/api/emparejar":
                    try:
                        return self._json(*enlace.emparejar(d.get("pin", ""), d.get("dispositivo", "")))
                    except Exception as e:
                        log.exception("Error emparejando")
                        return self._json(500, {"error": str(e)})
                if not enlace.autorizado(self.headers.get("Authorization")):
                    return self._json(401, {"error": "Este celular no está vinculado."})
                n = enlace.n
                try:
                    if url.path == "/api/orden":
                        texto = str(d.get("texto", "")).strip()[:500]
                        if not texto:
                            return self._json(400, {"error": "Orden vacía"})
                        n.hud.registrar("CELULAR", texto)
                        resultado = {}

                        def hacer_orden():
                            resultado["valor"] = n.procesar(texto, origen="celular")
                        r = enlace.ejecutar_remoto(hacer_orden, bool(d.get("hablar_en_pc")), bool(d.get("confirmado")))
                        if resultado.get("valor") == "salir":
                            threading.Thread(target=lambda: (time.sleep(0.5), n.apagar(despedirse=False)),
                                             daemon=True).start()
                        return self._json(200, r)
                    if url.path == "/api/accion":
                        accion = {k: v for k, v in d.items() if k not in ("confirmado", "hablar_en_pc")}
                        resultado = {}

                        def hacer():
                            clase, texto = n.hab.ejecutar(accion)
                            resultado["clase"] = clase
                            if clase in ("decir", "info") and texto:
                                n.decir(texto.split("] ", 1)[-1] if texto.startswith("[") else texto)
                        r = enlace.ejecutar_remoto(hacer, bool(d.get("hablar_en_pc")), bool(d.get("confirmado")))
                        if resultado.get("clase") == "salir":
                            threading.Thread(target=lambda: (time.sleep(0.5), n.apagar(despedirse=False)),
                                             daemon=True).start()
                        return self._json(200, r)
                    if url.path == "/api/voz":
                        texto = str(d.get("texto", "")).strip()[:1200]
                        audio = n.voz.sintetizar_bytes(texto) if (texto and n.voz) else None
                        if not audio:
                            return self._json(503, {"error": "Voz no disponible"})
                        self.send_response(200)
                        self.send_header("Content-Type", "audio/mpeg")
                        self.send_header("Content-Length", str(len(audio)))
                        self.end_headers()
                        return self.wfile.write(audio)
                    if url.path in ("/api/portapapeles", "/api/compartir"):
                        import re as _re, pyperclip, webbrowser
                        from notificar import notificar
                        texto = str(d.get("texto", ""))[:20000]
                        enlace_web = _re.match(r"^\s*(https?://\S+)\s*$", texto)
                        if url.path == "/api/compartir" and enlace_web:
                            webbrowser.open(enlace_web.group(1))
                            n.hud.registrar("CELULAR", "Abrí el enlace que compartiste.")
                            return self._json(200, {"ok": True, "mensaje": "Abierto en la PC"})
                        pyperclip.copy(texto)
                        n.hud.registrar("CELULAR", "Texto copiado al portapapeles de la PC.")
                        notificar("JARVIS · Del celular", texto[:120] + ("…" if len(texto) > 120 else "") + "  (copiado)")
                        return self._json(200, {"ok": True, "mensaje": "Copiado en la PC (Ctrl+V para pegar)"})
                    if url.path == "/api/raton":
                        enlace.raton(d)
                        return self._json(200, {"ok": True})
                    if url.path == "/api/teclado":
                        if d.get("texto"):
                            n.hab.h_escribir(str(d["texto"])[:2000], {})
                        if d.get("teclas"):
                            n.hab.h_teclas(str(d["teclas"]), {})
                        return self._json(200, {"ok": True})
                except Exception as e:
                    log.exception("Error en %s", url.path)
                    return self._json(500, {"error": str(e)})
                self._json(404, {"error": "No existe"})

        return Manejador
