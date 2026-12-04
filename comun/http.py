"""HTTP entre servicios: el que manda firma la peticion y el que recibe revisa la firma.

O sea, si alguien de fuera le pega directo a un nodo sin la clave, se lleva un 401.
"""
import json
import time
from dataclasses import dataclass, field
from functools import wraps
from typing import Callable

import requests
from flask import jsonify, request

from comun.seguridad import firmar, verificarFirma


def parsearPares(texto: str) -> dict[str, str]:
    """Lee variables tipo NODOS o PARES.

    "1=http://a:5000,2=http://b:5000/" -> {"1": "http://a:5000", "2": "http://b:5000"}
    """
    pares = {}
    for item in texto.split(","):
        if item.strip():
            clave, url = item.split("=", 1)
            pares[clave.strip()] = url.strip().rstrip("/")
    return pares


class ErrorRed(Exception):
    """No se pudo conectar o se acabo el timeout. Es la unica que cuenta como falla en el circuit breaker."""


@dataclass
class RespuestaHttp:
    status: int
    cuerpo: dict
    # bytes tal cual -> solo se usan en GET /checkpoint, que regresa el archivo SQLite
    contenido: bytes = field(default=b"", compare=False, repr=False)


# Un transporte es cualquier funcion (metodo, urlBase, ruta, cuerpo, timeout) -> RespuestaHttp.
# En Docker es transporteHttp; como es solo una función, se puede cambiar por otra.
Transporte = Callable[[str, str, str, "dict | None", float], RespuestaHttp]


def transporteHttp(clave: bytes) -> Transporte:
    """El transporte de verdad: requests + cabeceras X-Ts y X-Firma."""
    def enviar(metodo, urlBase, ruta, cuerpo, timeout):
        datos = json.dumps(cuerpo).encode() if cuerpo is not None else b""
        ts = int(time.time())
        cabeceras = {"X-Ts": str(ts), "X-Firma": firmar(clave, metodo, ruta, datos, ts)}
        if cuerpo is not None:
            cabeceras["Content-Type"] = "application/json"
        try:
            r = requests.request(metodo, urlBase + ruta, data=datos,
                                 headers=cabeceras, timeout=timeout)
        except requests.RequestException as e:
            raise ErrorRed(str(e)) from e
        try:
            cuerpoResp = r.json() if r.content else {}
        except ValueError:
            cuerpoResp = {}
        if not isinstance(cuerpoResp, dict):
            cuerpoResp = {}
        return RespuestaHttp(r.status_code, cuerpoResp, r.content or b"")

    return enviar


def requerirFirma(clave: bytes):
    """Decorador para las rutas de los nodos -> sin firma valida responde 401."""
    def decorador(vista):
        @wraps(vista)
        def envoltura(*a, **k):
            ruta = request.full_path.rstrip("?")  # con la query string, o sea ?desde=10 tambien se firma
            try:
                ts = int(request.headers.get("X-Ts", ""))
            except ValueError:
                ts = None
            firma = request.headers.get("X-Firma", "")
            if ts is None or not verificarFirma(clave, request.method, ruta,
                                                 request.get_data(), ts, firma,
                                                 ahora=int(time.time())):
                return jsonify(error="firma_invalida"), 401
            return vista(*a, **k)
        return envoltura
    return decorador
