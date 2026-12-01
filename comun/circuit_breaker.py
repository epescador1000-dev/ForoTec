"""Circuit breaker.

cerrado -> todo normal. Despues de 5 fallas seguidas pasa a abierto -> ya ni lo intenta,
falla al instante con CircuitoAbierto. A los 10 s pasa a semiabierto -> deja pasar un intento:
si sale bien se cierra, si falla se vuelve a abrir.
"""
import threading
import time


class CircuitoAbierto(Exception):
    """Se lanza en vez de llamar cuando el circuito esta abierto."""


class CircuitBreaker:
    """Uno por destino (un nodo, auth). El reloj se puede cambiar en las pruebas."""

    def __init__(self, fallosMax=5, abiertoS=10.0, reloj=time.monotonic):
        self._fallosMax = fallosMax
        self._abiertoS = abiertoS
        self._reloj = reloj
        self._fallos = 0
        self._abiertoDesde = None
        self._lock = threading.Lock()

    @property
    def estado(self) -> str:
        with self._lock:
            return self._estado()

    def _estado(self) -> str:
        # sin el candado, quien la llama ya lo tiene
        if self._abiertoDesde is None:
            return "cerrado"
        if self._reloj() - self._abiertoDesde >= self._abiertoS:
            return "semiabierto"
        return "abierto"

    def llamar(self, fn, *a, **k):
        """Llama fn(*a, **k) contando fallas. Si esta abierto ni la llama."""
        with self._lock:
            if self._estado() == "abierto":
                raise CircuitoAbierto()
        try:
            resultado = fn(*a, **k)
        except Exception:
            with self._lock:
                self._fallos += 1
                if self._abiertoDesde is not None or self._fallos >= self._fallosMax:
                    self._abiertoDesde = self._reloj()  # se abre, o se vuelve a abrir si venia de semiabierto
            raise
        with self._lock:
            self._fallos = 0
            self._abiertoDesde = None
        return resultado
