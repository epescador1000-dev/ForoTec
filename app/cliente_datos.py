"""Cliente que usa la app para hablar con los nodos de datos.

Sabe quién es el primario (y lo vuelve a buscar si cambia), manda las escrituras al primario
y reparte las lecturas entre los nodos según el modo de consistencia que se pida.
"""
import random
import threading
import time

from comun.circuit_breaker import CircuitBreaker, CircuitoAbierto
from comun.http import ErrorRed, RespuestaHttp, Transporte, parsearPares, transporteHttp

TIMEOUT_SALUD = 0.5
TIMEOUT_ESCRITURA = 6.0
TIMEOUT_LECTURA = 3.0
ESPERA_REINTENTO = 1.0
# fuerte: solo el primario. eventual: cualquier nodo. sesion: cualquier nodo que ya tenga seq_min.
MODOS = ("fuerte", "eventual", "sesion")


class ServicioDegradado(Exception):
    """El clúster no puede atender: no hay mayoría, no se encuentra primario o los circuitos están abiertos."""

    def __init__(self, mensaje: str = "Servicio degradado"):
        super().__init__(mensaje)
        self.mensaje = mensaje


class ResultadoIncierto(Exception):
    """No se sabe si la escritura se guardó.

    Volver a intentar con el mismo id_solicitud no duplica nada, porque el nodo lo reconoce.
    """

    def __init__(self, id_solicitud: str):
        super().__init__(f"Resultado incierto para {id_solicitud}")
        self.id_solicitud = id_solicitud


class ErrorDatos(Exception):
    """Error de reglas de negocio que regresó un nodo (400, 403, 404, 409, etc.)."""

    def __init__(self, status: int, codigo: str, mensaje: str = ""):
        super().__init__(f"{status} {codigo}: {mensaje}")
        self.status, self.codigo, self.mensaje = status, codigo, mensaje


class _Transitorio(Exception):
    """Falla que se puede reintentar. `enviado` dice si la petición alcanzó a salir hacia el nodo."""

    def __init__(self, enviado: bool):
        super().__init__()
        self.enviado = enviado


class _Redirigir(Exception):
    """El nodo ya no es primario y avisa quién lo es ahora."""

    def __init__(self, primario):
        super().__init__()
        self.primario = primario


class _SinMayoria(Exception):
    """El nodo rechazó la escritura antes de guardarla porque no ve a la mayoría."""


class ClienteDatos:
    """Un objeto por réplica de la app. Tiene un circuit breaker por cada nodo."""

    def __init__(self, nodos: dict[int, str], transporte: Transporte, reloj=time.monotonic,
                 *, dormir=time.sleep, azar=None):
        self.nodos = dict(nodos)
        self._t = transporte
        self._dormir = dormir
        self._azar = azar or (lambda ids: random.sample(list(ids), len(ids)))
        self.circuitos = {n: CircuitBreaker(5, 10.0, reloj) for n in self.nodos}
        self._primario: int | None = None
        self._lock = threading.Lock()

    @classmethod
    def desdeEntorno(cls, env) -> "ClienteDatos":
        """Crea el cliente con las variables NODOS ("1=http://nodo-1:5000,2=...") y CLAVE_HMAC."""
        nodos = {int(n): url for n, url in parsearPares(env["NODOS"]).items()}
        return cls(nodos, transporteHttp(env["CLAVE_HMAC"].encode()))

    # Llamada básica a un nodo
    def _llamar(self, nodo: int, metodo: str, ruta: str, cuerpo, timeout) -> RespuestaHttp:
        """Llama al nodo a través de su circuit breaker. Solo los errores de red cuentan como falla."""
        return self.circuitos[nodo].llamar(
            self._t, metodo, self.nodos[nodo], ruta, cuerpo, timeout)

    # Búsqueda del primario
    def primario(self) -> int:
        """Id del primario. Si no está guardado, pregunta /salud a todos y elige el de época mayor."""
        with self._lock:
            if self._primario is not None:
                return self._primario
        mejor = None
        for nodo in self.nodos:
            try:
                r = self._llamar(nodo, "GET", "/salud", None, TIMEOUT_SALUD)
            except (ErrorRed, CircuitoAbierto):
                continue
            if r.status != 200 or r.cuerpo.get("rol") != "primario":
                continue
            epoca = r.cuerpo.get("epoca", 0)
            if mejor is None or epoca > mejor[0]:
                mejor = (epoca, nodo)
        if mejor is None:
            raise ServicioDegradado("No hay un primario disponible")
        with self._lock:
            self._primario = mejor[1]
        return mejor[1]

    def _fijarPrimario(self, nodo) -> None:
        with self._lock:
            self._primario = nodo if nodo in self.nodos else None

    # Escrituras
    def escribir(self, tipo: str, solicitud: dict, id_solicitud: str) -> dict:
        """Manda una operación al primario. Se reintenta una sola vez, después de esperar 1 s."""
        cuerpo = {"tipo": tipo, "solicitud": solicitud, "id_solicitud": id_solicitud}
        try:
            return self._intentoEscritura(cuerpo)
        except _Transitorio as primero:
            enviado = primero.enviado
        self._dormir(ESPERA_REINTENTO)
        self._fijarPrimario(None)
        try:
            return self._intentoEscritura(cuerpo)
        except _Transitorio as segundo:
            enviado = enviado or segundo.enviado
        except ServicioDegradado:
            # Si el primer intento alcanzó a llegar, la escritura pudo haberse confirmado.
            if enviado:
                raise ResultadoIncierto(id_solicitud) from None
            raise
        if not enviado:
            raise ServicioDegradado("Nodos no disponibles (circuitos abiertos)")
        raise ResultadoIncierto(id_solicitud)

    def _intentoEscritura(self, cuerpo: dict) -> dict:
        """Un intento de escritura. Si el nodo ya no es primario, se sigue su redirección una vez.

        Cuando llega sin_mayoria puede ser que el primario guardado sea uno viejo que quedó
        aislado en la red de replicación, mientras los otros dos ya eligieron a otro. Por eso se
        olvida el primario guardado, se busca otra vez con /salud y, si aparece uno distinto, se
        reintenta con él. sin_mayoria se responde antes de guardar, así que no se duplica nada.
        """
        nodo = self.primario()
        try:
            return self._enviarEscritura(nodo, cuerpo)
        except _Redirigir as red:
            self._fijarPrimario(red.primario)
        except _SinMayoria:
            self._fijarPrimario(None)
            if self.primario() == nodo:
                raise ServicioDegradado("Sin mayoría de nodos") from None
        try:
            return self._enviarEscritura(self.primario(), cuerpo)
        except _Redirigir:
            self._fijarPrimario(None)
            raise ServicioDegradado("El primario no se estabiliza") from None
        except _SinMayoria:
            self._fijarPrimario(None)
            raise ServicioDegradado("Sin mayoría de nodos") from None

    def _enviarEscritura(self, nodo: int, cuerpo: dict) -> dict:
        """Hace el POST /escribir y traduce la respuesta del nodo a excepciones."""
        try:
            r = self._llamar(nodo, "POST", "/escribir", cuerpo, TIMEOUT_ESCRITURA)
        except ErrorRed:
            raise _Transitorio(True) from None
        except CircuitoAbierto:
            raise _Transitorio(False) from None
        c = r.cuerpo
        if r.status == 200:
            return c
        if r.status == 409 and c.get("error") == "no_soy_primario":
            raise _Redirigir(c.get("primario"))
        if r.status == 503:
            if c.get("error") == "sin_mayoria":
                raise _SinMayoria()
            raise _Transitorio(True)  # otro 503 (ocupado, error desconocido)
        if r.status >= 500:
            raise _Transitorio(True)
        raise ErrorDatos(r.status, str(c.get("error", "error")), str(c.get("mensaje", "")))

    # Lecturas
    def leer(self, consulta: str, params: dict, modo: str,
             seqMin: int = 0) -> tuple[list[dict], int]:
        """Regresa (filas, seq_confirmado del nodo que contestó)."""
        if modo not in MODOS:
            raise ValueError(f"modo de lectura desconocido: {modo}")
        if modo == "fuerte":
            return self._leerPrimario(consulta, params, seqMin)
        cuerpo = {"consulta": consulta, "params": params}
        if modo == "sesion" and seqMin:
            cuerpo["seq_min"] = seqMin
        vivos = [n for n in self.nodos if self.circuitos[n].estado != "abierto"]
        for nodo in self._azar(vivos):
            r = self._leerNodo(nodo, cuerpo)
            if r is not None:
                return r
        if modo == "sesion":
            return self._leerPrimario(consulta, params, seqMin)
        raise ServicioDegradado("Ningún nodo pudo atender la lectura")

    def _leerPrimario(self, consulta, params, seqMin):
        # Con exigir_primario el nodo contesta 409 si ya no es primario o 503 si no ve mayoría.
        # En los dos casos se olvida el primario guardado y se vuelve a buscar.
        cuerpo = {"consulta": consulta, "params": params, "exigir_primario": True}
        if seqMin:
            cuerpo["seq_min"] = seqMin
        for _ in range(2):
            nodo = self.primario()
            r = self._leerNodo(nodo, cuerpo)
            if r is not None:
                return r
            self._fijarPrimario(None)
        raise ServicioDegradado("El primario no pudo atender la lectura")

    def _leerNodo(self, nodo: int, cuerpo: dict):
        """(filas, seq) si el nodo contestó bien; None si hay que probar con otro nodo."""
        try:
            r = self._llamar(nodo, "POST", "/leer", cuerpo, TIMEOUT_LECTURA)
        except (ErrorRed, CircuitoAbierto):
            return None
        c = r.cuerpo
        if r.status == 200:
            return c.get("filas", []), c.get("seq_confirmado", 0)
        if r.status >= 500 or (r.status == 409 and c.get("error") in ("atrasado",
                                                                       "no_soy_primario")):
            return None
        raise ErrorDatos(r.status, str(c.get("error", "error")), str(c.get("mensaje", "")))
