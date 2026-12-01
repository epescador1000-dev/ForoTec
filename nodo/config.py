"""
Configuración de un nodo de datos.
Se lee de las variables de entorno que pone docker-compose.yml.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from comun.http import parsearPares


@dataclass(frozen=True)
class Config:
    """
    Valores del nodo. Los que terminan en S están en segundos; por ejemplo heartbeatS = 1.0
    quiere decir un heartbeat por segundo.
    """

    nodoId: int
    pares: dict[int, str]
    dirDatos: Path
    claveHmac: bytes
    heartbeatS: float = 1.0
    fallosCaido: int = 3
    timeoutPingS: float = 0.5
    timeoutAckS: float = 2.0
    checkpointCada: int = 200
    checkpointsGuardados: int = 2
    prioridad: tuple = (1, 2, 3)   # orden para elegir primario; cargarConfig la calcula con los ids


def cargarConfig(env: Mapping[str, str]) -> Config:
    """
    Arma la configuración con NODE_ID, PARES, DIR_DATOS y CLAVE_HMAC.
    Por ejemplo, con NODE_ID=2 y pares 1 y 3, la prioridad queda (1, 2, 3).
    """
    nodoId = int(env["NODE_ID"])
    pares = {int(k): u for k, u in parsearPares(env.get("PARES", "")).items()}
    return Config(
        nodoId=nodoId,
        pares=pares,
        dirDatos=Path(env.get("DIR_DATOS", "/data")),
        claveHmac=env["CLAVE_HMAC"].encode(),
        prioridad=tuple(sorted({nodoId, *pares})),
    )
