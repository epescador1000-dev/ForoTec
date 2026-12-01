"""
Base de datos SQLite de un nodo.

Cada nodo tiene su propio archivo SQLite con dos partes:
  1. Las tablas de negocio (usuarios, hilos, publicaciones, mensajes, etc.).
  2. El log de operaciones: cada cambio que llega se guarda primero aquí, con su número
     de secuencia (seq) y un hash que lo encadena con la operación anterior.
Así los tres nodos aplican exactamente las mismas operaciones en el mismo orden.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Callable, TypeVar

from nodo.modelo import HASH_INICIAL, Operacion, calcularHash

T = TypeVar("T")

ESQUEMA = """-- Esquema de referencia de cada nodo de datos (SQLite).
-- Revisión del modelo de la sección 13 del diseño. Lo crea Almacen.__init__ con
-- CREATE ... IF NOT EXISTS; los tres nodos deben quedar idénticos.
--
-- Reglas que este esquema asume (importantes para la replicación):
--   * PRAGMA foreign_keys = ON en CADA conexión (SQLite lo trae apagado).
--   * PRAGMA journal_mode = WAL.
--   * Ningún DEFAULT dependiente del reloj ni AUTOINCREMENT en tablas de negocio:
--     los IDs y las fechas los fija el primario y viajan en op.datos. Un DEFAULT
--     CURRENT_TIMESTAMP haría que cada réplica guarde un valor distinto y
--     resumen() nunca coincidiría.
--   * Fechas: TEXT ISO-8601 UTC con formato único 'AAAA-MM-DDTHH:MM:SSZ'
--     (así ordenan bien como texto).
--   * Borrados de moderación = borrado lógico (columna borrado_en), no DELETE:
--     las publicaciones están referenciadas por conversaciones y calificaciones,
--     y el borrado queda auditado sin romper llaves foráneas.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- negocio

CREATE TABLE IF NOT EXISTS usuarios (
    id               INTEGER PRIMARY KEY,
    nombre           TEXT    NOT NULL UNIQUE
                     CHECK (length(nombre) BETWEEN 3 AND 30),
    hash_contrasena  TEXT    NOT NULL,
    rol              TEXT    NOT NULL DEFAULT 'usuario'
                     CHECK (rol IN ('usuario', 'moderador', 'admin')),
    creado           TEXT    NOT NULL
);

-- Categorías del foro: se siembran al crear la base con IDs explícitos 1..4
-- (no pasan por el log), por eso el ID debe fijarse en el INSERT.
CREATE TABLE IF NOT EXISTS categorias (
    id      INTEGER PRIMARY KEY,
    nombre  TEXT    NOT NULL UNIQUE
);
INSERT OR IGNORE INTO categorias (id, nombre) VALUES
    (1, 'General'), (2, 'Tecnología'), (3, 'Compra-venta'), (4, 'Ayuda');

CREATE TABLE IF NOT EXISTS hilos (
    id            INTEGER PRIMARY KEY,
    categoria_id  INTEGER NOT NULL REFERENCES categorias(id) ON DELETE RESTRICT,
    autor_id      INTEGER NOT NULL REFERENCES usuarios(id)   ON DELETE RESTRICT,
    titulo        TEXT    NOT NULL CHECK (length(titulo) BETWEEN 1 AND 120),
    creado        TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_hilos_categoria ON hilos (categoria_id, creado DESC);
CREATE INDEX IF NOT EXISTS ix_hilos_autor     ON hilos (autor_id);

CREATE TABLE IF NOT EXISTS respuestas (
    id          INTEGER PRIMARY KEY,
    hilo_id     INTEGER NOT NULL REFERENCES hilos(id)    ON DELETE RESTRICT,
    autor_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    contenido   TEXT    NOT NULL CHECK (length(contenido) BETWEEN 1 AND 5000),
    creado      TEXT    NOT NULL,
    borrado_en  TEXT    NULL,              -- borrar_respuesta (moderador)
    borrado_por INTEGER NULL REFERENCES usuarios(id),
    imagen      TEXT    NULL CHECK (imagen IS NULL OR length(imagen) = 32),  -- id hex de la app
    anonimo     INTEGER NOT NULL DEFAULT 0 CHECK (anonimo IN (0, 1)),
    CHECK ((borrado_en IS NULL) = (borrado_por IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_respuestas_hilo  ON respuestas (hilo_id, id);
CREATE INDEX IF NOT EXISTS ix_respuestas_autor ON respuestas (autor_id);

CREATE TABLE IF NOT EXISTS publicaciones (
    id               INTEGER PRIMARY KEY,
    vendedor_id      INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    titulo           TEXT    NOT NULL CHECK (length(titulo) BETWEEN 1 AND 120),
    descripcion      TEXT    NOT NULL DEFAULT '' CHECK (length(descripcion) <= 2000),
    precio_centavos  INTEGER NOT NULL CHECK (precio_centavos BETWEEN 1 AND 100000000),
    categoria        TEXT    NOT NULL CHECK (categoria IN
                     ('Electrónica', 'Hogar', 'Ropa', 'Vehículos', 'Libros', 'Otros')),
    zona             TEXT    NOT NULL CHECK (length(zona) BETWEEN 1 AND 60),
    estado           TEXT    NOT NULL DEFAULT 'disponible'
                     CHECK (estado IN ('disponible', 'pendiente', 'vendido')),
    comprador_id     INTEGER NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    version          INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    creado           TEXT    NOT NULL,
    vendido_en       TEXT    NULL,
    borrado_en       TEXT    NULL,
    borrado_por      INTEGER NULL REFERENCES usuarios(id),
    imagenes         TEXT    NOT NULL DEFAULT '[]',   -- JSON: lista de 0-4 ids de 32 hex
    -- "vendido" <=> hay comprador y fecha de venta (nunca uno sin el otro)
    CHECK ((estado = 'vendido') = (comprador_id IS NOT NULL)),
    CHECK ((estado = 'vendido') = (vendido_en  IS NOT NULL)),
    CHECK (comprador_id IS NULL OR comprador_id <> vendedor_id),
    CHECK ((borrado_en IS NULL) = (borrado_por IS NULL))
);
-- Listado de la tienda: solo no vendidas ni borradas, por fecha.
CREATE INDEX IF NOT EXISTS ix_pub_listado
    ON publicaciones (categoria, creado DESC)
    WHERE estado <> 'vendido' AND borrado_en IS NULL;
CREATE INDEX IF NOT EXISTS ix_pub_vendedor  ON publicaciones (vendedor_id, estado);
CREATE INDEX IF NOT EXISTS ix_pub_comprador ON publicaciones (comprador_id)
    WHERE comprador_id IS NOT NULL;

-- Una calificación por venta (UNIQUE publicacion_id). vendedor_id y comprador_id
-- se copian de la publicación en resolver() (desnormalización deliberada para el
-- perfil del vendedor); el CHECK impide autocalificarse.
CREATE TABLE IF NOT EXISTS calificaciones (
    id              INTEGER PRIMARY KEY,
    publicacion_id  INTEGER NOT NULL UNIQUE REFERENCES publicaciones(id) ON DELETE RESTRICT,
    comprador_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    vendedor_id     INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    estrellas       INTEGER NOT NULL CHECK (estrellas BETWEEN 1 AND 5),
    comentario      TEXT    NOT NULL DEFAULT '' CHECK (length(comentario) <= 500),
    creado          TEXT    NOT NULL,
    borrado_en      TEXT    NULL,           -- borrar_calificacion (moderador)
    borrado_por     INTEGER NULL REFERENCES usuarios(id),
    CHECK (comprador_id <> vendedor_id),
    CHECK ((borrado_en IS NULL) = (borrado_por IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_calif_vendedor ON calificaciones (vendedor_id, creado DESC);

-- Pareja normalizada: usuario_a < usuario_b, así (ana, luis) y (luis, ana) son
-- la misma conversación. SQLite trata los NULL como distintos en UNIQUE, por eso
-- la unicidad se impone con un índice sobre COALESCE(publicacion_id, 0):
-- sin él podrían existir dos chats generales entre las mismas personas.
CREATE TABLE IF NOT EXISTS conversaciones (
    id              INTEGER PRIMARY KEY,
    usuario_a       INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    usuario_b       INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    publicacion_id  INTEGER NULL REFERENCES publicaciones(id) ON DELETE RESTRICT,
    creado          TEXT    NOT NULL,
    CHECK (usuario_a < usuario_b)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_conv_pareja
    ON conversaciones (usuario_a, usuario_b, COALESCE(publicacion_id, 0));
CREATE INDEX IF NOT EXISTS ix_conv_usuario_b   ON conversaciones (usuario_b);
CREATE INDEX IF NOT EXISTS ix_conv_publicacion ON conversaciones (publicacion_id)
    WHERE publicacion_id IS NOT NULL;           -- consulta "interesados"

-- seq = seq de la operación enviar_mensaje: único y global (orden total del chat).
CREATE TABLE IF NOT EXISTS mensajes (
    id                 INTEGER PRIMARY KEY,
    conversacion_id    INTEGER NOT NULL REFERENCES conversaciones(id) ON DELETE RESTRICT,
    autor_id           INTEGER NOT NULL REFERENCES usuarios(id)       ON DELETE RESTRICT,
    contenido_cifrado  TEXT    NOT NULL,      -- token Fernet generado por la app
    seq                INTEGER NOT NULL UNIQUE,
    creado             TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_mensajes_conv ON mensajes (conversacion_id, seq);

CREATE TABLE IF NOT EXISTS auditoria (
    id          INTEGER PRIMARY KEY,
    usuario_id  INTEGER NULL REFERENCES usuarios(id) ON DELETE SET NULL,
    evento      TEXT    NOT NULL,
    detalle     TEXT    NOT NULL DEFAULT '',
    creado      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_auditoria_creado ON auditoria (creado);

-- ---------------------------------------------------------- replicación
-- No entran en resumen(): ese hash cubre solo las tablas de negocio de arriba,
-- recorridas en orden de PRIMARY KEY.

CREATE TABLE IF NOT EXISTS log_operaciones (
    seq           INTEGER PRIMARY KEY CHECK (seq >= 1),
    epoca         INTEGER NOT NULL CHECK (epoca >= 0),
    tipo          TEXT    NOT NULL,
    datos         TEXT    NOT NULL,           -- JSON ya resuelto (sort_keys, ensure_ascii=False)
    nivel         TEXT    NOT NULL CHECK (nivel IN ('inmediato', 'mayoria', 'mayoria_sesion')),
    estado        TEXT    NOT NULL CHECK (estado IN ('pendiente', 'confirmada')),
    id_solicitud  TEXT    NULL UNIQUE,        -- NULL permitido (ops internas); repetidos no
    ts            TEXT    NOT NULL,
    hash          TEXT    NOT NULL CHECK (length(hash) = 64)
);
CREATE INDEX IF NOT EXISTS ix_log_pendientes ON log_operaciones (seq) WHERE estado = 'pendiente';

-- Claves: ultimo_seq, seq_confirmado, epoca.
CREATE TABLE IF NOT EXISTS estado_nodo (
    clave  TEXT PRIMARY KEY CHECK (clave IN ('ultimo_seq', 'seq_confirmado', 'epoca')),
    valor  INTEGER NOT NULL
);
INSERT OR IGNORE INTO estado_nodo (clave, valor) VALUES
    ('ultimo_seq', 0), ('seq_confirmado', 0), ('epoca', 0);
"""

# Tablas que entran en resumen(); si los tres nodos están iguales, el hash sale igual.
TABLAS_NEGOCIO = ("usuarios", "categorias", "hilos", "respuestas", "publicaciones",
                  "calificaciones", "conversaciones", "mensajes", "auditoria")

# Columnas que se agregaron después de la primera versión (por ejemplo la imagen de las
# respuestas). Una base vieja no las tiene y se le agregan con ALTER TABLE al abrirla.
COLUMNAS_NUEVAS = (
    ("respuestas", "imagen", "TEXT NULL CHECK (imagen IS NULL OR length(imagen) = 32)"),
    ("respuestas", "anonimo", "INTEGER NOT NULL DEFAULT 0 CHECK (anonimo IN (0, 1))"),
    ("publicaciones", "imagenes", "TEXT NOT NULL DEFAULT '[]'"),
)

_COLS = "seq, epoca, tipo, datos, nivel, estado, id_solicitud, ts, hash"


class HuecoEnLog(Exception):
    """Llegó una operación pero faltan las anteriores. Por ejemplo, tengo hasta la 10 y llega la 12."""

    def __init__(self, desde: int):
        super().__init__(f"hueco en el log: faltan operaciones desde seq {desde}")
        self.desde = desde


def _aOperacion(r) -> Operacion:
    """Convierte un renglón de log_operaciones en un objeto Operacion."""
    return Operacion(seq=r[0], epoca=r[1], tipo=r[2], datos=json.loads(r[3]), nivel=r[4],
                     estado=r[5], id_solicitud=r[6], ts=r[7], hash=r[8])


def _migrar(con: sqlite3.Connection) -> None:
    """Agrega las COLUMNAS_NUEVAS que le falten a la base."""
    for tabla, columna, definicion in COLUMNAS_NUEVAS:
        if columna not in [c[1] for c in con.execute(f"PRAGMA table_info({tabla})")]:
            con.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}")


class Almacen:
    """
    Acceso a la base del nodo. Todas las escrituras pasan por un candado (RLock) porque
    los hilos de replicación y las peticiones HTTP usan la misma conexión.
    `aplicar` es la función que traduce una operación a INSERT/UPDATE (está en operaciones.py).
    """

    def __init__(self, ruta: Path, aplicar: Callable[[sqlite3.Connection, Operacion], None]):
        self.ruta = Path(ruta)
        self._aplicar = aplicar
        self._lock = threading.RLock()
        self._con = sqlite3.connect(self.ruta, check_same_thread=False, isolation_level=None)
        try:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA foreign_keys=ON")
            self._con.executescript(ESQUEMA)
            _migrar(self._con)
        except BaseException:
            self._con.close()   # por ejemplo, si el archivo no es una base SQLite
            raise

    # ---- Estado del nodo (tabla estado_nodo) ----
    def _estado(self, clave: str) -> int:
        with self._lock:
            return self._con.execute("SELECT valor FROM estado_nodo WHERE clave=?", (clave,)).fetchone()[0]

    def _fijar(self, clave: str, valor: int) -> None:
        self._con.execute("UPDATE estado_nodo SET valor=? WHERE clave=?", (valor, clave))

    def ultimoSeq(self) -> int:
        return self._estado("ultimo_seq")

    def seq_confirmado(self) -> int:
        return self._estado("seq_confirmado")

    def epoca(self) -> int:
        return self._estado("epoca")

    def fijarEpoca(self, n: int) -> None:
        with self._lock:
            self._fijar("epoca", n)

    def hashDe(self, seq: int) -> str | None:
        with self._lock:
            r = self._con.execute("SELECT hash FROM log_operaciones WHERE seq=?", (seq,)).fetchone()
        return r[0] if r else None

    # ---- Escritura ----
    def registrar(self, op: Operacion) -> bool:
        """
        Guarda una operación en el log y la aplica a las tablas, todo en una transacción.

        Pasos:
          1. Si ya la tengo (seq repetido) regresa False sin hacer nada.
          2. Si falta alguna anterior lanza HuecoEnLog.
          3. Calcula el hash con el de la operación anterior y lo compara con el que traía.
          4. Inserta en el log, aplica el cambio y avanza ultimo_seq.
        """
        with self._lock:
            ultimo = self.ultimoSeq()
            if op.seq <= ultimo:
                return False
            if op.seq > ultimo + 1:
                raise HuecoEnLog(ultimo + 1)
            anterior = self.hashDe(op.seq - 1)
            if anterior is None and op.seq == 1:
                anterior = HASH_INICIAL
            if anterior is None:
                # Pasa cuando el log se recortó o se restauró de un checkpoint: no hay
                # operación anterior con qué comparar, así que se usa el hash que trae.
                if not op.hash:
                    raise ValueError(f"no hay hash previo para calcular seq {op.seq}")
                h = op.hash
            else:
                h = calcularHash(op.seq, op.tipo, op.datos, anterior)
                if op.hash and op.hash != h:
                    raise ValueError(f"hash inválido en seq {op.seq}: la cadena no coincide")
            datos = json.dumps(op.datos, sort_keys=True, ensure_ascii=False)
            self._con.execute("BEGIN IMMEDIATE")
            try:
                self._con.execute(
                    f"INSERT INTO log_operaciones ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?)",
                    (op.seq, op.epoca, op.tipo, datos, op.nivel, op.estado, op.id_solicitud, op.ts, h))
                self._aplicar(self._con, op)
                self._fijar("ultimo_seq", op.seq)
                self._con.execute("COMMIT")
            except BaseException:
                self._con.execute("ROLLBACK")
                raise
            op.hash = h
            return True

    def confirmarHasta(self, seq: int) -> None:
        """Marca como confirmadas las operaciones hasta `seq` (ya las tiene la mayoría)."""
        with self._lock:
            tope = min(seq, self.ultimoSeq())
            if tope <= self.seq_confirmado():
                return
            self._con.execute("BEGIN IMMEDIATE")
            try:
                self._con.execute("UPDATE log_operaciones SET estado='confirmada' "
                                  "WHERE seq<=? AND estado='pendiente'", (tope,))
                self._fijar("seq_confirmado", tope)
                self._con.execute("COMMIT")
            except BaseException:
                self._con.execute("ROLLBACK")
                raise

    def truncarLogAntesDe(self, seq: int) -> None:
        """
        Borra del log las operaciones viejas (las que ya quedaron en un checkpoint).
        La última nunca se borra, porque su hash hace falta para encadenar la siguiente.
        """
        with self._lock:
            seq = min(seq, self.ultimoSeq())
            self._con.execute("DELETE FROM log_operaciones WHERE seq<?", (seq,))

    # ---- Lectura ----
    def logDesde(self, seq: int, limite: int = 500) -> list[Operacion]:
        """Operaciones a partir de `seq`, de 500 en 500. Se usa para poner al día a otro nodo."""
        with self._lock:
            filas = self._con.execute(
                f"SELECT {_COLS} FROM log_operaciones WHERE seq>=? ORDER BY seq LIMIT ?",
                (seq, limite)).fetchall()
        return [_aOperacion(r) for r in filas]

    def seqMinimoEnLog(self) -> int:
        """La operación más vieja que sigue en el log. Si está vacío, la siguiente que vendría."""
        with self._lock:
            r = self._con.execute("SELECT MIN(seq) FROM log_operaciones").fetchone()[0]
            return r if r is not None else self.ultimoSeq() + 1

    def buscarPorIdSolicitud(self, id_: str) -> Operacion | None:
        """Para no aplicar dos veces la misma petición (por ejemplo, si el usuario da doble clic)."""
        with self._lock:
            r = self._con.execute(f"SELECT {_COLS} FROM log_operaciones WHERE id_solicitud=?",
                                  (id_,)).fetchone()
        return _aOperacion(r) if r else None

    def leer(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """
        Ejecuta `fn` con una conexión nueva de solo lectura.
        Cada lectura abre la suya, así no se bloquean con las escrituras (WAL lo permite).
        """
        con = sqlite3.connect(f"{self.ruta.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            con.execute("PRAGMA foreign_keys=ON")
            return fn(con)
        finally:
            con.close()

    def resumen(self) -> dict:
        """Hash de todas las tablas de negocio. Sirve para comprobar que dos nodos tienen lo mismo."""
        def calcular(con: sqlite3.Connection) -> dict:
            con.execute("BEGIN")  # todas las tablas se leen en el mismo momento
            h = hashlib.sha256()
            for tabla in TABLAS_NEGOCIO:
                info = sorted((c for c in con.execute(f"PRAGMA table_info({tabla})") if c[5]),
                              key=lambda c: c[5])
                orden = ", ".join(c[1] for c in info)
                h.update(f"#{tabla}\n".encode("utf-8"))
                for fila in con.execute(f"SELECT * FROM {tabla} ORDER BY {orden}"):
                    h.update(json.dumps(fila, sort_keys=True, ensure_ascii=False).encode("utf-8"))
                    h.update(b"\n")
            conf = con.execute("SELECT valor FROM estado_nodo WHERE clave='seq_confirmado'").fetchone()[0]
            return {"seq_confirmado": conf, "hash_datos": h.hexdigest()}
        return self.leer(calcular)

    def verificarCadena(self, desde: int = 1) -> bool:
        """Recalcula los hashes del log para ver que nadie lo haya alterado."""
        with self._lock:
            filas = self._con.execute("SELECT seq, tipo, datos, hash FROM log_operaciones "
                                      "WHERE seq>=? ORDER BY seq", (desde,)).fetchall()
            previo = self.hashDe(desde - 1)
        for seq, tipo, datos, hash_ in filas:
            if seq == 1:
                previo = HASH_INICIAL
            # Si el log está recortado la primera operación no tiene con qué compararse;
            # su hash se toma como punto de partida.
            if previo is not None and hash_ != calcularHash(seq, tipo, json.loads(datos), previo):
                return False
            previo = hash_
        return True

    # ---- Checkpoints (copias completas de la base) ----
    def respaldarEn(self, destino: Path) -> int:
        """
        Copia toda la base a `destino` con la función backup de SQLite.
        Regresa hasta qué seq quedó incluido. La copia queda en un solo archivo (sin -wal).
        """
        with self._lock:
            seq = self.ultimoSeq()
            dst = sqlite3.connect(destino)
            try:
                self._con.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
        return seq

    def restaurarDesde(self, origen: Path) -> None:
        """
        Cambia todo el contenido de esta base por el de `origen` (un checkpoint).
        Se hace en una sola transacción y sin cerrar la conexión.
        """
        # Se abre en solo lectura: si `origen` no existe, falla en lugar de crear una base vacía.
        src = sqlite3.connect(f"{Path(origen).resolve().as_uri()}?mode=ro", uri=True)
        with self._lock:
            try:
                src.backup(self._con)
            finally:
                src.close()
            # El checkpoint puede venir de una versión vieja del esquema, por eso se migra otra vez.
            _migrar(self._con)

    def cerrar(self) -> None:
        with self._lock:
            self._con.close()
