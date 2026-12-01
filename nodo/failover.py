"""Heartbeats y failover: quien es primario y que pasa cuando se cae.

La idea: cada segundo cada nodo le hace ping (/salud) a los otros. Si el primario no contesta
3 veces seguidas se da por caido, y el siguiente en la lista de prioridad (1, 2, 3) propone una
epoca nueva. Si la mayoria acepta, se vuelve primario. Cuando un nodo de mas prioridad regresa,
el primario actual se pone al dia con el y le "traspasa" el puesto.

Reglas de candados (aqui es donde mas facil sale un deadlock, ojo):
  - self._mutex es el mismo candadoRol del replicador. Protege rol/epoca/primario y solo se
    toma un ratito. NUNCA se llama a la red con el tomado, porque el otro nodo puede estar
    llamandonos al mismo tiempo.
  - Orden: primero candadoRecepcion y luego _mutex (igual que en Replicador.recibir).
  - Al retirarse, primero cambia el rol y luego la epoca -> nunca hay un "primario" con la epoca nueva.
  - Mientras se propone una epoca (rol "promoviendo") no se guarda hasta que la mayoria acepta,
    asi ningun heartbeat anda contando una epoca que no se aprobo.
  - En el traspaso el rol deja de ser "primario" antes de tomar el candado de escritura, para que
    un liberador que este esperando ese cambio lo suelte.

Hilos (todos paran con detener()): el del heartbeat, el pool de pings, uno por cada auditoria
de cambio de rol y, maximo uno a la vez, el que le empuja el log al nodo de prioridad que regreso.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Callable

from comun.http import ErrorRed, Transporte
from comun.registro import obtenerRegistro
from nodo.almacen import Almacen, HuecoEnLog
from nodo.config import Config
from nodo.modelo import Operacion
from nodo.replicacion import EstadoNodo, Replicador, veMayoria  # noqa: F401 (servidor la importa de aquí)

BLOQUE_LOG = 500   # operaciones por cada GET /log


# ---- funciones sin estado (faciles de probar) ----

def siguientePrimario(vivos: set[int], prioridad: tuple[int, ...]) -> int | None:
    """El primero de la lista de prioridad que siga vivo."""
    for n in prioridad:
        if n in vivos:
            return n
    return None


@dataclass(frozen=True)
class Propuesta:
    """Lo que manda un candidato: 'quiero ser primario en esta epoca y tengo hasta este seq'."""

    epoca: int
    candidato: int
    seq_confirmado: int

    def aDict(self) -> dict:
        return asdict(self)


def _masPrioritario(a: int, b: int | None, prioridad: tuple) -> bool:
    # a va antes que b en la lista? (si b no existe, si)
    if a not in prioridad:
        return False
    if b is None or b not in prioridad:
        return True
    return prioridad.index(a) < prioridad.index(b)


def aceptarEpoca(miEpoca: int, miSeqConfirmado: int, p: Propuesta, primarioActual: int | None,
                  primarioVivo: bool, prioridad: tuple) -> bool:
    """Se acepta la propuesta si: la epoca es mayor, el candidato no va atrasado y,
    si el primario de ahora sigue vivo, el candidato tiene mas prioridad que el.
    """
    return (p.epoca > miEpoca
            and p.seq_confirmado >= miSeqConfirmado
            and (not primarioVivo or _masPrioritario(p.candidato, primarioActual, prioridad)))


# ---- gestor ----

class GestorFailover:
    def __init__(self, config: Config, estado: EstadoNodo, almacen: Almacen, replicador: Replicador,
                 transporte: Transporte, reloj: Callable[[], float] = time.monotonic,
                 reconciliar: Callable[[str], int] | None = None):
        self.config = config
        # reconciliar(urlPrimario) -> cuantas ops se tiraron. Se usa cuando el replicador prende
        # necesitaResincronizar (ver recuperacion.reconciliar)
        self._reconciliar = reconciliar
        self.estado = estado
        self.almacen = almacen
        self.replicador = replicador
        self.transporte = transporte
        self.reloj = reloj
        self.yo = config.nodoId
        self.n = len(config.pares) + 1
        self.registro = obtenerRegistro(f"nodo-{self.yo}")
        self._mutex = replicador.candadoRol
        self._fallos = dict.fromkeys(config.pares, 0)   # al inicio todos vivos; caen con 3 fallas
        self._epocaPropuesta = 0                         # la epoca que estoy proponiendo (0 = ninguna)
        # (par, epoca) de un traspaso donde /asumir no contesto -> no vuelvo a ser primario hasta
        # ver que ese par sigue de replica en esa epoca, o que se cayo
        self._traspaso: tuple[int, int] | None = None
        # para no repetir en el log "rol=replica..." cada segundo
        self._rolRegistrado: tuple | None = None
        self._empuje: threading.Thread | None = None
        self._parar = threading.Event()
        self._hilo: threading.Thread | None = None
        self._auditorias: list[threading.Thread] = []
        self._pool = ThreadPoolExecutor(max_workers=max(1, len(config.pares)),
                                        thread_name_prefix=f"failover-{self.yo}-ping")

    # ---- /salud ----
    def salud(self) -> dict:
        """Lo que contesta GET /salud. Lo leen los otros nodos, la app y el monitor."""
        return {"id": self.yo, "rol": self.estado.rol, "epoca": self.almacen.epoca(),
                "ultimo_seq": self.almacen.ultimoSeq(),
                "seq_confirmado": self.almacen.seq_confirmado(),
                "primario_conocido": self.estado.primarioId,
                "vivos_vistos": sorted(self.estado.vivos), "listo": self.estado.listo}

    # ---- un latido ----
    def tick(self) -> None:
        """Un heartbeat completo:
        1. ping a todos   2. quien esta vivo   3. si alguien tiene epoca mayor, la adopto
        4. decidir: promover, traspasar, empujar o nada   5. si hace falta, resincronizar
        """
        respuestas = self._sondear()
        with self._mutex:
            for par in self._fallos:
                if par in respuestas:
                    self._fallos[par] = 0
                    self.estado.infoPares[par] = respuestas[par]
                else:
                    self._fallos[par] += 1
            caidosAntes = set(self.config.pares) - self.estado.vivos
            vivos = {self.yo} | {p for p, f in self._fallos.items() if f < self.config.fallosCaido}
            self.estado.vivos = vivos
            for par in sorted((set(self.config.pares) - vivos) - caidosAntes):
                self.registro.info("nodo-%d caído (%d heartbeats fallidos)", par, self._fallos[par])
            self._adoptarEpocaMayor(respuestas)
            accion, arg = self._decidir(respuestas)
            self._anotarRol()
        if accion == "promover":
            self._promover(arg, motivo="failover")
        elif accion == "traspasar":
            self._traspasar(arg)
        elif accion == "empujar":
            self._empujar(arg)
        if self._reconciliar is not None and self.replicador.necesitaResincronizar.is_set():
            self._resincronizar()

    def _anotarRol(self) -> None:
        """Escribe en el log rol=replica primario=P epoca=E solo cuando cambia. (Se llama con _mutex.)"""
        if self.estado.rol != "replica" or self.estado.primarioId is None:
            return
        terna = ("replica", self.estado.primarioId, self.almacen.epoca())
        if terna != self._rolRegistrado:
            self._rolRegistrado = terna
            self.registro.info("rol=replica primario=%d epoca=%d", terna[1], terna[2])

    def _resincronizar(self) -> None:
        """La replica se iguala con el primario.

        Pasa cuando su log ya no cuadra (por ejemplo era un primario viejo con cosas sin confirmar)
        o cuando se quedo tan atras que el primario ya borro esas operaciones. Mientras dura,
        listo = False -> no contesta lecturas ni recibe traspasos. Va sin _mutex porque usa la red.
        """
        with self._mutex:
            p = self.estado.primarioId
            if (self.estado.rol != "replica" or p is None or p == self.yo or p not in self.config.pares
                    or p not in self.estado.vivos):
                return
        self.estado.listo = False
        try:
            n = self._reconciliar(self.config.pares[p])
        except Exception as e:
            # sin reconciliar no esta listo (puede traer ops que la mayoria nunca tuvo).
            # La bandera sigue prendida, o sea que se vuelve a intentar en el siguiente tick
            self.registro.info("resincronización con nodo-%d falló: %r", p, e)
            return
        self.replicador.necesitaResincronizar.clear()
        self.estado.listo = True
        self.registro.info("resincronizado con nodo-%d (%d operaciones descartadas)", p, n)

    def _sondear(self) -> dict[int, dict]:
        # ping a todos en paralelo; regresa solo los que contestaron
        futuros = {par: self._pool.submit(self._ping, url) for par, url in self.config.pares.items()}
        respuestas = {}
        for par, f in futuros.items():
            r = f.result()
            if r is not None:
                respuestas[par] = r
        return respuestas

    def _ping(self, url: str) -> dict | None:
        # /salud de un par, o None si no contesta o contesta algo raro
        try:
            r = self.transporte("GET", url, "/salud", None, self.config.timeoutPingS)
        except ErrorRed:
            return None
        if r.status != 200 or not isinstance(r.cuerpo.get("epoca"), int):
            return None
        return r.cuerpo

    def _adoptarEpocaMayor(self, respuestas: dict[int, dict]) -> None:
        """Si un par trae epoca mayor, esa manda (y si yo era primario me retiro). (Con _mutex.)"""
        mia = self.almacen.epoca()
        if not respuestas:
            return
        par, info = max(respuestas.items(), key=lambda kv: (kv[1]["epoca"], -kv[0]))
        epoca = info["epoca"]
        if epoca > mia:
            primario = par if info.get("rol") == "primario" else info.get("primario_conocido")
            if (self.estado.rol == "promoviendo" and epoca == self._epocaPropuesta
                    and primario == self.yo):
                return   # es mi propia propuesta que ese par ya acepto -> sigo yo
            self._traspaso = None
            retiro = self.estado.rol in ("primario", "promoviendo")
            if retiro:
                self.estado.rol = "replica"     # rol antes que epoca
            self.almacen.fijarEpoca(epoca)
            self.estado.primarioId = primario
            if retiro:
                self.registro.info("me retiro: época %d vista en nodo-%d", epoca, par)
            else:
                self.registro.info("época %d vista en nodo-%d; primario=nodo-%s", epoca, par, primario)
            return
        if self.estado.rol == "primario":
            return
        # misma epoca: aqui solo se aprende quien es el primario si no lo sabia
        for par, info in sorted(respuestas.items()):
            if info["epoca"] == mia and info.get("rol") == "primario":
                self.estado.primarioId = par
                return
        if self.estado.primarioId is None:
            for par, info in sorted(respuestas.items()):
                if info["epoca"] == mia and isinstance(info.get("primario_conocido"), int):
                    self.estado.primarioId = info["primario_conocido"]
                    return

    def _decidir(self, respuestas: dict[int, dict]) -> tuple[str | None, int | None]:
        """Decide que hacer en este tick. Si hay que actuar deja el rol en "promoviendo". (Con _mutex.)"""
        vivos = self.estado.vivos
        epoca = self.almacen.epoca()
        if self.estado.rol == "promoviendo" and self._traspaso is not None:
            par, epocaTraspaso = self._traspaso
            if epocaTraspaso != epoca:
                self._traspaso = None
                return None, None
            info = respuestas.get(par)
            if (info is not None and info.get("rol") == "replica" and info["epoca"] == epoca) \
                    or par not in vivos:
                self._traspaso = None
                self.estado.rol = "primario"
                self.registro.info("traspaso a nodo-%d no ocurrió (nodo-%d %s); sigo como primario",
                                   par, par, "réplica" if info is not None else "caído")
            return None, None   # el par se sigue promoviendo -> espero sin aceptar escrituras
        # replica: si el primario se cayo y yo soy el siguiente (y veo mayoria) -> me propongo
        if self.estado.rol == "replica":
            p = self.estado.primarioId
            primarioVivo = p is not None and p != self.yo and p in vivos
            if (not primarioVivo and siguientePrimario(vivos, self.config.prioridad) == self.yo
                    and veMayoria(vivos, self.n)):
                self.estado.rol = "promoviendo"
                self._epocaPropuesta = epoca + 1
                self._traspaso = None
                return "promover", epoca + 1
            return None, None
        # primario: si regreso alguien con mas prioridad, o se le empuja el log o se le cede el puesto
        if self.estado.rol == "primario" and veMayoria(vivos, self.n):
            for par in self.config.prioridad:
                if par == self.yo:
                    break
                if par not in respuestas:
                    continue
                info = respuestas[par]
                if not (info.get("listo") and info.get("rol") == "replica" and info["epoca"] == epoca):
                    return None, None
                if info.get("ultimo_seq") == self.almacen.ultimoSeq():
                    self.estado.rol = "promoviendo"   # desde ya no acepta escrituras
                    return "traspasar", par
                return "empujar", par
        return None, None

    # ---- promocion ----
    def _promover(self, epoca: int, motivo: str) -> bool:
        """Propone la epoca a los vivos; si la mayoria acepta, la guarda, se pone al dia y asume.

        Llega con rol "promoviendo" y _epocaPropuesta = epoca (los pone _decidir o atenderAsumir).
        """
        t0 = self.reloj()
        self._ponerseAlDia()   # primero bajar lo que me falte, si no los pares me rechazan por atrasado
        p = Propuesta(epoca, self.yo, self.almacen.seq_confirmado())
        aceptaron = []
        for par in sorted(self.estado.vivos - {self.yo}):
            try:
                r = self.transporte("POST", self.config.pares[par], "/nueva_epoca", p.aDict(),
                                    self.config.timeoutAckS)
            except ErrorRed:
                continue
            if r.status == 200 and r.cuerpo.get("aceptada") is True:
                aceptaron.append(par)
        with self._mutex:
            vigente = self.estado.rol == "promoviendo" and self.almacen.epoca() < epoca
            self._epocaPropuesta = 0
            if not vigente:
                self.registro.info("promoción a época %d abortada: llegó otra época", epoca)
                return False
            if len(aceptaron) + 1 <= self.n // 2:   # yo + los que aceptaron tienen que ser mayoria
                self.estado.rol = "replica"
                self.registro.info("época %d no ratificada (%s): sigo como réplica", epoca, motivo)
                return False
            self.almacen.fijarEpoca(epoca)
            self.estado.primarioId = self.yo
        self.registro.info("época %d ratificada por %s", epoca,
                           ", ".join(f"nodo-{a}" for a in aceptaron))
        alDia = self._ponerseAlDia(aceptantes=aceptaron)
        with self._mutex:
            if self.estado.rol != "promoviendo" or self.almacen.epoca() != epoca:
                self.registro.info("promoción a época %d abortada: llegó otra época", epoca)
                return False
            if not alDia:
                self.estado.rol = "replica"
                self.registro.info("no pude ponerme al día: sigo como réplica en época %d", epoca)
                return False
            self.estado.rol = "primario"
            # ya comparo su log por hash con los que aceptaron, entonces aunque una resincronizacion
            # fallida lo haya dejado sin listo, como primario ya puede contestar lecturas
            self.estado.listo = True
        self.registro.info("rol=primario epoca=%d (%s, %.1f s)", epoca, motivo, self.reloj() - t0)
        try:
            self.replicador.reconfirmarTrasPromocion()
        except Exception as e:   # no pasa nada, los hilos de propagacion lo vuelven a intentar
            self.registro.info("reconfirmar tras promoción falló: %r", e)
        self._auditar(f"nodo-{self.yo} rol=primario epoca={epoca} ({motivo})")
        return True

    def _ponerseAlDia(self, aceptantes: list[int] | tuple = ()) -> bool:
        """Bajar lo que me falte antes de proponer y otra vez despues de que aceptaron.

        - Con lo ultimo que dijeron los heartbeats: bajo del par con mayor seq_confirmado y tengo
          que llegar a todo lo confirmado que reportan.
        - Con cada uno que acepto: le pido /salud otra vez (fresco). Como ya acepto la epoca nueva,
          ya no recibe nada del primario viejo, o sea que su log ya no cambia. Tengo que tener
          hasta su ultimo_seq, porque ahi puede haber algo que le dio ACK al primario viejo.
        True si se cumplen las dos.
        """
        with self._mutex:
            pares = {p: dict(self.estado.infoPares[p]) for p in self.estado.vivos - {self.yo}
                     if p in self.estado.infoPares}
        ok = True
        if pares:
            requerido = max(i.get("seq_confirmado", 0) for i in pares.values())
            par, info = max(pares.items(), key=lambda kv: (kv[1].get("seq_confirmado", 0),
                                                           kv[1].get("ultimo_seq", 0)))
            ok = self._bajarDe(par, info) >= requerido
        for par in aceptantes:
            info = self._ping(self.config.pares[par])
            if info is None:
                self.registro.info("puesta al día: nodo-%d (aceptó la época) no responde", par)
                ok = False
                continue
            suUltimo = info.get("ultimo_seq", 0)
            if self._bajarDe(par, info) < suUltimo:
                self.registro.info("puesta al día: no tengo verificado hasta seq %d de nodo-%d",
                                   suUltimo, par)
                ok = False
        return ok

    def _bajarDe(self, par: int, info: dict) -> int:
        """Pide GET /log?desde=... (de 500 en 500) desde mi seq_confirmado + 1 hasta el ultimo_seq del par.

        Lo que ya tengo se compara por hash; lo nuevo se registra. Solo se confirma hasta donde
        todo cuadro, asi un log que no coincide nunca queda como confirmado.
        Regresa el ultimo seq que se pudo verificar.
        """
        suConf, objetivo = info.get("seq_confirmado", 0), info.get("ultimo_seq", 0)
        verificado = self.almacen.seq_confirmado()
        if verificado >= objetivo:
            return verificado
        inicio = self.almacen.ultimoSeq()
        desde = verificado + 1
        try:
            while desde <= objetivo:
                r = self.transporte("GET", self.config.pares[par], f"/log?desde={desde}", None,
                                    self.config.timeoutAckS)
                ops = r.cuerpo.get("ops") if r.status == 200 else None
                if not ops:
                    break
                for d in ops[:BLOQUE_LOG]:
                    op = Operacion.deDict(d)
                    if op.seq <= self.almacen.ultimoSeq():
                        if self.almacen.hashDe(op.seq) != op.hash:
                            raise ValueError(f"seq {op.seq} difiere de nodo-{par} (log divergente)")
                    else:
                        self.almacen.registrar(op)   # truena con HuecoEnLog o ValueError si no encadena
                    verificado = op.seq
                if verificado < desde:
                    break
                desde = verificado + 1
        except (ErrorRed, HuecoEnLog, ValueError) as e:
            self.registro.info("puesta al día desde nodo-%d falló en seq %d: %s", par, desde, e)
        fin = self.almacen.ultimoSeq()
        if fin > inicio:
            self.registro.info("puesta al día: seq %d..%d desde nodo-%d (%d ops)",
                               inicio + 1, fin, par, fin - inicio)
        self.almacen.confirmarHasta(min(suConf, verificado))
        return verificado

    # ---- traspaso (regresar el puesto al nodo de mas prioridad) ----
    def _empujar(self, par: int) -> None:
        """Regreso el nodo de mas prioridad pero viene atrasado -> se le manda el log en otro hilo,
        para no atorar el heartbeat ni esperar los reintentos del hilo de propagacion.
        """
        if self._empuje is not None and self._empuje.is_alive():
            return

        def trabajo():
            try:
                self.replicador.propagarA(par)
            except Exception as e:
                self.registro.info("no pude empujar el log a nodo-%d: %r", par, e)
        self._empuje = threading.Thread(target=trabajo, name=f"failover-{self.yo}-empuje",
                                        daemon=True)
        self._empuje.start()

    def _traspasar(self, par: int) -> None:
        """Cede el puesto al par. Llega con rol "promoviendo", o sea que ya no se aceptan escrituras."""
        epoca = self.almacen.epoca()
        resultado = "fallo"
        if not self.replicador.candado.acquire(timeout=2 * self.config.timeoutAckS):
            self.registro.info("traspaso a nodo-%d: candado ocupado; lo reintento luego", par)
        else:
            try:
                resultado = self._ceder(par, epoca)
            finally:
                self.replicador.candado.release()
        with self._mutex:
            if self.estado.rol != "promoviendo" or self.almacen.epoca() != epoca:
                return   # ya me retire (acepte su /nueva_epoca o vi una epoca mayor)
            if resultado == "aceptado":
                # asumio aunque no me haya llegado su /nueva_epoca -> tomo su epoca y ya, no hay vuelta atras
                self.estado.rol = "replica"
                self.almacen.fijarEpoca(epoca + 1)
                self.estado.primarioId = par
                self.registro.info("me retiro: época %d asumida por nodo-%d", epoca + 1, par)
            elif resultado == "fallo":
                self.estado.rol = "primario"
                self.registro.info("traspaso a nodo-%d no se completó; sigo como primario", par)
            else:
                self._traspaso = (par, epoca)
                self.registro.info("traspaso a nodo-%d incierto: sin escrituras hasta saber si asumió",
                                   par)

    def _ceder(self, par: int, epoca: int) -> str:
        """Con el candado de escritura tomado: le manda lo pendiente, revisa que este al dia y le pide
        /asumir con epoca + 1.
          "aceptado" -> ya es primario
          "fallo"    -> no asumio, yo sigo de primario
          "incierto" -> no se si asumio, entonces todavia no debo volver a ser primario
        """
        try:
            alDia = self.replicador.propagarA(par)
        except Exception as e:
            self.registro.info("traspaso: error empujando el log a nodo-%d: %r", par, e)
            alDia = False
        info = self._ping(self.config.pares[par])
        if not (alDia and info is not None and info.get("rol") == "replica" and info.get("listo")
                and info["epoca"] == epoca and info.get("ultimo_seq") == self.almacen.ultimoSeq()):
            return "fallo"
        self.registro.info("traspaso: cedo el rol a nodo-%d (época %d)", par, epoca + 1)
        try:
            r = self.transporte("POST", self.config.pares[par], "/asumir", {"epoca": epoca + 1},
                                3 * self.config.timeoutAckS)
        except ErrorRed as e:
            self.registro.info("traspaso: /asumir a nodo-%d sin respuesta: %s", par, e)
            return "incierto"
        if r.status != 200:
            return "incierto"
        return "aceptado" if r.cuerpo.get("aceptada") is True else "fallo"

    # ---- lo que piden los otros nodos ----
    def atenderNuevaEpoca(self, p: Propuesta) -> bool:
        # Un candidato pide mi voto (POST /nueva_epoca).
        # Primero espero a que acabe un recibir() del primario viejo si hay uno en camino. Asi, ya
        # aceptada la epoca, mi log no cambia y el candidato ve todo lo que yo le di ACK.
        # Orden: candadoRecepcion -> candadoRol
        with self.replicador.candadoRecepcion:
            return self._atenderNuevaEpoca(p)

    def _atenderNuevaEpoca(self, p: Propuesta) -> bool:
        with self._mutex:
            miEpoca = max(self.almacen.epoca(), self._epocaPropuesta)
            primario = self.estado.primarioId
            vivo = primario is not None and primario != p.candidato and primario in self.estado.vivos
            ok = aceptarEpoca(miEpoca, self.almacen.seq_confirmado(), p, primario, vivo,
                               self.config.prioridad)
            if not ok:
                self.registro.info("época %d de nodo-%d rechazada (mi época %d, primario nodo-%s %s)",
                                   p.epoca, p.candidato, miEpoca, primario,
                                   "vivo" if vivo else "caído")
                return False
            self._traspaso = None
            retiro = self.estado.rol in ("primario", "promoviendo")
            if retiro:
                self.estado.rol = "replica"     # otra vez: rol antes que epoca
            self.almacen.fijarEpoca(p.epoca)
            self.estado.primarioId = p.candidato
            if retiro:
                self.registro.info("me retiro: época %d aceptada de nodo-%d", p.epoca, p.candidato)
            else:
                self.registro.info("época %d aceptada: primario=nodo-%d", p.epoca, p.candidato)
            self._anotarRol()
            return True

    def atenderAsumir(self, epoca: int) -> bool:
        # el primario me cede el puesto (POST /asumir) -> me promuevo con esa epoca
        with self._mutex:
            if self.estado.rol != "replica" or epoca != self.almacen.epoca() + 1:
                self.registro.info("/asumir época %d rechazado (rol %s, época %d)",
                                   epoca, self.estado.rol, self.almacen.epoca())
                return False
            self.estado.rol = "promoviendo"
            self._epocaPropuesta = epoca
            self._traspaso = None
        return self._promover(epoca, motivo="traspaso")

    # ---- auditoria ----
    def _auditar(self, detalle: str) -> None:
        """Guarda el cambio de rol como operacion "auditar", en otro hilo para no frenar el tick."""
        def trabajo():
            try:
                self.replicador.escribir("auditar", {"evento": "cambio_rol", "detalle": detalle}, None)
            except Exception as e:
                self.registro.info("no se pudo auditar el cambio de rol: %r", e)
        h = threading.Thread(target=trabajo, name=f"failover-{self.yo}-auditoria", daemon=True)
        self._auditorias = [x for x in self._auditorias if x.is_alive()]
        self._auditorias.append(h)
        h.start()

    def _esperarAuditorias(self, timeout: float = 10.0) -> None:
        for h in list(self._auditorias):
            h.join(timeout)

    # ---- hilo del heartbeat ----
    def _bucle(self) -> None:
        while not self._parar.is_set():
            t0 = time.monotonic()
            try:
                self.tick()
            except Exception as e:  # que un error raro no mate el heartbeat
                self.registro.info("error en heartbeat: %r", e)
            self._parar.wait(max(0.0, self.config.heartbeatS - (time.monotonic() - t0)))

    def iniciarHilo(self) -> None:
        if self._hilo is not None:
            return
        self._hilo = threading.Thread(target=self._bucle, name=f"failover-{self.yo}-heartbeat",
                                      daemon=True)
        self._hilo.start()

    def detener(self) -> None:
        self._parar.set()
        if self._hilo is not None:
            self._hilo.join(timeout=10)
        if self._empuje is not None:
            self._empuje.join(timeout=10)
        self._esperarAuditorias()
        self._pool.shutdown(wait=True, cancel_futures=True)
