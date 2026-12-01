"""Configuración de los logs con el formato `2026-11-30 12:00:00 [componente] mensaje`."""
import logging
import sys

_FORMATO = "%(asctime)s [%(name)s] %(message)s"
_FECHA = "%Y-%m-%d %H:%M:%S"


def obtenerRegistro(componente: str) -> logging.Logger:
    """Regresa el logger de un componente (app-1, nodo-2, auth...), que escribe en la salida estándar.

    Así sus mensajes se pueden ver con docker logs.
    """
    logger = logging.getLogger(componente)
    if not logger.handlers:  # si ya se configuró, no se agrega otro handler (evita líneas repetidas)
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_FORMATO, _FECHA))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
