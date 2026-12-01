"""
Modelo de una operación (cada renglón del log de un nodo).

Las operaciones forman una cadena: cada una guarda un hash calculado con el hash de la anterior.
Por ejemplo, si alguien cambia la operación 10, los hashes de la 11 en adelante ya no coinciden.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, fields

# La operación 1 no tiene anterior, así que se usa este hash de 64 ceros.
HASH_INICIAL = "0" * 64


def calcularHash(seq: int, tipo: str, datos: dict, hashAnterior: str) -> str:
    """
    SHA-256 del texto "seq|tipo|datos|hash anterior".
    Los datos se pasan a JSON con las llaves ordenadas para que en todos los nodos salga igual.
    """
    cuerpo = f"{seq}|{tipo}|{json.dumps(datos, sort_keys=True, ensure_ascii=False)}|{hashAnterior}"
    return hashlib.sha256(cuerpo.encode("utf-8")).hexdigest()


@dataclass
class Operacion:
    """
    Una operación del log.
    Ojo con los nombres de los campos: viajan tal cual por la red y se guardan en disco.
    """

    seq: int
    epoca: int
    tipo: str
    datos: dict
    nivel: str
    estado: str
    id_solicitud: str | None
    ts: str
    hash: str = ""

    def aDict(self) -> dict:
        """Convierte la operación en diccionario para mandarla como JSON."""
        return asdict(self)

    @classmethod
    def deDict(cls, d: dict) -> "Operacion":
        """La reconstruye desde un diccionario; los campos que no conoce se ignoran."""
        return cls(**{f.name: d[f.name] for f in fields(cls) if f.name in d})
