"""Punto de entrada de la aplicación web (app-1 y app-2).

Aquí se arma la app de Flask y se registran los módulos de cuenta, foro, tienda y chat.
Los datos se piden a los nodos con ClienteDatos. La sesión es un JWT que firma el servicio
auth; la app solo lo valida con la clave compartida, sin preguntarle a auth en cada petición.
"""
import hashlib
import hmac
import os
import re
import secrets
import time
import uuid
from functools import wraps
from pathlib import Path

import requests
from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_from_directory, session

from app import chat, cuenta, foro, formato, imagenes, tienda
from app.cliente_datos import ClienteDatos, ErrorDatos, ResultadoIncierto, ServicioDegradado
from comun.circuit_breaker import CircuitBreaker, CircuitoAbierto
from comun.http import ErrorRed
from comun.registro import obtenerRegistro
from comun.seguridad import validarJwt

TEXTO_INCIERTO = "No pudimos confirmar el cambio; recarga la publicación en unos segundos."
TEXTO_DEGRADADO = "Servicio temporalmente no disponible"
COOKIE_JWT = "sesion_jwt"
MINUTOS_SESION = 30
TIMEOUT_AUTH = 3.0
# Rutas a las que se puede regresar desde una página de aviso.
_RE_VOLVER = re.compile(r"^/(tienda/p|foro/h|chat)/\d+")
_RE_SUBIDA = re.compile(r"^/(foro/hilo/nuevo|foro/h/\d+/responder|tienda/nueva)$")
# Solo estas rutas aceptan archivos; para ellas se sube el límite del cuerpo a 25 MB.
MAX_SUBIDA = 25 * 1024 * 1024
CACHE_IMAGEN = {"foro": "public, max-age=86400", "tienda": "private, max-age=3600"}


class AuthNoDisponible(Exception):
    """Se lanza cuando el servicio auth no contesta o su circuit breaker está abierto."""


def transporteAuthHttp(urlAuth: str):
    """Regresa una función que hace POST a auth y devuelve (status, json).

    Si no hay conexión lanza ErrorRed, que el circuit breaker cuenta como falla.
    """
    def llamar(ruta, cuerpo):
        try:
            r = requests.post(urlAuth.rstrip("/") + ruta, json=cuerpo, timeout=TIMEOUT_AUTH)
        except requests.RequestException as e:
            raise ErrorRed(type(e).__name__) from None
        try:
            c = r.json() if r.content else {}
        except ValueError:
            c = {}
        return r.status_code, c if isinstance(c, dict) else {}
    return llamar


class Contexto:
    """Objeto compartido por foro, tienda, chat y cuenta.

    Guarda el cliente de datos, la carpeta de imágenes, la clave del chat y el registro (log),
    y ofrece utilidades para leer el formulario y escribir en los nodos.
    """

    def __init__(self, datos, claveChat: bytes, llamarAuth, registro,
                 dirImagenes: Path = Path("imagenes"), xAccel: bool = False):
        self.datos = datos
        self.dirImagenes = Path(dirImagenes)
        self.xAccel = xAccel
        self.claveChat = claveChat
        self.registro = registro
        self._llamarAuth = llamarAuth
        self.circuitoAuth = CircuitBreaker(5, 10.0)

    def auth(self, ruta: str, cuerpo: dict):
        try:
            return self.circuitoAuth.llamar(self._llamarAuth, ruta, cuerpo)
        except (ErrorRed, CircuitoAbierto) as e:
            raise AuthNoDisponible(type(e).__name__) from None

    # Utilidades para leer la petición actual
    @staticmethod
    def usuario() -> dict:
        return g.usuario

    @staticmethod
    def texto(campo: str) -> str:
        return (request.form.get(campo) or "").strip()

    @staticmethod
    def entero(valor, campo: str = "campo") -> int:
        try:
            return int(str(valor).strip())
        except (TypeError, ValueError):
            raise ErrorDatos(400, "campo_invalido", f"El campo {campo} debe ser un número entero.") from None

    @staticmethod
    def id_solicitud() -> str:
        v = Contexto.texto("id_solicitud")
        try:
            return str(uuid.UUID(v))
        except ValueError:
            raise ErrorDatos(400, "solicitud_invalida", "El formulario no es válido; recarga la página.") from None

    def escribir(self, tipo: str, solicitud: dict) -> dict:
        """Manda una escritura a los nodos agregando quién la hace (actor_id) y el id de solicitud."""
        solicitud = {"actor_id": g.usuario["id"], **solicitud}
        return self.datos.escribir(tipo, solicitud, self.id_solicitud())

    # Imágenes
    def guardarImagenes(self, seccion: str, archivos) -> list[str]:
        """Guarda todos los archivos. Si uno falla, borra los que ya se habían guardado y relanza el error."""
        ids: list[str] = []
        try:
            for archivo in archivos:
                ids.append(imagenes.guardar(self.dirImagenes, seccion, archivo))
        except BaseException:
            imagenes.borrar(self.dirImagenes, seccion, ids)
            raise
        return ids

    def escribirConArchivos(self, tipo: str, solicitud: dict, seccion: str, ids: list[str]) -> dict:
        """Igual que escribir(), pero si el nodo rechaza la operación borra las imágenes ya guardadas.

        Con un resultado incierto no se borran, porque la operación pudo haberse guardado.
        """
        try:
            return self.escribir(tipo, solicitud)
        except ResultadoIncierto:
            raise
        except BaseException:
            imagenes.borrar(self.dirImagenes, seccion, ids)
            raise

    def servirImagen(self, seccion: str, nombre: str):
        """Respuesta HTTP con la imagen, o None si el nombre no es válido.

        Dentro de Docker (xAccel) la app no lee el archivo: le indica a nginx cuál mandar.
        """
        if imagenes.rutaSegura(self.dirImagenes, seccion, nombre) is None:
            return None
        if self.xAccel:
            resp = Response(status=200)
            resp.headers["X-Accel-Redirect"] = f"/_imagenes_{seccion}/{nombre}"
        else:
            resp = send_from_directory((self.dirImagenes / seccion).resolve(), nombre, mimetype="image/webp")
        resp.headers["Content-Type"] = "image/webp"
        resp.headers["Cache-Control"] = CACHE_IMAGEN[seccion]
        return resp

    # Chat: lecturas con garantías centradas en el cliente (tema 6.4)
    def leerSesion(self, consulta: str, params: dict):
        """Lee en modo sesión: el nodo debe tener al menos el seq_min guardado en la cookie."""
        filas, seq = self.datos.leer(consulta, params, "sesion", seqMin=session.get("seq_min", 0))
        self.subirSeqMin(seq)
        return filas

    @staticmethod
    def subirSeqMin(seq) -> None:
        """Actualiza seq_min solo si el nuevo es mayor; así nunca se retrocede."""
        if isinstance(seq, int) and seq > session.get("seq_min", 0):
            session["seq_min"] = seq


def requiereSesion(vista):
    """Decorador para rutas que piden sesión. Sin sesión manda a /login (o 401 en el chat)."""
    @wraps(vista)
    def envoltura(*a, **k):
        if g.usuario is None:
            if request.path.endswith("/mensajes"):
                return jsonify(error="sin_sesion"), 401
            return redirect("/login")
        return vista(*a, **k)
    return envoltura


def _quiereJson() -> bool:
    return request.path.endswith("/mensajes") or request.headers.get("X-Requested-With") == "fetch"


def _volver() -> str:
    m = _RE_VOLVER.match(request.path)
    return m.group(0) if m else "/"


def crearApp(datos: ClienteDatos, urlAuth: str, claveJwt: str, claveChat: bytes,
              claveSesion: str, *, transporteAuth=None, dirImagenes: str | Path = "imagenes",
              xAccel: bool = False) -> Flask:
    """Crea la app de Flask con todas sus rutas. transporteAuth permite usar otro transporte para auth."""
    app = Flask(__name__)
    app.secret_key = claveSesion
    app.config.update(SESSION_COOKIE_NAME="sesion_app", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE="Strict",
                      MAX_CONTENT_LENGTH=64 * 1024)
    registro = obtenerRegistro(f"app-{os.environ.get('APP_ID', '1')}")
    ctx = Contexto(datos, claveChat, transporteAuth or transporteAuthHttp(urlAuth), registro,
                   Path(dirImagenes), xAccel)
    app.contexto = ctx

    @app.before_request
    def _sesionYCsrf():
        # Antes de cada petición: se lee el JWT de la cookie y, si es POST, se revisa el token CSRF.
        token = request.cookies.get(COOKIE_JWT)
        claims = validarJwt(claveJwt, token, int(time.time())) if token else None
        g.usuario = None
        if claims:
            try:
                g.usuario = {"id": int(claims["sub"]), "nombre": str(claims["nombre"]),
                             "rol": str(claims["rol"])}
            except (KeyError, TypeError, ValueError):
                g.usuario = None
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            if _RE_SUBIDA.match(request.path):
                request.max_content_length = MAX_SUBIDA
            enviado = request.form.get("csrf", "")
            if not hmac.compare_digest(enviado.encode(), session["csrf"].encode()):
                registro.warning("POST %s rechazado: token CSRF inválido", request.path)
                return _aviso("El formulario expiró o no es válido. Recarga la página e inténtalo de nuevo.", 400)
        return None

    @app.after_request
    def _cabeceras(resp):
        # Cabeceras de seguridad: solo recursos del mismo sitio y nada de iframes.
        resp.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; form-action 'self'"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    @app.context_processor
    def _globales():
        # Variables disponibles en todas las plantillas.
        return {"usuario": g.get("usuario"), "csrfToken": session.get("csrf", ""),
                "nuevoId": lambda: str(uuid.uuid4())}

    formato.registrar(app)

    @app.template_filter("dinero")
    def _dinero(centavos):
        return f"${int(centavos or 0) / 100:,.2f}"

    def _aviso(mensaje: str, status: int):
        if _quiereJson():
            return jsonify(error="aviso", mensaje=mensaje), status
        return render_template("aviso.html", mensaje=mensaje, volver=_volver()), status

    def _degradado(motivo: str):
        registro.warning("servicio degradado en %s: %s", request.path, motivo)
        if _quiereJson():
            return jsonify(error="servicio_degradado", mensaje=TEXTO_DEGRADADO), 503
        return render_template("degradado.html", mensaje=TEXTO_DEGRADADO), 503

    app.aviso = _aviso

    @app.errorhandler(ErrorDatos)
    def _errorDatos(e):
        return _aviso(e.mensaje or "No se pudo completar la operación.", e.status)

    @app.errorhandler(imagenes.ImagenInvalida)
    def _imagenInvalida(e):
        return _aviso(e.mensaje, 400)

    @app.errorhandler(413)
    def _demasiadoGrande(e):
        return _aviso("El archivo es demasiado grande.", 413)

    @app.errorhandler(403)
    def _prohibido(e):
        return _aviso("No tienes permiso para ver esto.", 403)

    @app.errorhandler(404)
    def _noEncontrado(e):
        return _aviso("No encontramos lo que buscas.", 404)

    @app.errorhandler(ResultadoIncierto)
    def _incierto(e):
        registro.warning("resultado incierto en %s (id_solicitud %s)", request.path, e.id_solicitud)
        return _aviso(TEXTO_INCIERTO, 503)

    @app.errorhandler(ServicioDegradado)
    def _servicioDegradado(e):
        return _degradado(e.mensaje)

    @app.errorhandler(AuthNoDisponible)
    def _authCaido(e):
        return _degradado(f"auth no disponible ({e})")

    @app.get("/salud")
    def salud():
        return jsonify(estado="ok", componente=registro.name, circuito_auth=ctx.circuitoAuth.estado)

    @app.get("/")
    def inicio():
        return redirect("/foro")

    cuenta.registrar(app, ctx, requiereSesion, COOKIE_JWT, MINUTOS_SESION)
    foro.registrar(app, ctx, requiereSesion)
    tienda.registrar(app, ctx, requiereSesion)
    chat.registrar(app, ctx, requiereSesion)
    return app


def claveSesionDesdeEntorno(env) -> str:
    """Clave para firmar la cookie de Flask.

    Si no viene CLAVE_SESION se deriva de CLAVE_JWT, para que app-1 y app-2 usen la misma clave
    y una sesión iniciada en una réplica siga sirviendo en la otra.
    """
    if env.get("CLAVE_SESION"):
        return env["CLAVE_SESION"]
    return hmac.new(env["CLAVE_JWT"].encode(), b"proyfin-sesion-flask", hashlib.sha256).hexdigest()


def main() -> None:
    env = os.environ
    app = crearApp(ClienteDatos.desdeEntorno(env), env.get("URL_AUTH", "http://auth:5000"),
                    env["CLAVE_JWT"], env["CLAVE_CHAT"].encode(), claveSesionDesdeEntorno(env),
                    dirImagenes=env.get("DIR_IMAGENES", "/srv/imagenes"),
                    xAccel=env.get("IMAGENES_X_ACCEL") == "1")
    app.contexto.registro.info("app escuchando en el puerto 5000")
    app.run(host="0.0.0.0", port=5000, threaded=True)


if __name__ == "__main__":
    main()
