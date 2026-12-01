"""
API HTTP de un nodo de datos (nodo-1, nodo-2 o nodo-3).

Rutas:
  1. /escribir y /leer: las usan la app y auth.
  2. /replicar, /log, /checkpoint, /nueva_epoca y /asumir: las usan los otros nodos.
  3. /salud y /resumen: estado del nodo (para el monitor, Docker y las pruebas).
Todas piden la firma HMAC (cabeceras X-Ts y X-Firma) excepto /salud.
crearApp() primero recupera el nodo y después regresa la app, así nunca atiende con datos viejos.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from flask import Flask, Response, jsonify, request

from comun.http import Transporte, requerirFirma, transporteHttp
from comun.registro import obtenerRegistro
from nodo.almacen import Almacen
from nodo.config import Config, cargarConfig
from nodo.consultas import ejecutarConsulta
from nodo.failover import GestorFailover, Propuesta, veMayoria
from nodo.operaciones import ErrorNegocio
from nodo.recuperacion import (GestorCheckpoints, arrancar, reconciliar, responderCheckpoint,
                               responderLog)
from nodo.replicacion import (EpocaVieja, EstadoNodo, NoSoyPrimario, Ocupado, Replicador,
                              ResultadoDesconocido, SinMayoria)

# Excepciones del replicador que ya saben su código HTTP (status) y su cuerpo JSON.
_ERRORES_ESCRITURA = (NoSoyPrimario, SinMayoria, ResultadoDesconocido, Ocupado)


class PeticionInvalida(ValueError):
    """La petición viene mal formada (por ejemplo, falta un campo); se responde 400."""


# ---- Armado del nodo ----

@dataclass
class Nodo:
    """Todas las piezas de un nodo juntas, para arrancarlas y detenerlas al mismo tiempo."""

    config: Config
    estado: EstadoNodo
    almacen: Almacen
    checkpoints: GestorCheckpoints
    replicador: Replicador
    failover: GestorFailover

    def iniciarHilos(self) -> None:
        """Arranca los hilos de replicación y el del heartbeat."""
        self.replicador.iniciarHilos()
        self.failover.iniciarHilo()

    def detener(self) -> None:
        """Detiene los hilos y cierra la base (al apagar el nodo)."""
        self.failover.detener()
        self.replicador.detener()
        self.almacen.cerrar()


def armarNodo(config: Config, transporte: Transporte, *,
               dormir: Callable[[float], None] = time.sleep) -> Nodo:
    """
    Arma un nodo en tres pasos:
      1. recupera la base (la abre, la repara si hace falta y se pone al día con el primario),
      2. crea el replicador,
      3. crea el gestor de failover.
    """
    estado = EstadoNodo()
    cps = GestorCheckpoints(None, config.dirDatos / "checkpoints", cada=config.checkpointCada,
                            guardar=config.checkpointsGuardados)
    alm = arrancar(config, estado, transporte, cps, dormir=dormir)
    rep = Replicador(alm, config, estado, transporte, checkpoints=cps)

    def resincronizar(url: str) -> int:
        # Función que usa el failover para igualar este nodo con el primario que está en `url`.
        return reconciliar(alm, estado, transporte, cps, url, candado=rep.candadoRecepcion,
                           nodoId=config.nodoId, timeout=config.timeoutAckS)

    g = GestorFailover(config, estado, alm, rep, transporte, reconciliar=resincronizar)
    return Nodo(config, estado, alm, cps, rep, g)


# ---- Validación de lo que llega ----

def _cuerpo() -> dict:
    """El JSON de la petición; tiene que ser un objeto."""
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        raise PeticionInvalida("El cuerpo debe ser un objeto JSON.")
    return d


def _entero(d: dict, campo: str, opcional: bool = False) -> int | None:
    """Saca un entero del JSON. Se rechaza bool porque, por ejemplo, True también cuenta como int en Python."""
    v = d.get(campo)
    if v is None and opcional:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise PeticionInvalida(f"El campo {campo} debe ser un número entero.")
    return v


def _errorNegocio(e: ErrorNegocio):
    return jsonify(error=e.codigo, mensaje=e.mensaje), e.status


# ---- Rutas ----

def crearApp(config: Config, transporte: Transporte, iniciarHilos: bool = True, *,
              dormir: Callable[[float], None] = time.sleep) -> Flask:
    """
    Arranca el nodo y regresa la app de Flask.
    Las pruebas pasan iniciarHilos=False: así no corren hilos de fondo y la prueba llama a mano
    failover.tick() y replicador.propagarA() cuando los necesita.
    """
    nodo = armarNodo(config, transporte, dormir=dormir)
    if iniciarHilos:
        nodo.iniciarHilos()
    alm, rep, g = nodo.almacen, nodo.replicador, nodo.failover

    app = Flask(__name__)
    app.extensions["nodo"] = nodo
    firmada = requerirFirma(config.claveHmac)

    @app.errorhandler(PeticionInvalida)
    def _invalida(e):
        return jsonify(error="peticion_invalida", mensaje=str(e)), 400

    @app.post("/escribir")
    @firmada
    def escribir():
        # Escritura de la app o de auth. Solo el primario la acepta.
        d = _cuerpo()
        tipo, solicitud, id_solicitud = d.get("tipo"), d.get("solicitud"), d.get("id_solicitud")
        if not isinstance(tipo, str) or not isinstance(solicitud, dict):
            raise PeticionInvalida("Hacen falta tipo (texto) y solicitud (objeto).")
        if id_solicitud is not None and not isinstance(id_solicitud, str):
            raise PeticionInvalida("El campo id_solicitud debe ser texto.")
        try:
            return jsonify(rep.escribir(tipo, solicitud, id_solicitud))
        except ErrorNegocio as e:
            return _errorNegocio(e)
        except _ERRORES_ESCRITURA as e:
            return jsonify(e.cuerpo()), e.status

    @app.post("/leer")
    @firmada
    def leer():
        # Lectura. La puede contestar cualquier nodo que ya esté listo.
        if not nodo.estado.listo:
            return jsonify(error="no_listo"), 503
        d = _cuerpo()
        consulta, params = d.get("consulta"), d.get("params") or {}
        if not isinstance(consulta, str) or not isinstance(params, dict):
            raise PeticionInvalida("Hacen falta consulta (texto) y params (objeto).")
        seqMin = _entero(d, "seq_min", opcional=True)
        if d.get("exigir_primario") is True:
            # Lectura fuerte: solo la contesta un primario que ve a la mayoría. Por ejemplo, un
            # primario viejo que quedó aislado en la red ya no debe contestarla.
            if nodo.estado.rol != "primario":
                p = nodo.estado.primarioId if nodo.estado.rol == "replica" else None
                return jsonify(error="no_soy_primario", primario=p, epoca=alm.epoca()), 409
            if not veMayoria(nodo.estado.vivos, len(config.pares) + 1):
                return jsonify(error="sin_mayoria"), 503
        # Se toma antes de consultar: los datos que se regresan son por lo menos así de nuevos.
        confirmado = alm.seq_confirmado()
        if seqMin is not None and confirmado < seqMin:
            return jsonify(error="atrasado", seq_confirmado=confirmado), 409
        try:
            filas = alm.leer(lambda c: ejecutarConsulta(c, consulta, params))
        except ErrorNegocio as e:
            return _errorNegocio(e)
        except (sqlite3.InterfaceError, sqlite3.ProgrammingError) as e:
            raise PeticionInvalida(f"Parámetro inválido: {e}") from None
        return jsonify(filas=filas, seq_confirmado=confirmado)

    @app.post("/replicar")
    @firmada
    def replicar():
        # Aquí llegan las operaciones que manda el primario para que esta réplica las copie.
        d = _cuerpo()
        epoca, confirmado = _entero(d, "epoca"), _entero(d, "seq_confirmado")
        ops, primario = d.get("ops"), d.get("primario")
        if not isinstance(ops, list) or not all(isinstance(o, dict) for o in ops):
            raise PeticionInvalida("El campo ops debe ser una lista de operaciones.")
        try:
            return jsonify(rep.recibir(epoca, ops, confirmado,
                                       primario if isinstance(primario, int) else None))
        except EpocaVieja as e:
            return jsonify(e.cuerpo()), 409
        except (ValueError, KeyError, TypeError) as e:
            return jsonify(error="rechazada", mensaje=str(e)), 400

    @app.get("/log")
    @firmada
    def log():
        # Un nodo atrasado pide las operaciones desde cierto seq (por ejemplo /log?desde=120).
        try:
            desde = int(request.args.get("desde", ""))
        except ValueError:
            raise PeticionInvalida("El parámetro desde debe ser un número entero.") from None
        status, cuerpo = responderLog(alm, desde)
        return jsonify(cuerpo), status

    @app.get("/checkpoint")
    @firmada
    def checkpoint():
        # Copia completa de la base para un nodo tan atrasado que el log ya no le alcanza.
        status, cuerpo = responderCheckpoint(nodo.checkpoints)
        if isinstance(cuerpo, bytes):
            return Response(cuerpo, status=status, mimetype="application/octet-stream")
        return jsonify(cuerpo), status

    @app.get("/salud")
    def salud():
        return jsonify(g.salud())

    @app.get("/resumen")
    @firmada
    def resumen():
        return jsonify(alm.resumen())

    @app.post("/nueva_epoca")
    @firmada
    def nuevaEpoca():
        # Un nodo que quiere ser primario pide el voto de este.
        d = _cuerpo()
        p = Propuesta(_entero(d, "epoca"), _entero(d, "candidato"), _entero(d, "seq_confirmado"))
        return jsonify(aceptada=g.atenderNuevaEpoca(p))

    @app.post("/asumir")
    @firmada
    def asumir():
        # El primario actual le cede el puesto a este nodo.
        return jsonify(aceptada=g.atenderAsumir(_entero(_cuerpo(), "epoca")))

    return app


def main() -> None:
    config = cargarConfig(os.environ)
    app = crearApp(config, transporteHttp(config.claveHmac))
    # Se apaga el log de accesos de Werkzeug; si no, los heartbeats lo llenan de GET /salud cada segundo.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    obtenerRegistro(f"nodo-{config.nodoId}").info("API escuchando en 0.0.0.0:5000")
    app.run(host="0.0.0.0", port=5000, threaded=True)


if __name__ == "__main__":
    main()
