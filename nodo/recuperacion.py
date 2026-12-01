"""Recuperacion de un nodo: checkpoints, arranque y reconciliacion.

Que hay aqui:
  - GestorCheckpoints -> cada 200 operaciones copia la base completa a cp_<seq>.db, se queda con
    las 2 mas nuevas y borra del log lo que ya quedo dentro del checkpoint.
  - arrancar() -> al prender el nodo: abre su base (o la restaura si esta mala), busca al primario
    y le pide lo que le falta (GET /log). Si el primario ya no lo tiene en su log (410), le pide su
    checkpoint completo (GET /checkpoint).
  - reconciliar() -> para un nodo cuyo log ya no cuadra con el del primario (ej. un primario viejo
    que tenia cosas sin confirmar). Regresa a un checkpoint de antes de que se separaran, vuelve a
    aplicar el log del primario y anota cada operacion que tiro como "DESCARTADA seq=N tipo=T".
  - responderLog / responderCheckpoint -> lo que contesta servidor.py en GET /log y GET /checkpoint.

Truco que se usa todo el tiempo: el hash encadena todo lo anterior, o sea que si dos nodos
tienen el mismo hash en el seq s, tienen exactamente las mismas operaciones de la 1 a la s.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from comun.http import ErrorRed, Transporte
from comun.registro import obtenerRegistro
from nodo.almacen import Almacen, HuecoEnLog
from nodo.config import Config
from nodo.modelo import Operacion
from nodo.operaciones import aplicar
from nodo.replicacion import EstadoNodo

BLOQUE_LOG = 500   # operaciones por peticion
_PATRON_CP = re.compile(r"cp_(\d+)\.db")


class ErrorRecuperacion(Exception):
    """No se pudo sincronizar con el primario. No es grave, se vuelve a intentar."""


# ---- checkpoints ----

class GestorCheckpoints:
    """Maneja los archivos cp_<seq>.db de la carpeta de checkpoints del nodo."""

    def __init__(self, almacen: Almacen | None, dir_: Path, cada: int = 200, guardar: int = 2):
        # almacen llega en None y arrancar() lo pone cuando ya abrio la base
        self.almacen = almacen
        self.dir = Path(dir_)
        self.cada = cada
        self.guardar = guardar
        self._candado = threading.Lock()

    def listar(self) -> list[tuple[int, Path]]:
        # [(seq, ruta), ...] ordenados del mas viejo al mas nuevo
        if not self.dir.is_dir():
            return []
        cps = []
        for p in self.dir.iterdir():
            m = _PATRON_CP.fullmatch(p.name)
            if m:
                cps.append((int(m.group(1)), p))
        return sorted(cps)

    def masReciente(self) -> tuple[int, Path] | None:
        cps = self.listar()
        return cps[-1] if cps else None

    def talVezCrear(self, seq: int) -> Path | None:
        # solo crea uno cuando seq es multiplo de `cada` (200)
        if self.almacen is None or seq <= 0 or seq % self.cada:
            return None
        return self.crear()

    def crear(self) -> Path:
        """Copia la base a un .tmp y luego lo renombra -> nunca queda un checkpoint a medias."""
        with self._candado:
            self.dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="cp_", suffix=".tmp", dir=self.dir)
            os.close(fd)
            try:
                seq = self.almacen.respaldarEn(Path(tmp))
                final = self.dir / f"cp_{seq}.db"
                os.replace(tmp, final)
            except BaseException:
                _borrar(Path(tmp))
                raise
            self._podar()
        return final

    def _podar(self) -> None:
        # borra los checkpoints viejos y recorta el log
        cps = self.listar()
        viejos, conservados = cps[:-self.guardar], cps[-self.guardar:]
        for _, ruta in viejos:
            _borrar(ruta)
        if conservados and self.almacen is not None:
            # nunca se borran operaciones sin confirmar: hacen falta para reenviarlas si hay
            # promocion, y para que reconciliar sepa que esta tirando
            self.almacen.truncarLogAntesDe(min(conservados[0][0],
                                                  self.almacen.seq_confirmado() + 1))

    def descartarDesde(self, seq: int) -> list[int]:
        """Borra los checkpoints desde seq en adelante (traen operaciones que se tiraron)."""
        with self._candado:
            borrados = [s for s, ruta in self.listar() if s >= seq and _borrar(ruta)]
        return borrados

    def leerMasReciente(self) -> tuple[int, bytes] | None:
        with self._candado:   # para que _podar no lo borre mientras se lee
            cp = self.masReciente()
            return (cp[0], cp[1].read_bytes()) if cp else None


def _borrarTemporal(ruta: Path) -> None:
    """Borra una base temporal junto con sus -wal y -shm (SQLite los crea con solo abrirla).
    No truena si el archivo sigue abierto."""
    for r in (ruta, Path(f"{ruta}-wal"), Path(f"{ruta}-shm")):
        _borrar(r)


def _borrar(ruta: Path) -> bool:
    try:
        ruta.unlink(missing_ok=True)
        return True
    except OSError:     # en Windows no se puede borrar un archivo abierto; ya se borrara despues
        return False


# ---- lo que contesta el servidor ----

def responderLog(almacen: Almacen, desde: int, limite: int = BLOQUE_LOG) -> tuple[int, dict]:
    """GET /log?desde=N -> las operaciones, o 410 con el seq minimo si ya se borro desde N."""
    desde = max(1, desde)
    minimo = almacen.seqMinimoEnLog()
    if desde < minimo:
        return 410, {"minimo": minimo}
    return 200, {"ops": [o.aDict() for o in almacen.logDesde(desde, limite)]}


def responderCheckpoint(checkpoints: GestorCheckpoints | None) -> tuple[int, dict | bytes]:
    """GET /checkpoint -> el archivo del checkpoint mas nuevo, o 404 si no hay."""
    cp = checkpoints.leerMasReciente() if checkpoints is not None else None
    if cp is None:
        return 404, {"error": "sin_checkpoint"}
    return 200, cp[1]


# ---- bajar cosas del primario ----

def _bajarLog(transporte: Transporte, url: str, desde: int, timeout: float) -> list[dict] | int:
    """Baja el log desde `desde` de 500 en 500.

    Regresa la lista de ops, o un int con el minimo que tiene el primario si ya no las tiene (410).
    """
    ops: list[dict] = []
    while True:
        r = transporte("GET", url, f"/log?desde={desde}", None, timeout)
        if r.status == 410 and isinstance(r.cuerpo.get("minimo"), int):
            if ops:
                raise ErrorRecuperacion(f"el primario truncó el log mientras lo bajaba (seq {desde})")
            return r.cuerpo["minimo"]
        if r.status != 200 or not isinstance(r.cuerpo.get("ops"), list):
            raise ErrorRecuperacion(f"GET /log?desde={desde} respondió {r.status}")
        bloque = r.cuerpo["ops"]
        if bloque and bloque[0].get("seq") != desde:
            if ops:
                raise ErrorRecuperacion(f"el log del primario saltó de {desde} a {bloque[0].get('seq')}")
            return bloque[0]["seq"]            # lo recorto justo entre que reviso y que leyo
        ops.extend(bloque)
        if len(bloque) < BLOQUE_LOG:
            return ops
        desde = bloque[-1]["seq"] + 1


_COLS_LOG = "seq, epoca, tipo, datos, nivel, estado, id_solicitud, ts, hash"


@dataclass
class _CheckpointBajado:
    """Checkpoint del primario ya guardado en un archivo temporal."""

    seq: int
    ruta: Path
    ops: list[dict]          # lo que trae el checkpoint en su propio log


def _bajarCheckpoint(transporte: Transporte, url: str, dirTmp: Path,
                      timeout: float) -> _CheckpointBajado | None:
    """Baja el checkpoint del primario y revisa que sea una base buena (quick_check). None si no tiene."""
    r = transporte("GET", url, "/checkpoint", None, timeout)
    if r.status == 404:
        return None
    if r.status != 200 or not r.contenido:
        raise ErrorRecuperacion(f"GET /checkpoint respondió {r.status}")
    dirTmp.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="primario_", suffix=".tmp", dir=dirTmp)
    with os.fdopen(fd, "wb") as f:
        f.write(r.contenido)
    ruta = Path(tmp)
    try:
        with contextlib.closing(sqlite3.connect(ruta)) as con:
            if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ErrorRecuperacion("el checkpoint del primario no pasa quick_check")
            seq = con.execute("SELECT valor FROM estado_nodo WHERE clave='ultimo_seq'").fetchone()[0]
            filas = con.execute(f"SELECT {_COLS_LOG} FROM log_operaciones ORDER BY seq").fetchall()
    except sqlite3.DatabaseError as e:
        _borrar(ruta)
        raise ErrorRecuperacion(f"el checkpoint del primario no es una base válida: {e}") from e
    except BaseException:
        _borrar(ruta)
        raise
    ops = [{"seq": f[0], "epoca": f[1], "tipo": f[2], "datos": json.loads(f[3]), "nivel": f[4],
            "estado": f[5], "id_solicitud": f[6], "ts": f[7], "hash": f[8]} for f in filas]
    return _CheckpointBajado(seq, ruta, ops)


# ---- sincronizacion ----

@dataclass
class _Resultado:
    """Que paso en una sincronizacion (para escribirlo en el log)."""

    descartadas: int = 0
    primero: int = 0          # primer y ultimo seq que se aplicaron
    ultimo: int = 0
    nOps: int = 0
    checkpoint: int | None = None   # seq del checkpoint del primario si se instalo
    desdeBase: int = 0             # desde que seq se reemplazo con la base nueva


def _sincronizar(almacen: Almacen, transporte: Transporte, checkpoints: GestorCheckpoints,
                 url: str, idPrimario, registro, candado, timeout: float,
                 confPrimario: int = 0) -> _Resultado:
    """Deja el log de este nodo igual al del primario. Es lo que usan arrancar() y reconciliar().

    1. Baja del primario lo que haya despues de lo confirmado (o su checkpoint si hace falta).
    2. Busca el ultimo seq en comun comparando hashes.
    3. Si hay diferencias, escoge una base para volver a empezar (checkpoint local, el del
       primario o una base vacia).
    4. Con el candado: restaura la base, anota lo descartado y aplica lo que falta.
    La red solo se usa antes de tomar el candado.
    """
    dirTmp = checkpoints.dir
    inicio = max(1, almacen.seq_confirmado() + 1)    # lo confirmado siempre es igual en todos
    suyas: dict[int, dict] = {}
    cpPrimario: _CheckpointBajado | None = None
    temporales: list[Path] = []
    # suyas = las ops del primario desde `cubierto` hasta su ultimo_seq (puede estar vacio).
    # Abajo de `cubierto` no sabemos que tiene
    cubierto = inicio
    try:
        res = _bajarLog(transporte, url, inicio, timeout)
        if isinstance(res, int):                     # 410 -> lo que necesito ya no esta en su log
            cpPrimario = _bajarCheckpoint(transporte, url, dirTmp, timeout)
            if cpPrimario is None:
                raise ErrorRecuperacion(f"el log empieza en {res} y no hay checkpoint")
            temporales.append(cpPrimario.ruta)
            # si el log que viene dentro del checkpoint alcanza, se aplican esas ops sin instalar
            # la base; igual se anota en el log del contenedor que hizo falta bajarlo
            registro.info("recuperación: log de nodo-%s truncado (empieza en seq %d); bajé su "
                          "checkpoint cp_%d", idPrimario, res, cpPrimario.seq)
            suyas.update((o["seq"], o) for o in cpPrimario.ops)
            cubierto = min(suyas) if suyas else cpPrimario.seq + 1
            res = _bajarLog(transporte, url, cpPrimario.seq + 1, timeout)
            if isinstance(res, int):
                raise ErrorRecuperacion(f"el primario truncó su log después de cp_{cpPrimario.seq}")
        suyas.update((o["seq"], o) for o in res)

        def tenerDesde(seq: int) -> bool:
            """Que tengamos las ops del primario desde seq hasta el final; si faltan se bajan.
            False si el primario ya las borro."""
            nonlocal cubierto
            if seq >= cubierto:
                return True
            res = _bajarLog(transporte, url, seq, timeout)
            if isinstance(res, int):
                return False
            suyas.update((o["seq"], o) for o in res)
            cubierto = seq
            return True

        # Ultimo seq en comun = el mas alto donde los dos tienen el mismo hash.
        # Lo mio abajo de `cubierto` (el primario ya lo borro) no se puede comparar: lo reemplaza
        # su checkpoint pero NO cuenta como descartado, porque alla puede estar confirmado.
        # De `cubierto` para arriba, lo que el primario no tiene o tiene con otro hash = divergente
        ultimo = almacen.ultimoSeq()
        comun = inicio - 1
        noComparable = inicio - 1      # lo mio entre comun y noComparable no se pudo comparar
        for s in range(ultimo, inicio - 1, -1):
            if s < cubierto:
                noComparable = s
                break
            o = suyas.get(s)
            if o is not None and almacen.hashDe(s) == o["hash"]:
                comun = s
                break
        divergente = comun < ultimo
        # alcanza con aplicar lo que falta, o hay que rehacer la base?
        base: tuple[str, int, Path | None] | None = None
        if divergente or not tenerDesde(ultimo + 1):
            base = _elegirBase(checkpoints, comun, cpPrimario, tenerDesde, transporte, url,
                                dirTmp, timeout, temporales)
            if base is None:
                raise ErrorRecuperacion("no hay checkpoint ni log del primario para rehacer la base")

        r = _Resultado()
        with candado if candado is not None else contextlib.nullcontext():
            epoca = almacen.epoca()
            confAntes = almacen.seq_confirmado()
            descartadas = (almacen.logDesde(max(comun, noComparable) + 1, limite=1_000_000)
                           if divergente else [])
            if base is not None:
                tipo, seqBase, ruta = base
                if ruta is None:      # base vacia
                    ruta = _baseVacia(dirTmp)
                    temporales.append(ruta)
                almacen.restaurarDesde(ruta)
                r.desdeBase = comun + 1
                if almacen.epoca() < epoca:
                    almacen.fijarEpoca(epoca)
                if tipo == "primario":
                    r.checkpoint = seqBase
                    registro.info("recuperación: checkpoint cp_%d de nodo-%s instalado", seqBase,
                                  idPrimario)
                elif tipo == "local":
                    registro.info("reconciliación: restaurado cp_%d local (seq común %d)",
                                  seqBase, comun)
                else:
                    registro.info("reconciliación: base vacía; reaplico todo el log de nodo-%s",
                                  idPrimario)
            # ya con la base restaurada: se anota lo descartado y se borran los checkpoints que lo traen
            if noComparable > comun:
                registro.info("recuperación: seq %d..%d reemplazadas por el checkpoint de nodo-%s "
                              "(no comparables)", comun + 1, noComparable, idPrimario)
            for op in descartadas:
                registro.info("DESCARTADA seq=%d tipo=%s", op.seq, op.tipo)
            r.descartadas = len(descartadas)
            if divergente:
                checkpoints.descartarDesde(comun + 1)
            confirmado = confAntes if not divergente else min(confAntes, comun)
            for s in sorted(suyas):
                if s <= almacen.ultimoSeq():
                    continue
                op = Operacion.deDict(suyas[s])
                almacen.registrar(op)                # truena si no encadena (HuecoEnLog / ValueError)
                checkpoints.talVezCrear(op.seq)
                r.primero = r.primero or op.seq
                r.ultimo = op.seq
                r.nOps += 1
            confirmado = max([confirmado, confPrimario]
                             + [s for s, o in suyas.items() if o.get("estado") == "confirmada"])
            almacen.confirmarHasta(min(confirmado, almacen.ultimoSeq()))
        return r
    finally:
        for t in temporales:
            _borrarTemporal(t)


def _elegirBase(checkpoints: GestorCheckpoints, comun: int, cpPrimario, tenerDesde,
                 transporte, url, dirTmp, timeout, temporales) -> tuple[str, int, Path | None] | None:
    """Escoge desde donde volver a aplicar, en este orden:
    1. el checkpoint local mas nuevo que sea de antes de separarse (seq <= comun)
    2. el checkpoint del primario
    3. una base vacia, si el primario todavia tiene todo su log
    """
    for seq, ruta in reversed(checkpoints.listar()):
        if seq <= comun and tenerDesde(seq + 1):
            return ("local", seq, ruta)
    if cpPrimario is None:
        cpPrimario = _bajarCheckpoint(transporte, url, dirTmp, timeout)
        if cpPrimario is not None:
            temporales.append(cpPrimario.ruta)
    if cpPrimario is not None and tenerDesde(cpPrimario.seq + 1):
        return ("primario", cpPrimario.seq, cpPrimario.ruta)
    if tenerDesde(1):
        return ("vacia", 0, None)
    return None


def _baseVacia(dirTmp: Path) -> Path:
    # crea un archivo con el esquema y sin datos
    dirTmp.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="vacia_", suffix=".tmp", dir=dirTmp)
    os.close(fd)
    Almacen(Path(tmp), aplicar).cerrar()
    for sufijo in ("-wal", "-shm"):
        _borrar(Path(tmp + sufijo))
    return Path(tmp)


# ---- reconciliar ----

def reconciliar(almacen: Almacen, estado: EstadoNodo, transporte: Transporte,
                checkpoints: GestorCheckpoints, urlPrimario: str, *, candado=None,
                nodoId: int | None = None, timeout: float = 2.0) -> int:
    """Iguala el log con el del primario y regresa cuantas operaciones propias se tiraron.

    `candado` es el candadoRecepcion del replicador, para que no llegue un recibir() mientras se
    restaura. Con el candado tomado no se usa la red.
    """
    registro = obtenerRegistro(f"nodo-{nodoId}")
    t0 = time.monotonic()
    info = _salud(transporte, urlPrimario, timeout)
    idPrimario = info.get("id", "?") if info else "?"
    confPrimario = info.get("seq_confirmado", 0) if info else 0
    r = _sincronizar(almacen, transporte, checkpoints, urlPrimario, idPrimario, registro, candado,
                     timeout, confPrimario if isinstance(confPrimario, int) else 0)
    if r.descartadas or r.nOps:
        registro.info("reconciliación con nodo-%s: %d descartadas; seq %d..%d (%d ops) en %.1f s; hash %s",
                      idPrimario, r.descartadas, r.primero, r.ultimo, r.nOps,
                      time.monotonic() - t0, "OK" if almacen.verificarCadena() else "FALLA")
    return r.descartadas


def _salud(transporte: Transporte, url: str, timeout: float) -> dict | None:
    # /salud de un nodo o None
    try:
        r = transporte("GET", url, "/salud", None, timeout)
    except ErrorRed:
        return None
    if r.status != 200 or not isinstance(r.cuerpo.get("epoca"), int):
        return None
    return r.cuerpo


# ---- arranque ----

def _borrarBase(ruta: Path) -> None:
    for p in (ruta, Path(f"{ruta}-wal"), Path(f"{ruta}-shm")):
        p.unlink(missing_ok=True)


def _abrirVerificada(ruta: Path) -> tuple[Almacen | None, str | None]:
    # abre la base y revisa que este sana (quick_check + cadena de hashes). Si no, (None, motivo)
    try:
        alm = Almacen(ruta, aplicar)
    except sqlite3.DatabaseError as e:
        return None, f"no abre: {e}"
    try:
        if alm.leer(lambda c: c.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
            motivo = "quick_check falló"
        elif not alm.verificarCadena():
            motivo = "cadena de hash rota"
        else:
            return alm, None
    except sqlite3.DatabaseError as e:
        motivo = f"ilegible: {e}"
    alm.cerrar()
    return None, motivo


def _abrirBase(ruta: Path, checkpoints: GestorCheckpoints, registro) -> Almacen:
    """Paso 1 del arranque: abrir la base. Si esta mala se prueba con los checkpoints locales,
    del mas nuevo al mas viejo; si ninguno sirve, se empieza vacia."""
    if not ruta.exists():
        registro.info("recuperación: sin base local; empiezo vacía")
        _borrarBase(ruta)
        return Almacen(ruta, aplicar)
    alm, motivo = _abrirVerificada(ruta)
    if alm is not None:
        return alm
    for seq, cp in reversed(checkpoints.listar()):
        _borrarBase(ruta)
        tmp = ruta.with_name(ruta.name + ".restaurando")
        shutil.copyfile(cp, tmp)
        os.replace(tmp, ruta)
        alm, motivoCp = _abrirVerificada(ruta)
        if alm is not None:
            registro.info("recuperación: base local inválida (%s); restaurado cp_%d", motivo, seq)
            return alm
        registro.info("recuperación: checkpoint cp_%d inválido (%s)", seq, motivoCp)
    _borrarBase(ruta)
    registro.info("recuperación: base local inválida (%s); sin checkpoint válido, empiezo vacía",
                  motivo)
    return Almacen(ruta, aplicar)


def _vaciar(alm: Almacen, checkpoints: GestorCheckpoints) -> None:
    """Deja la base como nueva (pero con la misma epoca) y borra los checkpoints."""
    epoca = alm.epoca()
    vacia = _baseVacia(checkpoints.dir)
    try:
        alm.restaurarDesde(vacia)
    finally:
        _borrarTemporal(vacia)
    alm.fijarEpoca(epoca)
    checkpoints.descartarDesde(0)


def _ubicarPrimario(config: Config, transporte: Transporte, estado: EstadoNodo) -> tuple[int, dict] | None:
    """Paso 2: buscar al primario -> el que dice ser primario con la epoca mas alta."""
    respuestas = {}
    for par, url in config.pares.items():
        info = _salud(transporte, url, config.timeoutPingS)
        if info is not None:
            respuestas[par] = info
    estado.vivos = {config.nodoId} | set(respuestas)
    estado.infoPares.update(respuestas)
    primarios = [(i["epoca"], -p, p) for p, i in respuestas.items() if i.get("rol") == "primario"]
    if not primarios:
        return None
    p = max(primarios)[2]
    return p, respuestas[p]


def arrancar(config: Config, estado: EstadoNodo, transporte: Transporte,
             checkpoints: GestorCheckpoints, *, intentos: int = 5,
             dormir: Callable[[float], None] = time.sleep,
             reloj: Callable[[], float] = time.monotonic) -> Almacen:
    """Arranque completo de un nodo:
    1. abrir/reparar la base   2. buscar al primario   3. bajar lo que falte
    4. revisar la cadena de hashes   5. quedar como replica lista

    Nunca se queda trabado: si despues de `intentos` no hay primario (ej. se prendieron los
    tres al mismo tiempo) arranca como replica y que el failover decida quien manda.
    """
    registro = obtenerRegistro(f"nodo-{config.nodoId}")
    t0 = reloj()
    estado.rol, estado.listo = "recuperando", False
    config.dirDatos.mkdir(parents=True, exist_ok=True)
    alm = _abrirBase(config.dirDatos / "nodo.db", checkpoints, registro)
    checkpoints.almacen = alm
    sincronizado, visto = False, None
    for intento in range(intentos):
        if intento:
            dormir(config.heartbeatS)
        encontrado = _ubicarPrimario(config, transporte, estado)
        if encontrado is None:
            continue
        pid, info = encontrado
        visto = pid
        if info["epoca"] > alm.epoca():
            alm.fijarEpoca(info["epoca"])
        estado.primarioId = pid
        confPrimario = info.get("seq_confirmado", 0)
        try:
            r = _sincronizar(alm, transporte, checkpoints, config.pares[pid], pid, registro, None,
                             config.timeoutAckS,
                             confPrimario if isinstance(confPrimario, int) else 0)
        except (ErrorRed, ErrorRecuperacion, HuecoEnLog, ValueError) as e:
            registro.info("recuperación: sincronización con nodo-%d falló: %s", pid, e)
            continue
        if r.nOps:
            desde, hasta, n = r.primero, r.ultimo, r.nOps
        elif r.checkpoint is not None:        # solo se instalo el checkpoint del primario
            desde, hasta = r.desdeBase, r.checkpoint
            n = hasta - desde + 1
        else:
            desde = hasta = n = 0
        if not alm.verificarCadena():
            # nunca quedar listo con la cadena rota -> se vacia y en la siguiente vuelta se sincroniza
            registro.info("recuperación: seq %d..%d desde nodo-%d; hash FALLA: rehago la base",
                          desde, hasta, pid)
            _vaciar(alm, checkpoints)
            continue
        if n:
            registro.info("recuperación: seq %d..%d desde nodo-%d (%d ops) en %.1f s; hash OK",
                          desde, hasta, pid, n, reloj() - t0)
        else:
            registro.info("recuperación: al día en seq %d con nodo-%d en %.1f s; hash OK",
                          alm.ultimoSeq(), pid, reloj() - t0)
        sincronizado = True
        break
    if not sincronizado:
        estado.primarioId = None
        if visto is None:
            registro.info("recuperación: sin primario visible tras %d intentos; arranco como réplica "
                          "en seq %d (decide el failover)", intentos, alm.ultimoSeq())
        else:
            registro.info("recuperación: no pude sincronizar con nodo-%d tras %d intentos; arranco "
                          "como réplica en seq %d (se resincroniza al recibir)", visto, intentos,
                          alm.ultimoSeq())
    estado.rol, estado.listo = "replica", True
    return alm
