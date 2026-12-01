"""Replicacion entre nodos: el primario escribe, manda su log a las replicas y espera ACKs.

Niveles de confirmacion (los decide el tipo de operacion, ver operaciones.NIVEL_POR_TIPO):
  inmediato      -> se responde en cuanto el primario la guarda (crear hilo, responder)
  mayoria        -> se responde hasta que la mayoria la tiene (tienda, usuarios, roles...)
  mayoria_sesion -> igual que mayoria; lo de "sesion" lo pone la app con seq_min (chat)

Hilos que arranca un Replicador (todos paran con detener()):
  - uno por cada par -> le manda el log cuando hay algo nuevo; si falla reintenta a los
    0.5, 1, 2 y 5 s
  - el pool de envio, para mandar a todos los pares al mismo tiempo en una escritura
  - un "liberador" por cada ResultadoDesconocido -> suelta el candado cuando la operacion por
    fin se confirma o cuando este nodo deja de ser primario
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from comun.http import ErrorRed, Transporte
from comun.registro import obtenerRegistro
from nodo.almacen import Almacen, HuecoEnLog
from nodo.config import Config
from nodo.modelo import Operacion
from nodo.operaciones import NIVEL_POR_TIPO, resolver

REINTENTOS_S = (0.5, 1.0, 2.0, 5.0)  # espera entre reintentos -> se queda en 5 s
SONDEO_S = 0.05
# Si 3 veces seguidas falta lo mismo y el primario no lo manda (porque ya lo borro de su log),
# o sea que hay que copiar el checkpoint completo.
HUECOS_PARA_RESINCRONIZAR = 3


@dataclass
class EstadoNodo:
    """Estado del nodo que comparten el replicador y el failover."""
    rol: str = "recuperando"            # recuperando -> replica -> (promoviendo -> primario)
    primarioId: int | None = None
    vivos: set[int] = field(default_factory=set)   # incluye a este mismo nodo
    infoPares: dict[int, dict] = field(default_factory=dict)
    listo: bool = False


# ---- excepciones (cada una trae su status y su cuerpo para servidor.py) ----

class NoSoyPrimario(Exception):
    """Llego una escritura a una replica -> 409 y se dice quien es el primario."""

    status = 409

    def __init__(self, primarioId: int | None, epoca: int | None = None):
        super().__init__(f"no soy primario; primario={primarioId}")
        self.primarioId = primarioId
        self.epoca = epoca

    def cuerpo(self) -> dict:
        return {"error": "no_soy_primario", "primario": self.primarioId, "epoca": self.epoca}


class SinMayoria(Exception):
    """El primario no ve a la mayoria -> mejor no escribir nada (503)."""

    status = 503

    def cuerpo(self) -> dict:
        return {"error": "sin_mayoria"}


class ResultadoDesconocido(Exception):
    """Se guardo en el primario pero no llegaron los ACKs a tiempo. Puede que si se confirme despues."""

    status = 503

    def __init__(self, id_solicitud: str | None):
        super().__init__(f"resultado desconocido de {id_solicitud}")
        self.id_solicitud = id_solicitud

    def cuerpo(self) -> dict:
        return {"resultado": "desconocido", "id_solicitud": self.id_solicitud}


class Ocupado(Exception):
    """No se pudo tomar el candado de escritura a tiempo."""

    status = 503

    def cuerpo(self) -> dict:
        return {"error": "ocupado"}


class EpocaVieja(Exception):
    """Un primario viejo intento replicar -> se le contesta con la epoca actual para que se retire."""

    status = 409

    def __init__(self, epocaActual: int, primarioId: int | None):
        super().__init__(f"época vieja; la actual es {epocaActual}")
        self.epocaActual = epocaActual
        self.primarioId = primarioId

    def cuerpo(self) -> dict:
        return {"error": "epoca_vieja", "epoca": self.epocaActual, "primario": self.primarioId}


def veMayoria(vivos: set[int], n: int = 3) -> bool:
    """Con 3 nodos hacen falta 2; con 4 hacen falta 3."""
    return len(vivos) > n // 2


def _ahoraUtc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- replicador ----

class Replicador:
    def __init__(self, almacen: Almacen, config: Config, estado: EstadoNodo,
                 transporte: Transporte, reloj: Callable[[], float] = time.monotonic,
                 checkpoints=None):
        self.almacen = almacen
        # despues de cada registrar() se le avisa al gestor de checkpoints (talVezCrear)
        self.checkpoints = checkpoints
        # recibir() lo prende cuando el log de aqui ya no cuadra con el del primario o le falta algo
        # que el primario ya no tiene. El failover lo ve y llama recuperacion.reconciliar.
        self.necesitaResincronizar = threading.Event()
        self._huecos = (None, 0)
        self.config = config
        self.estado = estado
        self.transporte = transporte
        self.reloj = reloj
        self.registro = obtenerRegistro(f"nodo-{config.nodoId}")
        # una escritura a la vez. El failover tambien lo toma durante un traspaso
        self.candado = threading.Lock()
        # para cambiar rol/epoca/primario sin que se crucen. Ojo: nunca se llama a la red con este tomado
        self.candadoRol = threading.Lock()
        self._recepcion = threading.Lock()
        # el failover lo usa para esperar a que acabe un recibir() antes de aceptar otra epoca.
        # Orden de los candados: primero candadoRecepcion, luego candadoRol (si no, deadlock)
        self.candadoRecepcion = self._recepcion
        self._cond = threading.Condition()       # despierta a quien espera ACKs o confirmaciones
        self._parar = threading.Event()
        pares = list(config.pares)
        # se empieza desde lo confirmado; lo pendiente se vuelve a mandar y la replica lo checa por hash
        inicio = almacen.seq_confirmado() + 1
        self._siguiente = dict.fromkeys(pares, inicio)
        self._acks = dict.fromkeys(pares, 0)
        # cuantos ACKs hacen falta (aparte del mio) -> 1 con 3 nodos, 2 con 4 nodos
        self._acksMayoria = (len(pares) + 1) // 2
        self._confEnviado = dict.fromkeys(pares, 0)
        self._candadosPar = {p: threading.Lock() for p in pares}
        self._eventos = {p: threading.Event() for p in pares}
        self._hilos: list[threading.Thread] = []
        self._liberadores: list[threading.Thread] = []
        self._pool = ThreadPoolExecutor(max_workers=max(1, len(pares)),
                                        thread_name_prefix=f"replicador-{config.nodoId}-envio")

    # ---- escritura (solo en el primario) ----
    def escribir(self, tipo: str, solicitud: dict, id_solicitud: str | None) -> dict:
        """Toda escritura de la app pasa por aqui. Los pasos van numerados abajo."""
        # 1. si ya habia llegado esta misma solicitud, se regresa lo de la vez pasada
        if id_solicitud is not None:
            previa = self.almacen.buscarPorIdSolicitud(id_solicitud)
            if previa is not None:
                return self._resultadoPrevio(previa)
        # 2. hay que ser primario y ver a la mayoria
        self._exigirPrimario()
        if not veMayoria(self.estado.vivos, len(self.config.pares) + 1):
            raise SinMayoria()
        # 3. una escritura a la vez
        if not self.candado.acquire(timeout=self.config.timeoutAckS):
            raise Ocupado()
        liberar = True
        try:
            # mientras esperaba el candado pudo cambiar el rol o llegar otra vez el mismo id_solicitud,
            # entonces se revisa de nuevo. Rol y epoca se leen juntos para que no se cuele una epoca nueva
            with self.candadoRol:
                self._exigirPrimario()
                epoca = self.almacen.epoca()
            if id_solicitud is not None:
                previa = self.almacen.buscarPorIdSolicitud(id_solicitud)
                if previa is not None:
                    self.candado.release()
                    liberar = False
                    return self._resultadoPrevio(previa)
            # 4. resolver -> validar y calcular ids nuevos (por eso va dentro del candado)
            ahora = _ahoraUtc()
            res = self.almacen.leer(lambda c: resolver(c, tipo, solicitud, ahora))
            if not res.registrar:
                return {"seq": None, "datos": res.datos, "estado": "confirmada"}
            # 5. guardar en el log local y avisar a los hilos que mandan a las replicas
            nivel = NIVEL_POR_TIPO[tipo]
            op = Operacion(seq=self.almacen.ultimoSeq() + 1, epoca=epoca, tipo=tipo,
                           datos=res.datos, nivel=nivel, estado="pendiente",
                           id_solicitud=id_solicitud, ts=ahora)
            self.almacen.registrar(op)
            self._talVezCheckpoint(op.seq)
            self._despertar()
            # 6. esperar segun el nivel
            if nivel == "inmediato":
                return {"seq": op.seq, "datos": op.datos, "estado": "aplicada"}
            # de aqui en adelante el candado solo se suelta cuando la operacion quede confirmada
            liberar = False
            try:
                ok = self._enviarYEsperar(op.seq)
            except BaseException:
                self._lanzarLiberador(op.seq)
                raise
            if ok and not self._puedePropagar(op.epoca):
                # me retire mientras esperaba -> ese ACK ya no vale en la epoca nueva
                self.registro.info("seq %d: dejé de ser primario de la época %d antes de confirmar",
                                   op.seq, op.epoca)
                ok = False
            if ok:
                try:
                    self._confirmar(op.seq)
                finally:
                    self.candado.release()
                return {"seq": op.seq, "datos": op.datos, "estado": "confirmada"}
            self.registro.info("seq %d (%s) sin ACK en %.1f s: resultado desconocido; candado retenido",
                               op.seq, id_solicitud, self.config.timeoutAckS)
            self._lanzarLiberador(op.seq)
            raise ResultadoDesconocido(id_solicitud)
        finally:
            if liberar:
                self.candado.release()

    def _exigirPrimario(self) -> None:
        if self.estado.rol != "primario":
            # si estoy "promoviendo", primarioId todavia soy yo -> no tiene caso redirigir a mi mismo
            raise NoSoyPrimario(self.estado.primarioId if self.estado.rol == "replica" else None,
                                self.almacen.epoca())

    def _resultadoPrevio(self, op: Operacion) -> dict:
        # respuesta para una solicitud repetida (doble clic, reintento de la app)
        if op.estado == "confirmada" or self.almacen.seq_confirmado() >= op.seq:
            return {"seq": op.seq, "datos": op.datos, "estado": "confirmada"}
        if op.nivel == "inmediato":
            return {"seq": op.seq, "datos": op.datos, "estado": "aplicada"}
        if self._esperar(lambda: self.almacen.seq_confirmado() >= op.seq):
            return {"seq": op.seq, "datos": op.datos, "estado": "confirmada"}
        raise ResultadoDesconocido(op.id_solicitud)

    def _enviarYEsperar(self, seq: int) -> bool:
        # manda a todos los pares en paralelo y espera los ACKs de la mayoria (max timeoutAckS)
        for par in self.config.pares:
            self._pool.submit(self.propagarA, par)
        return self._esperar(
            lambda: sum(a >= seq for a in self._acks.values()) >= self._acksMayoria)

    def _esperar(self, condicion: Callable[[], bool]) -> bool:
        # espera hasta que condicion() sea True o se acabe el tiempo
        limite = self.reloj() + self.config.timeoutAckS
        with self._cond:
            while not condicion():
                restante = limite - self.reloj()
                if restante <= 0 or self._parar.is_set():
                    return False
                self._cond.wait(min(restante, SONDEO_S))
            return True

    def _confirmar(self, seq: int) -> bool:
        """Confirma hasta seq. Regresa True si seq_confirmado si avanzo."""
        antes = self.almacen.seq_confirmado()
        self.almacen.confirmarHasta(seq)
        avanzo = self.almacen.seq_confirmado() > antes
        with self._cond:
            self._cond.notify_all()
        if avanzo:
            self._despertar()  # para que las replicas se enteren del nuevo seq_confirmado
        return avanzo

    def _lanzarLiberador(self, seq: int) -> None:
        # hilo que suelta el candado mas tarde (ver la explicacion de hasta arriba)
        def liberar():
            try:
                while not self._parar.is_set():
                    if self.almacen.seq_confirmado() >= seq:
                        self.registro.info("seq %d confirmada tarde; candado liberado", seq)
                        break
                    if self.estado.rol != "primario":
                        self.registro.info("seq %d sigue pendiente y ya no soy primario; candado liberado",
                                           seq)
                        break
                    self._parar.wait(SONDEO_S)
            finally:
                self.candado.release()
        h = threading.Thread(target=liberar, name=f"replicador-{self.config.nodoId}-liberador",
                             daemon=True)
        self._liberadores = [x for x in self._liberadores if x.is_alive()]
        self._liberadores.append(h)
        h.start()

    # ---- recepcion (en las replicas) ----
    def recibir(self, epoca: int, ops: list[dict], seq_confirmado: int,
                primario: int | None = None) -> dict:
        """Llegan operaciones del primario. Se guardan en orden y se contesta con un ACK.

        `primario` es el id del nodo que manda (el primario de esa epoca).
        """
        with self._recepcion:
            actual = self.almacen.epoca()
            if epoca < actual:
                raise EpocaVieja(actual, self.estado.primarioId)
            if epoca > actual:
                with self.candadoRol:
                    # primero el rol y luego la epoca -> nunca hay un "primario" con la epoca nueva
                    retiro = self.estado.rol in ("primario", "promoviendo")
                    if retiro:
                        # alguien replica con epoca mayor = hay un primario mas nuevo, yo me hago a un lado
                        self.estado.rol = "replica"
                    self.almacen.fijarEpoca(epoca)
                    self.estado.primarioId = primario if isinstance(primario, int) else None
                    if retiro:
                        self.registro.info("me retiro: época %d recibida de nodo-%s al replicar",
                                           epoca, primario)
            for d in ops:
                op = Operacion.deDict(d)
                try:
                    nueva = self.almacen.registrar(op)
                except HuecoEnLog as e:
                    ultimo = self.almacen.ultimoSeq()
                    self.almacen.confirmarHasta(min(seq_confirmado, ultimo))
                    self.registro.info("hueco: tengo seq %d y llegó %d; pido desde %d",
                                       ultimo, op.seq, e.desde)
                    self._anotarHueco(e.desde)
                    return {"ack": ultimo, "falta_desde": e.desde}
                except ValueError as e:
                    self.registro.info("operación rechazada: %s", e)
                    self.necesitaResincronizar.set()
                    raise
                if nueva:
                    self._talVezCheckpoint(op.seq)
                elif op.hash:
                    propio = self.almacen.hashDe(op.seq)
                    if propio is not None and propio != op.hash:
                        self.registro.info("seq %d ya existe con otro hash: log divergente", op.seq)
                        self.necesitaResincronizar.set()
                        raise ValueError(f"seq {op.seq} ya existe con otro hash (log divergente)")
            self._huecos = (None, 0)
            ultimo = self.almacen.ultimoSeq()
            self.almacen.confirmarHasta(min(seq_confirmado, ultimo))
            return {"ack": ultimo}

    def _anotarHueco(self, desde: int) -> None:
        # cuenta cuantas veces seguidas falta lo mismo
        previo, n = self._huecos
        n = n + 1 if previo == desde else 1
        self._huecos = (desde, n)
        if n == HUECOS_PARA_RESINCRONIZAR:
            self.registro.info("hueco desde seq %d sin llenar %d veces: hay que resincronizar", desde, n)
            self.necesitaResincronizar.set()

    def _talVezCheckpoint(self, seq: int) -> None:
        """Le avisa al gestor de checkpoints. Si falla, solo se anota en el log y se sigue."""
        if self.checkpoints is None:
            return
        try:
            ruta = self.checkpoints.talVezCrear(seq)
        except Exception as e:
            self.registro.info("no se pudo crear el checkpoint en seq %d: %r", seq, e)
            return
        if ruta is not None:
            self.registro.info("checkpoint %s creado", ruta.name)

    # ---- propagacion (primario -> replicas) ----
    def propagarA(self, parId: int) -> bool:
        """Le manda al par todo lo que le falta, de 500 en 500. True si quedo al dia."""
        url = self.config.pares[parId]
        with self._candadosPar[parId]:
            # la epoca se toma al entrar, asi un primario que se retira a la mitad no manda su log
            # con la epoca nueva. "promoviendo" tambien puede mandar (lo usa la promocion)
            epoca = self.almacen.epoca()
            ackPrevio = None
            while not self._parar.is_set():
                if not self._puedePropagar(epoca):
                    return False
                desde = self._siguiente[parId]
                ops = self.almacen.logDesde(desde)
                confirmado = self.almacen.seq_confirmado()
                cuerpo = {"epoca": epoca, "ops": [o.aDict() for o in ops],
                          "seq_confirmado": confirmado, "primario": self.config.nodoId}
                try:
                    r = self.transporte("POST", url, "/replicar", cuerpo, self.config.timeoutAckS)
                except ErrorRed:
                    return False
                if r.status == 409 and r.cuerpo.get("error") == "epoca_vieja":
                    self._retirarse(r.cuerpo.get("epoca"), r.cuerpo.get("primario"), parId, epoca)
                    return False
                if r.status != 200 or not isinstance(r.cuerpo.get("ack"), int):
                    self.registro.info("nodo-%d rechazó la replicación (%d): %s",
                                       parId, r.status, r.cuerpo)
                    return False
                if not self._puedePropagar(epoca):
                    return False   # me retire mientras iba la peticion -> el ACK no cuenta
                # solo cuenta lo que yo le mande. Si contesta un ACK mas alto (ej. no le mande nada)
                # no confirma cosas que no salieron de aqui
                ack = min(r.cuerpo["ack"], ops[-1].seq if ops else desde - 1)
                self._confEnviado[parId] = confirmado
                self._siguiente[parId] = r.cuerpo.get("falta_desde", ack + 1)
                self._anotarAck(parId, ack)
                if ack >= self.almacen.ultimoSeq():
                    return True
                if ackPrevio is not None and ack <= ackPrevio:
                    self.registro.info("nodo-%d no avanza de seq %d", parId, ack)
                    return False
                ackPrevio = ack
            return False

    def _puedePropagar(self, epoca: int) -> bool:
        # sigo siendo primario (o promoviendo) en la misma epoca?
        return self.estado.rol in ("primario", "promoviendo") and self.almacen.epoca() == epoca

    def _retirarse(self, epoca, primario, parId: int, epocaEnviada: int) -> None:
        """Un par contesto epoca_vieja -> hay un primario mas nuevo y este deja de serlo."""
        if not isinstance(epoca, int) or epoca <= epocaEnviada:
            return
        with self.candadoRol:
            retiro = self.estado.rol in ("primario", "promoviendo")
            if retiro:
                self.estado.rol = "replica"          # igual que en recibir: rol antes que epoca
            if epoca > self.almacen.epoca():
                self.almacen.fijarEpoca(epoca)
                self.estado.primarioId = primario if isinstance(primario, int) else None
            if retiro:
                self.registro.info("me retiro: época %d vista en nodo-%d (409 al replicar)",
                                   epoca, parId)

    def _anotarAck(self, parId: int, ack: int) -> None:
        with self._cond:
            self._acks[parId] = ack
            self._cond.notify_all()
            # lo que ya tiene la mayoria = el k-esimo ACK mas alto (k = _acksMayoria) + el mio
            mayoria = sorted(self._acks.values(), reverse=True)[self._acksMayoria - 1]
        if self.estado.rol == "primario" and mayoria > self.almacen.seq_confirmado():
            self._confirmar(mayoria)

    def _hayQueEnviar(self, parId: int) -> bool:
        # le falta alguna operacion o no sabe el ultimo seq_confirmado
        return (self._siguiente[parId] <= self.almacen.ultimoSeq()
                or self._confEnviado[parId] < self.almacen.seq_confirmado())

    def _despertar(self) -> None:
        for ev in self._eventos.values():
            ev.set()

    def _bucle(self, parId: int) -> None:
        # hilo de un par: duerme hasta que haya algo que mandar; si falla espera mas cada vez
        evento = self._eventos[parId]
        fallos = 0
        while not self._parar.is_set():
            if fallos == 0:
                evento.wait()
            else:
                self._parar.wait(REINTENTOS_S[min(fallos, len(REINTENTOS_S)) - 1])
            if self._parar.is_set():
                break
            evento.clear()
            if self.estado.rol != "primario" or not self._hayQueEnviar(parId):
                fallos = 0
                continue
            try:
                ok = self.propagarA(parId)
            except Exception as e:  # que un error raro no mate el hilo
                self.registro.info("error propagando a nodo-%d: %r", parId, e)
                ok = False
            if ok:
                if fallos:
                    self.registro.info("nodo-%d al día (seq %d)", parId, self._acks[parId])
                fallos = 0
            else:
                fallos += 1

    def iniciarHilos(self) -> None:
        if self._hilos:
            return
        for par in self.config.pares:
            h = threading.Thread(target=self._bucle, args=(par,), daemon=True,
                                 name=f"replicador-{self.config.nodoId}-a-{par}")
            self._hilos.append(h)
            h.start()
        self._despertar()  # al arrancar se pone al dia a los pares

    def detener(self) -> None:
        self._parar.set()
        self._despertar()
        with self._cond:
            self._cond.notify_all()
        for h in self._hilos + self._liberadores:
            h.join(timeout=10)
        self._pool.shutdown(wait=True, cancel_futures=True)

    # ---- usado por el failover ----
    def reconfirmarTrasPromocion(self) -> None:
        """Al volverse primario: manda el log a los vivos y, si la mayoria queda al dia, confirma todo."""
        ultimo = self.almacen.ultimoSeq()
        with self._cond:
            for par in self._acks:          # los ACKs de cuando era primario antes ya no valen
                self._acks[par] = 0
        alDia = []
        for par in sorted(self.estado.vivos - {self.config.nodoId}):
            if par not in self._siguiente:
                continue
            with self._candadosPar[par]:
                # desde lo confirmado; si le falta algo de antes, el par contesta falta_desde
                self._siguiente[par] = self.almacen.seq_confirmado() + 1
            if self.propagarA(par) and self._acks[par] >= ultimo:
                alDia.append(par)
            if len(alDia) >= self._acksMayoria:
                self.almacen.confirmarHasta(ultimo)
                with self._cond:
                    self._cond.notify_all()
                self.registro.info("promoción: log reconfirmado hasta seq %d con %s", ultimo,
                                   ", ".join(f"nodo-{a}" for a in alDia))
                self._despertar()
                return
        self.registro.info("promoción: ningún par confirmó el log hasta seq %d", ultimo)
