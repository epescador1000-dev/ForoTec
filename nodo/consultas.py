"""
Consultas de solo lectura que la app le puede pedir a un nodo.

La app manda el nombre de la consulta (por ejemplo "hilos_con_vista_previa") y sus parámetros;
aquí se busca en el diccionario CONSULTAS y se ejecuta. La app nunca manda SQL.
Ninguna consulta regresa lo que tiene borrado lógico (borrado_en con fecha).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Callable

from nodo.operaciones import ErrorNegocio


def _filas(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    """Ejecuta el SQL y regresa cada renglón como diccionario {columna: valor}."""
    cur = conn.execute(sql, params)
    nombres = [c[0] for c in cur.description]
    return [dict(zip(nombres, f)) for f in cur.fetchall()]


def _conImagenes(filas: list[dict]) -> list[dict]:
    """La columna imagenes se guarda como texto JSON; aquí se convierte en lista."""
    for f in filas:
        f["imagenes"] = json.loads(f["imagenes"])
    return filas


def _usuarioPorNombre(conn, p):
    return _filas(conn, "SELECT id, nombre, hash_contrasena, rol, creado FROM usuarios WHERE nombre=?",
                  (p["nombre"],))


def _usuarioPorId(conn, p):
    return _filas(conn, "SELECT id, nombre, hash_contrasena, rol, creado FROM usuarios WHERE id=?",
                  (p["id"],))


def _categorias(conn, p):
    # Solo cuenta los hilos que todavía tienen al menos una respuesta sin borrar.
    return _filas(conn, """
        SELECT c.id, c.nombre, (SELECT COUNT(*) FROM hilos h WHERE h.categoria_id = c.id
                 AND EXISTS (SELECT 1 FROM respuestas r WHERE r.hilo_id = h.id AND r.borrado_en IS NULL))
               AS total_hilos
        FROM categorias c ORDER BY c.id""")


def _hilosPorCategoria(conn, p):
    return _filas(conn, """
        SELECT h.id, h.categoria_id, h.autor_id, u.nombre AS autor_nombre, h.titulo, h.creado,
               (SELECT COUNT(*) FROM respuestas r WHERE r.hilo_id = h.id AND r.borrado_en IS NULL)
                   AS total_respuestas
        FROM hilos h JOIN usuarios u ON u.id = h.autor_id
        WHERE h.categoria_id=? ORDER BY h.creado DESC, h.id DESC""", (p["categoria_id"],))


def _hilo(conn, p):
    # op_anonimo dice si el primer post fue anónimo. Por ahora ninguna plantilla muestra el autor
    # del hilo, pero con este dato la ruta lo puede tapar por si algún día se muestra.
    return _filas(conn, """
        SELECT h.id, h.categoria_id, h.autor_id, u.nombre AS autor_nombre, h.titulo, h.creado,
               COALESCE((SELECT r.anonimo FROM respuestas r WHERE r.hilo_id = h.id
                          ORDER BY r.id LIMIT 1), 0) AS op_anonimo
        FROM hilos h JOIN usuarios u ON u.id = h.autor_id WHERE h.id=?""", (p["hilo_id"],))


# Parte común de las consultas de respuestas; cada una le agrega su ORDER BY.
_SELECT_RESPUESTAS = """
        SELECT r.id, r.hilo_id, r.autor_id, u.nombre AS autor_nombre, u.rol AS autor_rol,
               r.contenido, r.creado, r.imagen, r.anonimo
        FROM respuestas r JOIN usuarios u ON u.id = r.autor_id
        WHERE r.hilo_id=? AND r.borrado_en IS NULL"""
MAX_HILOS_TABLON = 100  # máximo de hilos que se muestran en un tablón


def _respuestasDeHilo(conn, p):
    return _filas(conn, _SELECT_RESPUESTAS + " ORDER BY r.id", (p["hilo_id"],))


def _hilosConVistaPrevia(conn, p):
    # Para la página del tablón: cada hilo con su primer post y sus últimas 3 respuestas,
    # ordenados por la respuesta más reciente (como en 4chan).
    hilos = _filas(conn, """
        SELECT h.id, h.categoria_id, h.titulo, h.creado,
               (SELECT MAX(r.creado) FROM respuestas r
                 WHERE r.hilo_id = h.id AND r.borrado_en IS NULL) AS ultima_actividad,
               (SELECT COUNT(*) FROM respuestas r
                 WHERE r.hilo_id = h.id AND r.borrado_en IS NULL) AS total_respuestas
        FROM hilos h WHERE h.categoria_id=? AND total_respuestas > 0
        ORDER BY ultima_actividad DESC, h.id DESC LIMIT ?""", (p["categoria_id"], MAX_HILOS_TABLON))
    for h in hilos:
        # El OP es la primera respuesta sin borrar. Las últimas 3 se piden al revés y luego se voltean.
        h["op"] = _filas(conn, _SELECT_RESPUESTAS + " ORDER BY r.id LIMIT 1", (h["id"],))[0]
        h["ultimas"] = _filas(conn, _SELECT_RESPUESTAS + " AND r.id > ? ORDER BY r.id DESC LIMIT 3",
                              (h["id"], h["op"]["id"]))[::-1]
    return hilos


def _publicaciones(conn, p):
    # Listado de la tienda con filtros opcionales. El SQL se arma por partes según los filtros.
    sql = ["""SELECT p.id, p.vendedor_id, u.nombre AS vendedor_nombre, p.titulo, p.descripcion,
                     p.precio_centavos, p.categoria, p.zona, p.estado, p.version, p.creado,
                     p.imagenes
              FROM publicaciones p JOIN usuarios u ON u.id = p.vendedor_id
              WHERE p.borrado_en IS NULL AND p.estado IN ('disponible', 'pendiente')"""]
    params: list = []
    if p.get("categoria"):
        sql.append("AND p.categoria=?")
        params.append(p["categoria"])
    if p.get("texto"):
        sql.append("AND (p.titulo LIKE ? ESCAPE '\\' OR p.descripcion LIKE ? ESCAPE '\\')")
        # Se escapan % y _ para que el usuario no pueda usarlos como comodines del LIKE.
        t = p["texto"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params += [f"%{t}%", f"%{t}%"]
    sql.append("ORDER BY p.creado DESC, p.id DESC")
    return _conImagenes(_filas(conn, " ".join(sql), tuple(params)))


def _publicacion(conn, p):
    return _conImagenes(_filas(conn, """
        SELECT p.id, p.vendedor_id, u.nombre AS vendedor_nombre, p.titulo, p.descripcion,
               p.precio_centavos, p.categoria, p.zona, p.estado, p.comprador_id,
               c.nombre AS comprador_nombre, p.version, p.creado, p.vendido_en,
               p.imagenes
        FROM publicaciones p JOIN usuarios u ON u.id = p.vendedor_id
        LEFT JOIN usuarios c ON c.id = p.comprador_id
        WHERE p.id=? AND p.borrado_en IS NULL""", (p["publicacion_id"],)))


def _interesados(conn, p):
    # Los usuarios que abrieron un chat sobre la publicación (el "otro" de cada conversación).
    return _filas(conn, """
        SELECT u.id, u.nombre, cv.id AS conversacion_id
        FROM conversaciones cv
        JOIN publicaciones pu ON pu.id = cv.publicacion_id
        JOIN usuarios u ON u.id = CASE WHEN cv.usuario_a = pu.vendedor_id THEN cv.usuario_b
                                       ELSE cv.usuario_a END
        WHERE cv.publicacion_id=? AND pu.borrado_en IS NULL ORDER BY u.id""", (p["publicacion_id"],))


def _misVentas(conn, p):
    return _conImagenes(_filas(conn, """
        SELECT pu.id, pu.titulo, pu.precio_centavos, pu.comprador_id, c.nombre AS comprador_nombre,
               pu.vendido_en, pu.version, pu.imagenes,
               (SELECT estrellas FROM calificaciones k
                 WHERE k.publicacion_id = pu.id AND k.borrado_en IS NULL) AS estrellas
        FROM publicaciones pu JOIN usuarios c ON c.id = pu.comprador_id
        WHERE pu.vendedor_id=? AND pu.estado='vendido' AND pu.borrado_en IS NULL
        ORDER BY pu.vendido_en DESC, pu.id DESC""", (p["usuario_id"],)))


def _misCompras(conn, p):
    return _conImagenes(_filas(conn, """
        SELECT pu.id, pu.titulo, pu.precio_centavos, pu.vendedor_id, v.nombre AS vendedor_nombre,
               pu.vendido_en, pu.imagenes,
               (SELECT 1 FROM calificaciones k WHERE k.publicacion_id = pu.id) IS NOT NULL
                   AS calificada
        FROM publicaciones pu JOIN usuarios v ON v.id = pu.vendedor_id
        WHERE pu.comprador_id=? AND pu.estado='vendido' AND pu.borrado_en IS NULL
        ORDER BY pu.vendido_en DESC, pu.id DESC""", (p["usuario_id"],)))


def _perfilVendedor(conn, p):
    # Datos del usuario, promedio de estrellas, número de ventas y las últimas 5 calificaciones.
    uid = p["usuario_id"]
    base = _filas(conn, "SELECT id, nombre, creado FROM usuarios WHERE id=?", (uid,))
    if not base:
        return []
    perfil = base[0]
    prom, total = conn.execute("SELECT AVG(estrellas), COUNT(*) FROM calificaciones "
                               "WHERE vendedor_id=? AND borrado_en IS NULL", (uid,)).fetchone()
    perfil["promedio"] = prom
    perfil["total_calificaciones"] = total
    perfil["ventas"] = conn.execute(
        "SELECT COUNT(*) FROM publicaciones WHERE vendedor_id=? AND estado='vendido' "
        "AND borrado_en IS NULL", (uid,)).fetchone()[0]
    perfil["calificaciones"] = _filas(conn, """
        SELECT k.id, k.estrellas, k.comentario, k.creado, k.comprador_id, u.nombre AS comprador_nombre
        FROM calificaciones k JOIN usuarios u ON u.id = k.comprador_id
        WHERE k.vendedor_id=? AND k.borrado_en IS NULL ORDER BY k.creado DESC, k.id DESC LIMIT 5""",
                                     (uid,))
    return [perfil]


def _conversacionesDe(conn, p):
    uid = p["usuario_id"]
    return _filas(conn, """
        SELECT cv.id, cv.publicacion_id, pu.titulo AS publicacion_titulo, cv.creado,
               o.id AS otro_id, o.nombre AS otro_nombre
        FROM conversaciones cv
        JOIN usuarios o ON o.id = CASE WHEN cv.usuario_a = ? THEN cv.usuario_b ELSE cv.usuario_a END
        LEFT JOIN publicaciones pu ON pu.id = cv.publicacion_id AND pu.borrado_en IS NULL
        WHERE cv.usuario_a=? OR cv.usuario_b=? ORDER BY cv.id DESC""", (uid, uid, uid))


def _conversacion(conn, p):
    return _filas(conn, """
        SELECT cv.id, cv.usuario_a, cv.usuario_b, cv.publicacion_id,
               pu.titulo AS publicacion_titulo, cv.creado
        FROM conversaciones cv
        LEFT JOIN publicaciones pu ON pu.id = cv.publicacion_id AND pu.borrado_en IS NULL
        WHERE cv.id=?""", (p["conversacion_id"],))


def _mensajes(conn, p):
    # Solo los mensajes con seq mayor a despues_de_seq; así el chat pide únicamente lo nuevo.
    return _filas(conn, """
        SELECT m.id, m.conversacion_id, m.autor_id, u.nombre AS autor_nombre,
               m.contenido_cifrado, m.seq, m.creado
        FROM mensajes m JOIN usuarios u ON u.id = m.autor_id
        WHERE m.conversacion_id=? AND m.seq>? ORDER BY m.seq""",
                  (p["conversacion_id"], p.get("despues_de_seq", 0)))


# Nombre que manda la app -> función que la resuelve.
CONSULTAS: dict[str, Callable[[sqlite3.Connection, dict], list[dict]]] = {
    "usuario_por_nombre": _usuarioPorNombre, "usuario_por_id": _usuarioPorId,
    "categorias": _categorias, "hilos_por_categoria": _hilosPorCategoria, "hilo": _hilo,
    "respuestas_de_hilo": _respuestasDeHilo, "publicaciones": _publicaciones,
    "hilos_con_vista_previa": _hilosConVistaPrevia,
    "publicacion": _publicacion, "interesados": _interesados, "mis_ventas": _misVentas,
    "mis_compras": _misCompras, "perfil_vendedor": _perfilVendedor,
    "conversaciones_de": _conversacionesDe, "conversacion": _conversacion, "mensajes": _mensajes,
}


def ejecutarConsulta(conn: sqlite3.Connection, nombre: str, params: dict) -> list[dict]:
    """Busca la consulta por nombre y la ejecuta. Si falta un parámetro responde 400."""
    fn = CONSULTAS.get(nombre)
    if fn is None:
        raise ErrorNegocio(400, "consulta_desconocida", f"Consulta desconocida: {nombre}.")
    try:
        return fn(conn, params or {})
    except KeyError as e:
        raise ErrorNegocio(400, "campo_invalido", f"Falta el parámetro {e.args[0]}.") from None
