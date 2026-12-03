"""
Reglas de negocio del sistema.

Cada tipo de operación tiene dos funciones:
  1. Resolver (_rAlgo). Solo corre en el primario: valida la solicitud contra la base y decide
     todo lo que cambia, por ejemplo los ids nuevos, la fecha y la versión. Lo decidido se guarda
     en op.datos.
  2. Aplicar (_aAlgo). Corre en todos los nodos: solo escribe lo que viene en op.datos, sin
     decidir nada. Así, con las mismas operaciones, todos los nodos quedan iguales.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from nodo.modelo import Operacion

# La app tiene una copia de esta lista (tienda.CATEGORIAS); si se cambia aquí, hay que cambiarla allá.
CATEGORIAS_TIENDA = ("Electrónica", "Hogar", "Ropa", "Vehículos", "Libros", "Otros")
ROLES = ("usuario", "moderador", "admin")
PRECIO_MAXIMO = Decimal("1000000")
_RE_NOMBRE = re.compile(r"[a-z0-9_]{3,30}")
_RE_IMAGEN = re.compile(r"[0-9a-f]{32}")
_RE_PRECIO = re.compile(r"[0-9]+(\.[0-9]{1,2})?")   # por ejemplo 150, 150.5 o 150.50

# Nivel de confirmación de cada tipo (ver replicacion.py):
#   - inmediato: el foro. Responde rápido; perder un post en una falla no es grave.
#   - mayoria: lo importante, por ejemplo cuentas, ventas y calificaciones.
#   - mayoria_sesion: el chat (igual que mayoría; la app agrega la garantía de sesión).
NIVEL_POR_TIPO = {
    **dict.fromkeys(("crear_hilo", "responder"), "inmediato"),
    **dict.fromkeys(("abrir_conversacion", "enviar_mensaje"), "mayoria_sesion"),
    **dict.fromkeys(("crear_usuario", "cambiar_rol", "cambiar_contrasena", "borrar_respuesta",
                     "publicar", "editar_publicacion", "cambiar_estado", "marcar_vendido",
                     "borrar_publicacion", "calificar", "borrar_calificacion", "auditar", "sql"),
                    "mayoria"),
}


class ErrorNegocio(Exception):
    """Una regla de negocio que no se cumple. Se le contesta a la app con su status y su mensaje."""

    def __init__(self, status: int, codigo: str, mensaje: str):
        super().__init__(f"{status} {codigo}: {mensaje}")
        self.status = status
        self.codigo = codigo
        self.mensaje = mensaje


@dataclass
class Resolucion:
    """
    Lo que regresa un resolvedor.
    registrar=False quiere decir que no hay nada que guardar; por ejemplo, un chat que ya existía.
    """

    datos: dict = field(default_factory=dict)
    registrar: bool = True


# ---- Validaciones comunes ----

def _invalido(mensaje: str, codigo: str = "campo_invalido") -> ErrorNegocio:
    return ErrorNegocio(400, codigo, mensaje)


def _noEncontrado(que: str) -> ErrorNegocio:
    return ErrorNegocio(404, "no_encontrado", f"No se encontró {que}.")


def _prohibido(mensaje: str = "No tienes permiso para hacer esto.") -> ErrorNegocio:
    return ErrorNegocio(403, "prohibido", mensaje)


def _entero(sol: dict, campo: str) -> int:
    v = sol.get(campo)
    if isinstance(v, bool) or not isinstance(v, int):
        raise _invalido(f"El campo {campo} debe ser un número entero.")
    return v


def _texto(sol: dict, campo: str, minimo: int, maximo: int) -> str:
    # Texto con largo entre mínimo y máximo. El mínimo se cuenta sin espacios: "   " no es un título.
    v = sol.get(campo)
    if v is None and minimo == 0:
        v = ""
    if not isinstance(v, str):
        raise _invalido(f"El campo {campo} debe ser texto.")
    if len(v) > maximo or len(v.strip()) < minimo:
        rango = f"entre {minimo} y {maximo}" if minimo else f"de hasta {maximo}"
        raise _invalido(f"El campo {campo} debe tener una longitud {rango} caracteres.")
    return v


def _imagenValida(v) -> bool:
    # Un id de imagen son 32 caracteres hexadecimales (lo genera imagenes.py en la app).
    return isinstance(v, str) and _RE_IMAGEN.fullmatch(v) is not None


def _imagenOpcional(sol: dict) -> str | None:
    v = sol.get("imagen")
    if v is None:
        return None
    if not _imagenValida(v):
        raise _invalido("La imagen no es válida.", "imagen_invalida")
    return v


def _imagenes(sol: dict) -> list[str]:
    v = sol.get("imagenes")
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > 4 or not all(_imagenValida(i) for i in v):
        raise _invalido("Las imágenes no son válidas (hasta 4).", "imagen_invalida")
    return list(v)


def _anonimo(sol: dict) -> int:
    # Acepta True/False o 0/1 y regresa 0 o 1, que es como se guarda en SQLite.
    v = sol.get("anonimo", 0)
    if isinstance(v, bool) or (isinstance(v, int) and v in (0, 1)):
        return int(v)
    raise _invalido("El campo anonimo debe ser verdadero o falso.")


def _siguienteId(conn: sqlite3.Connection, tabla: str) -> int:
    # El primario decide aquí el id y lo manda en op.datos, así todas las réplicas usan el mismo.
    return conn.execute(f"SELECT COALESCE(MAX(id), 0) + 1 FROM {tabla}").fetchone()[0]


def _fila(conn: sqlite3.Connection, sql: str, params: tuple = ()):
    return conn.execute(sql, params).fetchone()


def _usuario(conn: sqlite3.Connection, usuarioId: int):
    f = _fila(conn, "SELECT id, nombre, rol FROM usuarios WHERE id=?", (usuarioId,))
    if f is None:
        raise _noEncontrado("al usuario")
    return f


def _actor(conn: sqlite3.Connection, sol: dict, roles: tuple | None = None):
    """Quién hace la operación. El rol se lee de la base, nunca de la solicitud."""
    f = _usuario(conn, _entero(sol, "actor_id"))
    if roles is not None and f[2] not in roles:
        raise _prohibido("Solo un moderador o administrador puede hacer esto.")
    return f


def _parsearPrecio(valor) -> int:
    """
    Convierte el precio a centavos; por ejemplo "150.50" da 15050.
    Se usa Decimal porque con float hay errores de redondeo (0.1 + 0.2 no da 0.3 exacto).
    """
    err = _invalido("El precio debe ser un número mayor que 0, hasta 1,000,000 y con máximo 2 decimales.",
                    "precio_invalido")
    if isinstance(valor, bool) or not isinstance(valor, (str, int)):
        raise err
    texto = str(valor)
    if not _RE_PRECIO.fullmatch(texto):
        raise err
    try:
        d = Decimal(texto)
    except InvalidOperation:
        raise err from None
    if not d.is_finite() or d <= 0 or d > PRECIO_MAXIMO:
        raise err
    if d != d.quantize(Decimal("0.01")):
        raise err
    return int(d * 100)


def _categoriaTienda(sol: dict) -> str:
    c = sol.get("categoria")
    if c not in CATEGORIAS_TIENDA:
        raise _invalido("La categoría no es válida.")
    return c


def _publicacionViva(conn: sqlite3.Connection, pubId: int):
    """
    La publicación si no está borrada, o 404.
    Columnas: id, vendedor_id, estado, comprador_id, version, titulo, descripcion,
    precio_centavos, categoria y zona.
    """
    f = _fila(conn, "SELECT id, vendedor_id, estado, comprador_id, version, titulo, descripcion, "
                    "precio_centavos, categoria, zona FROM publicaciones "
                    "WHERE id=? AND borrado_en IS NULL", (pubId,))
    if f is None:
        raise _noEncontrado("la publicación")
    return f


def _exigirModificable(conn: sqlite3.Connection, sol: dict, actorId: int):
    """
    Revisiones antes de editar, cambiar el estado o vender:
      1. que la publicación sea del vendedor (403),
      2. que no esté vendida (409),
      3. que la versión coincida; si no, alguien la cambió mientras la veías (409).
    """
    pub = _publicacionViva(conn, _entero(sol, "publicacion_id"))
    if pub[1] != actorId:
        raise _prohibido("Solo el vendedor puede modificar esta publicación.")
    if pub[2] == "vendido":
        nombre = _usuario(conn, pub[3])[1]
        raise ErrorNegocio(409, "ya_vendida", f"Esta publicación ya se marcó como vendido a {nombre}.")
    if _entero(sol, "version") != pub[4]:
        raise ErrorNegocio(409, "version_vieja",
                           "La publicación cambió mientras la veías. Recarga la página e inténtalo de nuevo.")
    return pub


# Agrega a op.datos el renglón de auditoría, con su id ya decidido, para que todos lo inserten igual.
def _auditoria(conn: sqlite3.Connection, datos: dict, usuarioId: int | None, evento: str,
               detalle: str, ahora: str) -> None:
    datos["auditoria_id"] = _siguienteId(conn, "auditoria")
    datos["auditoria"] = {"usuario_id": usuarioId, "evento": evento, "detalle": detalle, "creado": ahora}


def _insertarAuditoria(conn: sqlite3.Connection, d: dict) -> None:
    a = d["auditoria"]
    conn.execute("INSERT INTO auditoria (id, usuario_id, evento, detalle, creado) VALUES (?,?,?,?,?)",
                 (d["auditoria_id"], a["usuario_id"], a["evento"], a["detalle"], a["creado"]))


# ---- Resolvedores (solo en el primario) ----

def _rCrearUsuario(conn, sol, ahora):
    nombre = sol.get("nombre")
    if not isinstance(nombre, str) or not _RE_NOMBRE.fullmatch(nombre):
        raise _invalido("El nombre debe tener de 3 a 30 caracteres: minúsculas, números o guion bajo.")
    h = _texto(sol, "hash_contrasena", 1, 200)
    rol = sol.get("rol", "usuario")
    if rol not in ROLES:
        raise _invalido("El rol no es válido.")
    # Solo la cuenta semilla (el admin que crea auth al arrancar) puede nacer con otro rol.
    if rol != "usuario" and sol.get("semilla") is not True:
        raise _prohibido("No puedes crear una cuenta con ese rol.")
    if _fila(conn, "SELECT 1 FROM usuarios WHERE nombre=?", (nombre,)):
        raise ErrorNegocio(409, "usuario_existente", "Ese nombre de usuario ya está en uso.")
    return Resolucion({"id": _siguienteId(conn, "usuarios"), "nombre": nombre,
                       "hash_contrasena": h, "rol": rol, "creado": ahora})


def _rCambiarRol(conn, sol, ahora):
    actor = _actor(conn, sol, ("admin",))
    objetivo = _usuario(conn, _entero(sol, "usuario_id"))
    rol = sol.get("rol")
    if rol not in ROLES:
        raise _invalido("El rol no es válido.")
    # No se permite dejar el sistema sin ningún admin.
    if objetivo[2] == "admin" and rol != "admin" and _fila(
            conn, "SELECT COUNT(*) FROM usuarios WHERE rol='admin'")[0] <= 1:
        raise ErrorNegocio(409, "ultimo_admin", "No se puede quitar el rol al último administrador.")
    d = {"usuario_id": objetivo[0], "rol": rol}
    _auditoria(conn, d, actor[0], "cambiar_rol", f"usuario {objetivo[0]}: {objetivo[2]} -> {rol}", ahora)
    return Resolucion(d)


def _rCambiarContrasena(conn, sol, ahora):
    actor = _actor(conn, sol)
    if "usuario_id" in sol and sol["usuario_id"] != actor[0]:
        raise _prohibido("Solo puedes cambiar tu propia contraseña.")
    d = {"usuario_id": actor[0], "hash_contrasena": _texto(sol, "hash_contrasena", 1, 200)}
    _auditoria(conn, d, actor[0], "cambiar_contrasena", f"usuario {actor[0]}", ahora)
    return Resolucion(d)


def _rCrearHilo(conn, sol, ahora):
    # Un hilo son dos renglones: uno en hilos y su primer post (el OP) en respuestas.
    actor = _actor(conn, sol)
    cat = _entero(sol, "categoria_id")
    if _fila(conn, "SELECT 1 FROM categorias WHERE id=?", (cat,)) is None:
        raise _noEncontrado("la categoría")
    return Resolucion({"hilo_id": _siguienteId(conn, "hilos"),
                       "respuesta_id": _siguienteId(conn, "respuestas"),
                       "categoria_id": cat, "autor_id": actor[0],
                       "titulo": _texto(sol, "titulo", 1, 120),
                       "contenido": _texto(sol, "contenido", 1, 5000), "creado": ahora,
                       "imagen": _imagenOpcional(sol), "anonimo": _anonimo(sol)})


def _rResponder(conn, sol, ahora):
    actor = _actor(conn, sol)
    hilo = _entero(sol, "hilo_id")
    contenido = _texto(sol, "contenido", 1, 5000)
    if _fila(conn, "SELECT 1 FROM hilos WHERE id=?", (hilo,)) is None:
        raise _noEncontrado("el hilo")
    return Resolucion({"id": _siguienteId(conn, "respuestas"), "hilo_id": hilo,
                       "autor_id": actor[0], "contenido": contenido, "creado": ahora,
                       "imagen": _imagenOpcional(sol), "anonimo": _anonimo(sol)})


def _rBorrarRespuesta(conn, sol, ahora):
    actor = _actor(conn, sol, ("moderador", "admin"))
    rid = _entero(sol, "respuesta_id")
    if _fila(conn, "SELECT 1 FROM respuestas WHERE id=? AND borrado_en IS NULL", (rid,)) is None:
        raise _noEncontrado("la respuesta")
    d = {"respuesta_id": rid, "borrado_en": ahora, "borrado_por": actor[0]}
    _auditoria(conn, d, actor[0], "borrar_respuesta", f"respuesta {rid}", ahora)
    return Resolucion(d)


def _rPublicar(conn, sol, ahora):
    actor = _actor(conn, sol)
    return Resolucion({"id": _siguienteId(conn, "publicaciones"), "vendedor_id": actor[0],
                       "titulo": _texto(sol, "titulo", 1, 120),
                       "descripcion": _texto(sol, "descripcion", 0, 2000),
                       "precio_centavos": _parsearPrecio(sol.get("precio")),
                       "categoria": _categoriaTienda(sol),
                       "zona": _texto(sol, "zona", 1, 60), "creado": ahora,
                       "imagenes": _imagenes(sol)})


def _rEditarPublicacion(conn, sol, ahora):
    actor = _actor(conn, sol)
    pub = _exigirModificable(conn, sol, actor[0])
    d = {"publicacion_id": pub[0], "titulo": pub[5], "descripcion": pub[6], "precio_centavos": pub[7],
         "categoria": pub[8], "zona": pub[9], "version": pub[4] + 1}
    if "titulo" in sol:
        d["titulo"] = _texto(sol, "titulo", 1, 120)
    if "descripcion" in sol:
        d["descripcion"] = _texto(sol, "descripcion", 0, 2000)
    if "precio" in sol:
        d["precio_centavos"] = _parsearPrecio(sol["precio"])
    if "categoria" in sol:
        d["categoria"] = _categoriaTienda(sol)
    if "zona" in sol:
        d["zona"] = _texto(sol, "zona", 1, 60)
    return Resolucion(d)


def _rCambiarEstado(conn, sol, ahora):
    actor = _actor(conn, sol)
    estado = sol.get("estado")
    if estado not in ("disponible", "pendiente"):
        raise _invalido("El estado debe ser disponible o pendiente.")
    pub = _exigirModificable(conn, sol, actor[0])
    return Resolucion({"publicacion_id": pub[0], "estado": estado, "version": pub[4] + 1})


def _rMarcarVendido(conn, sol, ahora):
    actor = _actor(conn, sol)
    comprador = _entero(sol, "comprador_id")
    pub = _exigirModificable(conn, sol, actor[0])
    if comprador == actor[0]:
        raise _invalido("No puedes venderte a ti mismo.", "comprador_invalido")
    # Solo se puede vender a alguien que escribió por el chat de esta publicación.
    interesado = _fila(conn, "SELECT 1 FROM conversaciones WHERE publicacion_id=? "
                             "AND ((usuario_a=? AND usuario_b=?) OR (usuario_a=? AND usuario_b=?))",
                       (pub[0], min(actor[0], comprador), max(actor[0], comprador),
                        min(actor[0], comprador), max(actor[0], comprador)))
    if interesado is None:
        raise _invalido("El comprador debe ser alguien que te escribió sobre esta publicación.",
                        "comprador_invalido")
    d = {"publicacion_id": pub[0], "comprador_id": comprador, "vendido_en": ahora, "version": pub[4] + 1}
    _auditoria(conn, d, actor[0], "marcar_vendido", f"publicacion {pub[0]} a usuario {comprador}", ahora)
    return Resolucion(d)


def _rBorrarPublicacion(conn, sol, ahora):
    actor = _actor(conn, sol)
    pub = _publicacionViva(conn, _entero(sol, "publicacion_id"))
    # El moderador puede borrar cualquiera; el vendedor, solo las suyas y si no se han vendido.
    if actor[2] not in ("moderador", "admin"):
        if pub[1] != actor[0]:
            raise _prohibido("Solo el vendedor o un moderador puede borrar esta publicación.")
        if pub[2] == "vendido":
            raise _prohibido("No puedes borrar una publicación ya vendida.")
    d = {"publicacion_id": pub[0], "borrado_en": ahora, "borrado_por": actor[0]}
    _auditoria(conn, d, actor[0], "borrar_publicacion", f"publicacion {pub[0]}", ahora)
    return Resolucion(d)


def _rCalificar(conn, sol, ahora):
    actor = _actor(conn, sol)
    pub = _publicacionViva(conn, _entero(sol, "publicacion_id"))
    estrellas = _entero(sol, "estrellas")
    if not 1 <= estrellas <= 5:
        raise _invalido("Las estrellas deben ser de 1 a 5.")
    comentario = _texto(sol, "comentario", 0, 500)
    if pub[2] != "vendido":
        raise _invalido("Solo se puede calificar una publicación vendida.", "no_vendida")
    if pub[3] != actor[0]:
        raise _prohibido("Solo el comprador puede calificar esta venta.")
    if _fila(conn, "SELECT 1 FROM calificaciones WHERE publicacion_id=?", (pub[0],)):
        raise ErrorNegocio(409, "ya_calificada", "Esta venta ya fue calificada.")
    d = {"id": _siguienteId(conn, "calificaciones"), "publicacion_id": pub[0],
         "comprador_id": actor[0], "vendedor_id": pub[1], "estrellas": estrellas,
         "comentario": comentario, "creado": ahora}
    _auditoria(conn, d, actor[0], "calificar", f"publicacion {pub[0]}: {estrellas} estrellas", ahora)
    return Resolucion(d)


def _rBorrarCalificacion(conn, sol, ahora):
    actor = _actor(conn, sol, ("moderador", "admin"))
    cid = _entero(sol, "calificacion_id")
    if _fila(conn, "SELECT 1 FROM calificaciones WHERE id=? AND borrado_en IS NULL", (cid,)) is None:
        raise _noEncontrado("la calificación")
    d = {"calificacion_id": cid, "borrado_en": ahora, "borrado_por": actor[0]}
    _auditoria(conn, d, actor[0], "borrar_calificacion", f"calificacion {cid}", ahora)
    return Resolucion(d)


def _rAbrirConversacion(conn, sol, ahora):
    actor = _actor(conn, sol)
    otro = _entero(sol, "otro_id")
    pubId = sol.get("publicacion_id")
    if actor[0] == otro:
        raise _invalido("No puedes abrir una conversación contigo mismo.")
    _usuario(conn, otro)
    if pubId is not None:
        if isinstance(pubId, bool) or not isinstance(pubId, int):
            raise _invalido("El campo publicacion_id debe ser un número entero.")
        pub = _publicacionViva(conn, pubId)
        if pub[1] != otro:
            raise _invalido("Solo puedes escribirle al vendedor de la publicación.")
        if pub[2] == "vendido":
            nombre = _usuario(conn, pub[3])[1]
            raise ErrorNegocio(409, "ya_vendida", f"Esta publicación ya se marcó como vendido a {nombre}.")
    a, b = min(actor[0], otro), max(actor[0], otro)   # el id menor siempre va en usuario_a
    existente = _fila(conn, "SELECT id FROM conversaciones WHERE usuario_a=? AND usuario_b=? "
                            "AND COALESCE(publicacion_id, 0)=COALESCE(?, 0)", (a, b, pubId))
    if existente:
        return Resolucion({"conversacion_id": existente[0]}, registrar=False)   # ya existía: no se guarda nada
    return Resolucion({"id": _siguienteId(conn, "conversaciones"), "usuario_a": a, "usuario_b": b,
                       "publicacion_id": pubId, "creado": ahora})


def _rEnviarMensaje(conn, sol, ahora):
    actor = _actor(conn, sol)
    cid = _entero(sol, "conversacion_id")
    cifrado = sol.get("contenido_cifrado")
    if not isinstance(cifrado, str) or not cifrado:
        raise _invalido("El mensaje no puede estar vacío.")
    conv = _fila(conn, "SELECT usuario_a, usuario_b FROM conversaciones WHERE id=?", (cid,))
    if conv is None:
        raise _noEncontrado("la conversación")
    if actor[0] not in conv:
        raise _prohibido("No participas en esta conversación.")
    # El texto llega cifrado desde la app; el nodo nunca lo puede leer.
    return Resolucion({"id": _siguienteId(conn, "mensajes"), "conversacion_id": cid,
                       "autor_id": actor[0], "contenido_cifrado": cifrado, "creado": ahora})


def _rAuditar(conn, sol, ahora):
    uid = sol.get("usuario_id")
    if uid is not None:
        uid = _usuario(conn, _entero(sol, "usuario_id"))[0]
    d: dict = {}
    _auditoria(conn, d, uid, _texto(sol, "evento", 1, 100), _texto(sol, "detalle", 0, 2000), ahora)
    return Resolucion(d)


# Operación "sql" (la usa nodo/modificar_bd.py): un comando SQL libre que pasa por el log, así se
# aplica igual en todos los nodos. Solo estos comandos: BEGIN, COMMIT, ATTACH o VACUUM romperían la
# transacción de Almacen.registrar.
SQL_PERMITIDO = ("insert", "update", "delete", "replace", "create", "alter", "drop")
# Las tablas del log y del estado son de la replicación; y random() o la hora actual darían un
# resultado distinto en cada nodo. shortcut: es una revisión por texto, no un análisis del SQL.
_SQL_PROHIBIDO = re.compile(r"log_operaciones|estado_nodo|random\s*\(|'now'|current_(date|time)", re.I)


def _rSql(conn, sol, ahora):
    sql = _texto(sol, "sql", 1, 100_000).strip()
    if (sql.split(None, 1) or [""])[0].lower() not in SQL_PERMITIDO:
        raise _invalido("Solo se aceptan INSERT, UPDATE, DELETE, REPLACE, CREATE, ALTER o DROP.")
    if _SQL_PROHIBIDO.search(sql):
        raise _invalido("No se permite tocar log_operaciones ni estado_nodo, ni usar random() o la "
                        "hora actual (cada nodo daría otro resultado). Escribe el valor fijo.")
    d = {"sql": sql}
    _auditoria(conn, d, None, "sql", sql[:2000], ahora)
    return Resolucion(d)


# Tipo de operación -> su resolvedor.
RESOLVEDORES = {
    "crear_usuario": _rCrearUsuario, "cambiar_rol": _rCambiarRol,
    "cambiar_contrasena": _rCambiarContrasena, "crear_hilo": _rCrearHilo,
    "responder": _rResponder, "borrar_respuesta": _rBorrarRespuesta,
    "publicar": _rPublicar, "editar_publicacion": _rEditarPublicacion,
    "cambiar_estado": _rCambiarEstado, "marcar_vendido": _rMarcarVendido,
    "borrar_publicacion": _rBorrarPublicacion, "calificar": _rCalificar,
    "borrar_calificacion": _rBorrarCalificacion, "abrir_conversacion": _rAbrirConversacion,
    "enviar_mensaje": _rEnviarMensaje, "auditar": _rAuditar, "sql": _rSql,
}


def resolver(conn: sqlite3.Connection, tipo: str, solicitud: dict, ahora: str) -> Resolucion:
    """Busca y ejecuta el resolvedor. Lo llama Replicador.escribir con una conexión de solo lectura."""
    fn = RESOLVEDORES.get(tipo)
    if fn is None:
        raise _invalido(f"Operación desconocida: {tipo}.", "operacion_desconocida")
    if not isinstance(solicitud, dict):
        raise _invalido("La solicitud debe ser un objeto.")
    return fn(conn, solicitud, ahora)


# ---- Aplicadores (en todos los nodos; solo escriben lo que viene en op.datos) ----

def _aCrearUsuario(conn, op):
    d = op.datos
    conn.execute("INSERT INTO usuarios (id, nombre, hash_contrasena, rol, creado) VALUES (?,?,?,?,?)",
                 (d["id"], d["nombre"], d["hash_contrasena"], d["rol"], d["creado"]))


def _aCambiarRol(conn, op):
    conn.execute("UPDATE usuarios SET rol=? WHERE id=?", (op.datos["rol"], op.datos["usuario_id"]))
    _insertarAuditoria(conn, op.datos)


def _aCambiarContrasena(conn, op):
    conn.execute("UPDATE usuarios SET hash_contrasena=? WHERE id=?",
                 (op.datos["hash_contrasena"], op.datos["usuario_id"]))
    _insertarAuditoria(conn, op.datos)


def _aCrearHilo(conn, op):
    d = op.datos
    conn.execute("INSERT INTO hilos (id, categoria_id, autor_id, titulo, creado) VALUES (?,?,?,?,?)",
                 (d["hilo_id"], d["categoria_id"], d["autor_id"], d["titulo"], d["creado"]))
    conn.execute("INSERT INTO respuestas (id, hilo_id, autor_id, contenido, creado, imagen, anonimo) "
                 "VALUES (?,?,?,?,?,?,?)",
                 (d["respuesta_id"], d["hilo_id"], d["autor_id"], d["contenido"], d["creado"],
                  d.get("imagen"), int(d.get("anonimo", 0))))


def _aResponder(conn, op):
    d = op.datos
    conn.execute("INSERT INTO respuestas (id, hilo_id, autor_id, contenido, creado, imagen, anonimo) "
                 "VALUES (?,?,?,?,?,?,?)",
                 (d["id"], d["hilo_id"], d["autor_id"], d["contenido"], d["creado"],
                  d.get("imagen"), int(d.get("anonimo", 0))))


def _aBorrarRespuesta(conn, op):
    d = op.datos
    conn.execute("UPDATE respuestas SET borrado_en=?, borrado_por=? WHERE id=?",
                 (d["borrado_en"], d["borrado_por"], d["respuesta_id"]))
    _insertarAuditoria(conn, d)


def _aPublicar(conn, op):
    d = op.datos
    conn.execute("INSERT INTO publicaciones (id, vendedor_id, titulo, descripcion, precio_centavos, "
                 "categoria, zona, estado, version, creado, imagenes) "
                 "VALUES (?,?,?,?,?,?,?,'disponible',1,?,?)",
                 (d["id"], d["vendedor_id"], d["titulo"], d["descripcion"], d["precio_centavos"],
                  d["categoria"], d["zona"], d["creado"], json.dumps(d.get("imagenes", []))))


def _aEditarPublicacion(conn, op):
    d = op.datos
    conn.execute("UPDATE publicaciones SET titulo=?, descripcion=?, precio_centavos=?, categoria=?, "
                 "zona=?, version=? WHERE id=?",
                 (d["titulo"], d["descripcion"], d["precio_centavos"], d["categoria"], d["zona"],
                  d["version"], d["publicacion_id"]))


def _aCambiarEstado(conn, op):
    d = op.datos
    conn.execute("UPDATE publicaciones SET estado=?, version=? WHERE id=?",
                 (d["estado"], d["version"], d["publicacion_id"]))


def _aMarcarVendido(conn, op):
    d = op.datos
    conn.execute("UPDATE publicaciones SET estado='vendido', comprador_id=?, vendido_en=?, version=? "
                 "WHERE id=?", (d["comprador_id"], d["vendido_en"], d["version"], d["publicacion_id"]))
    _insertarAuditoria(conn, d)


def _aBorrarPublicacion(conn, op):
    d = op.datos
    conn.execute("UPDATE publicaciones SET borrado_en=?, borrado_por=? WHERE id=?",
                 (d["borrado_en"], d["borrado_por"], d["publicacion_id"]))
    _insertarAuditoria(conn, d)


def _aCalificar(conn, op):
    d = op.datos
    conn.execute("INSERT INTO calificaciones (id, publicacion_id, comprador_id, vendedor_id, estrellas, "
                 "comentario, creado) VALUES (?,?,?,?,?,?,?)",
                 (d["id"], d["publicacion_id"], d["comprador_id"], d["vendedor_id"], d["estrellas"],
                  d["comentario"], d["creado"]))
    _insertarAuditoria(conn, d)


def _aBorrarCalificacion(conn, op):
    d = op.datos
    conn.execute("UPDATE calificaciones SET borrado_en=?, borrado_por=? WHERE id=?",
                 (d["borrado_en"], d["borrado_por"], d["calificacion_id"]))
    _insertarAuditoria(conn, d)


def _aAbrirConversacion(conn, op):
    d = op.datos
    conn.execute("INSERT INTO conversaciones (id, usuario_a, usuario_b, publicacion_id, creado) "
                 "VALUES (?,?,?,?,?)",
                 (d["id"], d["usuario_a"], d["usuario_b"], d["publicacion_id"], d["creado"]))


def _aEnviarMensaje(conn, op):
    d = op.datos
    conn.execute("INSERT INTO mensajes (id, conversacion_id, autor_id, contenido_cifrado, seq, creado) "
                 "VALUES (?,?,?,?,?,?)",
                 (d["id"], d["conversacion_id"], d["autor_id"], d["contenido_cifrado"], op.seq, d["creado"]))
    # El seq del mensaje es el de la operación, así el orden es igual en todos los nodos.


def _aAuditar(conn, op):
    _insertarAuditoria(conn, op.datos)


def _aSql(conn, op):
    # Si falla en el primario, registrar() hace ROLLBACK y no llega al log ni a las réplicas.
    try:
        conn.execute(op.datos["sql"])
    except sqlite3.Error as e:
        raise ErrorNegocio(400, "sql_invalido", f"La base rechazó el SQL: {e}") from None
    _insertarAuditoria(conn, op.datos)


# Tipo de operación -> su aplicador.
APLICADORES = {
    "crear_usuario": _aCrearUsuario, "cambiar_rol": _aCambiarRol,
    "cambiar_contrasena": _aCambiarContrasena, "crear_hilo": _aCrearHilo,
    "responder": _aResponder, "borrar_respuesta": _aBorrarRespuesta,
    "publicar": _aPublicar, "editar_publicacion": _aEditarPublicacion,
    "cambiar_estado": _aCambiarEstado, "marcar_vendido": _aMarcarVendido,
    "borrar_publicacion": _aBorrarPublicacion, "calificar": _aCalificar,
    "borrar_calificacion": _aBorrarCalificacion, "abrir_conversacion": _aAbrirConversacion,
    "enviar_mensaje": _aEnviarMensaje, "auditar": _aAuditar, "sql": _aSql,
}


def aplicar(conn: sqlite3.Connection, op: Operacion) -> None:
    """Busca y ejecuta el aplicador. Lo llama Almacen.registrar dentro de la transacción."""
    fn = APLICADORES.get(op.tipo)
    if fn is None:
        raise ValueError(f"tipo de operación desconocido: {op.tipo}")
    fn(conn, op)
