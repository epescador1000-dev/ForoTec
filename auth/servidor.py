"""Servicio de identidad: registro, inicio de sesión con JWT, límite de intentos y cambio de contraseña.

Es el único servicio que maneja los hashes de las contraseñas. Los usuarios se guardan en los
nodos de datos igual que el resto de la información.
"""
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque

from flask import Flask, jsonify, request

from app.cliente_datos import ClienteDatos, ErrorDatos, ResultadoIncierto, ServicioDegradado
from comun.registro import obtenerRegistro
from comun.seguridad import emitirJwt, hashContrasena, validarJwt, verificarContrasena

registro = obtenerRegistro("auth")

# Límite: 5 intentos por minuto para la misma pareja (nombre, IP).
MAX_INTENTOS = 5
VENTANA_SEGUNDOS = 60
ESPERA_ADMIN = 2
NOMBRE_RESERVADO = "admin"  # nadie se puede registrar como admin
CUERPO_INVALIDO = ({"error": "cuerpo_invalido", "mensaje": "Se esperaba un objeto JSON."}, 400)
MSG_DEBIL = "La contraseña debe tener de 8 a 72 caracteres, con letras y números."


def contrasenaValida(texto) -> bool:
    """De 8 a 72 caracteres (bcrypt solo considera 72 bytes), con al menos una letra y un número."""
    return (isinstance(texto, str) and 8 <= len(texto) <= 72 and len(texto.encode()) <= 72
            and re.search(r"[A-Za-z]", texto) is not None and re.search(r"\d", texto) is not None)


def _cuerpo():
    """El JSON de la petición, o None si no es un objeto."""
    c = request.get_json(silent=True)
    return c if isinstance(c, dict) else None


def _texto(cuerpo: dict, campo: str):
    """Un campo de texto sin espacios en los extremos, o None."""
    v = cuerpo.get(campo)
    return v.strip() if isinstance(v, str) else None


def crearApp(datos: ClienteDatos, claveJwt: str, reloj=time.time) -> Flask:
    """Crea la aplicación de auth. `reloj` se puede sustituir en las pruebas."""
    app = Flask(__name__)
    intentos: dict[tuple, deque] = defaultdict(deque)
    cerrojo = threading.Lock()
    auditorias: list[threading.Thread] = []
    hashFalso = hashContrasena("no-existe-0")  # se usa si el usuario no existe, para tardar lo mismo

    app.limitador = intentos

    def limitar(clave: tuple) -> bool:
        """Registra el intento. Regresa False si ya hubo MAX_INTENTOS en el último minuto."""
        ahora = reloj()
        with cerrojo:
            for k in list(intentos):  # primero se eliminan los intentos de hace más de un minuto
                q = intentos[k]
                while q and ahora - q[0] >= VENTANA_SEGUNDOS:
                    q.popleft()
                if not q:
                    del intentos[k]
            q = intentos[clave]
            if len(q) >= MAX_INTENTOS:
                return False
            q.append(ahora)
            return True

    def auditar(evento: str, detalle: str, usuarioId=None) -> None:
        """Guarda el evento en la auditoría desde otro hilo. Si falla, solo se registra en el log."""
        solicitud = {"evento": evento, "detalle": detalle}
        if usuarioId is not None:
            solicitud["usuario_id"] = usuarioId

        def tarea():
            try:
                datos.escribir("auditar", solicitud, str(uuid.uuid4()))
            except Exception as e:  # una falla de la auditoría no debe afectar el inicio de sesión
                registro.warning("auditoría no registrada (%s): %s", evento, type(e).__name__)

        hilo = threading.Thread(target=tarea, daemon=True)
        with cerrojo:
            auditorias[:] = [h for h in auditorias if h.is_alive()]
            auditorias.append(hilo)
        hilo.start()

    def esperarAuditorias(timeout: float = 5.0) -> None:
        """Espera a que terminen los hilos de auditoría. Solo la usan las pruebas."""
        with cerrojo:
            pendientes = list(auditorias)
        for h in pendientes:
            h.join(timeout)

    app.esperarAuditorias = esperarAuditorias

    def tokenDe(u: dict) -> str:
        """Genera el JWT de un usuario."""
        return emitirJwt(claveJwt, u["id"], u["nombre"], u["rol"], int(reloj()))

    @app.errorhandler(ErrorDatos)
    def _errorDatos(e):
        return jsonify({"error": e.codigo, "mensaje": e.mensaje}), e.status

    @app.errorhandler(ServicioDegradado)
    def _degradado(e):
        registro.warning("servicio degradado: %s", e.mensaje)
        return jsonify({"error": "servicio_degradado"}), 503

    @app.errorhandler(ResultadoIncierto)
    def _incierto(e):
        registro.warning("resultado incierto de una escritura")
        return jsonify({"error": "resultado_incierto"}), 503

    @app.post("/registro")
    def postRegistro():
        c = _cuerpo()
        if c is None:
            return CUERPO_INVALIDO
        nombre, clave = _texto(c, "nombre"), c.get("contrasena")
        if not nombre:
            return jsonify({"error": "campo_invalido", "mensaje": "Falta el nombre."}), 400
        if nombre.lower() == NOMBRE_RESERVADO:
            return jsonify({"error": "usuario_existente", "mensaje": "Ese nombre de usuario ya está en uso."}), 409
        if not contrasenaValida(clave):
            return jsonify({"error": "contrasena_debil", "mensaje": MSG_DEBIL}), 400
        resp = datos.escribir("crear_usuario", {"nombre": nombre, "hash_contrasena": hashContrasena(clave)},
                              str(uuid.uuid4()))
        u = resp["datos"]
        registro.info("usuario registrado: %r", u["nombre"])
        return jsonify({"token": tokenDe(u)}), 201

    @app.post("/login")
    def postLogin():
        # Se lee en modo fuerte para no comparar contra un hash anterior a un cambio de contraseña.
        c = _cuerpo()
        if c is None:
            return CUERPO_INVALIDO
        nombre, clave = _texto(c, "nombre") or "", c.get("contrasena")
        ip = str(c.get("ip") or "desconocida")
        if not limitar((nombre, ip)):
            registro.warning("login limitado: %r desde %r", nombre[:50], ip[:45])
            return jsonify({"error": "demasiados_intentos"}), 429
        filas, _ = datos.leer("usuario_por_nombre", {"nombre": nombre}, "fuerte") if nombre else ([], 0)
        u = filas[0] if filas else None
        coincide = isinstance(clave, str) and verificarContrasena(
            clave, u["hash_contrasena"] if u else hashFalso)
        if u is None or not coincide:
            auditar("login_fallido", f"nombre {nombre[:50]} desde {ip[:45]}", u["id"] if u else None)
            return jsonify({"error": "credenciales"}), 401
        auditar("login_ok", f"desde {ip[:45]}", u["id"])
        return jsonify({"token": tokenDe(u)}), 200

    @app.post("/contrasena")
    def postContrasena():
        c = _cuerpo()
        if c is None:
            return CUERPO_INVALIDO
        token = c.get("token")
        claims = validarJwt(claveJwt, token, int(reloj())) if isinstance(token, str) else None
        if claims is None:
            return jsonify({"error": "sesion_invalida"}), 401
        uid = int(claims["sub"])
        if not limitar(("contrasena", uid)):   # por si alguien robo la sesion y prueba contrasenas
            registro.warning("cambio de contraseña limitado: usuario %s", uid)
            return jsonify({"error": "demasiados_intentos"}), 429
        if not contrasenaValida(c.get("nueva")):
            return jsonify({"error": "contrasena_debil", "mensaje": MSG_DEBIL}), 400
        filas, _ = datos.leer("usuario_por_id", {"id": uid}, "fuerte")
        actual = c.get("actual")
        if not filas or not isinstance(actual, str) or not verificarContrasena(actual, filas[0]["hash_contrasena"]):
            return jsonify({"error": "credenciales"}), 401
        datos.escribir("cambiar_contrasena", {"actor_id": uid, "hash_contrasena": hashContrasena(c["nueva"])},
                       str(uuid.uuid4()))
        registro.info("contraseña cambiada: usuario %s", uid)
        return "", 204

    return app


def crearAdmin(datos: ClienteDatos, contrasena: str, dormir=time.sleep) -> None:
    """Crea el usuario admin si no existe. Si todavía no hay primario, reintenta cada 2 segundos."""
    while True:
        try:
            filas, _ = datos.leer("usuario_por_nombre", {"nombre": "admin"}, "fuerte")
            if filas:
                if filas[0].get("rol") == "admin":
                    registro.info("usuario admin ya existe")
                else:
                    registro.error("el usuario 'admin' existe pero NO es administrador; requiere intervención")
                return
            datos.escribir("crear_usuario", {"nombre": "admin", "hash_contrasena": hashContrasena(contrasena),
                                             "rol": "admin", "semilla": True}, str(uuid.uuid4()))
            registro.info("usuario admin creado")
            return
        except ErrorDatos as e:
            if e.status == 409:
                registro.info("usuario admin ya existe")
                return
            registro.warning("no se pudo crear admin (%s); reintento en %s s", e.codigo, ESPERA_ADMIN)
        except Exception as e:  # cualquier otra falla se registra y se vuelve a intentar
            registro.warning("admin pendiente (%s); reintento en %s s", type(e).__name__, ESPERA_ADMIN)
        dormir(ESPERA_ADMIN)


def main() -> None:
    """Arranca auth y, en otro hilo, la creación del admin."""
    datos = ClienteDatos.desdeEntorno(os.environ)
    app = crearApp(datos, os.environ["CLAVE_JWT"])
    threading.Thread(target=crearAdmin, args=(datos, os.environ["ADMIN_CONTRASENA"]), daemon=True).start()
    app.run(host="0.0.0.0", port=5000, threaded=True)


if __name__ == "__main__":
    main()
