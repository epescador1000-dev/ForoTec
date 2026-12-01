"""Aquí están las rutas del foro: tablones (categorías), hilos y respuestas.

- Leer no pide cuenta y se lee de cualquier réplica (modo eventual).
- Publicar, responder y borrar sí piden sesión.
"""
from flask import abort, g, redirect, render_template, request

from app import imagenes
from app.cliente_datos import ErrorDatos

MODERADORES = ("moderador", "admin")


def ocultarAnonimos(filas: list[dict], esModerador: bool) -> list[dict]:
    """Copia de las filas con los posts anónimos tapados.

    Ojo: si quien mira es moderador, el nombre verdadero se queda en `autor_real`.
    """
    resultado = []
    for fila in filas:
        if fila.get("anonimo") == 1:
            fila = dict(fila)  # copia: lo que llegó del nodo no se toca
            if esModerador:
                fila["autor_real"] = fila["autor_nombre"]
            fila["autor_nombre"] = "Anónimo"
            fila["autor_id"] = None
            fila["autor_rol"] = None
        resultado.append(fila)
    return resultado


def registrar(app, ctx, requiereSesion):
    """Aquí se dan de alta todas las rutas del foro en `app`."""

    def leer(consulta: str, parametros: dict | None = None, modo: str = "eventual") -> list:
        return ctx.datos.leer(consulta, parametros or {}, modo)[0]

    def esModerador() -> bool:
        """Ojo: el rol del JWT puede tener hasta 30 min, así que antes de enseñar autores
        anónimos se vuelve a preguntar a la base (una vez por petición)."""
        if g.usuario is None or g.usuario["rol"] not in MODERADORES:
            return False
        if "rol_en_base" not in g:
            filas = leer("usuario_por_id", {"id": g.usuario["id"]})
            g.rol_en_base = filas[0]["rol"] if filas else None
        return g.rol_en_base in MODERADORES

    def hilosDeCategoria(categoriaId: int) -> list[dict]:
        verTodo = esModerador()
        listaHilos = []
        for hilo in leer("hilos_con_vista_previa", {"categoria_id": categoriaId}):
            hilo = dict(hilo)
            hilo["op"] = ocultarAnonimos([hilo["op"]], verTodo)[0]
            hilo["ultimas"] = ocultarAnonimos(hilo["ultimas"], verTodo)
            listaHilos.append(hilo)
        return listaHilos

    def categoriaO404(categoriaId: int) -> dict:
        categoria = next((c for c in leer("categorias") if c["id"] == categoriaId), None)
        if categoria is None:
            abort(404)
        return categoria

    def archivoDelFormulario(campo: str):
        archivo = request.files.get(campo)
        # Ojo: si no se elige nada, el navegador igual manda un archivo vacío (sin nombre)
        return archivo if archivo is not None and archivo.filename else None

    def quiereAnonimo() -> bool:
        return ctx.texto("anonimo") == "1"

    @app.get("/imagenes/foro/<nombre>")
    def imagenForo(nombre):
        respuesta = ctx.servirImagen("foro", nombre)
        if respuesta is None:
            abort(404)
        return respuesta

    @app.get("/foro")
    def foroInicio():
        return render_template("foro_categorias.html", categorias=leer("categorias"))

    @app.get("/foro/c/<int:categoriaId>")
    def foroCategoria(categoriaId):
        return render_template("foro_hilos.html", categoria=categoriaO404(categoriaId),
                               hilos=hilosDeCategoria(categoriaId), moderador=esModerador())

    @app.get("/foro/c/<int:categoriaId>/catalogo")
    def foroCatalogo(categoriaId):
        return render_template("foro_catalogo.html", categoria=categoriaO404(categoriaId),
                               hilos=hilosDeCategoria(categoriaId))

    @app.route("/foro/hilo/nuevo", methods=["GET", "POST"])
    @requiereSesion
    def foroNuevoHilo():
        if request.method == "GET":
            return render_template("foro_nuevo.html", categorias=leer("categorias"))

        archivo = archivoDelFormulario("imagen")
        if archivo is None:
            raise ErrorDatos(400, "imagen_requerida", "Un hilo nuevo necesita una imagen.")
        solicitud = {
            "categoria_id": ctx.entero(ctx.texto("categoria_id"), "categoria"),
            "titulo": ctx.texto("titulo"),
            "contenido": ctx.texto("contenido"),
            "anonimo": quiereAnonimo(),
        }
        idsImagen = ctx.guardarImagenes("foro", [archivo])
        respuesta = ctx.escribirConArchivos("crear_hilo", {**solicitud, "imagen": idsImagen[0]},
                                              "foro", idsImagen)
        return redirect(f"/foro/h/{respuesta["datos"]["hilo_id"]}")

    @app.get("/foro/h/<int:hiloId>")
    def foroHilo(hiloId):
        encontrado = leer("hilo", {"hilo_id": hiloId})
        if not encontrado:
            return app.aviso("El hilo no existe o todavía no llega a esta réplica; recarga en unos segundos.", 404)
        moderador = esModerador()
        respuestasCrudas = leer("respuestas_de_hilo", {"hilo_id": hiloId})
        hilo = dict(encontrado[0])
        # Aquí se tapa el autor del hilo aunque hoy ninguna plantilla lo muestre, por si alguien lo agrega.
        if hilo.get("op_anonimo") == 1:
            if moderador:
                hilo["autor_real"] = hilo["autor_nombre"]
            hilo["autor_nombre"] = "Anónimo"
            hilo.pop("autor_id", None)
        categoria = next((c for c in leer("categorias") if c["id"] == hilo["categoria_id"]), None)
        return render_template("foro_hilo.html", hilo=hilo, categoria=categoria,
                               respuestas=ocultarAnonimos(respuestasCrudas, moderador), moderador=moderador)

    @app.post("/foro/h/<int:hiloId>/responder")
    @requiereSesion
    def foroResponder(hiloId):
        archivo = archivoDelFormulario("imagen")
        solicitud = {"hilo_id": hiloId, "contenido": ctx.texto("contenido"), "anonimo": quiereAnonimo()}
        idsImagen = ctx.guardarImagenes("foro", [archivo]) if archivo else []
        if idsImagen:
            solicitud["imagen"] = idsImagen[0]
        ctx.escribirConArchivos("responder", solicitud, "foro", idsImagen)
        return redirect(f"/foro/h/{hiloId}")

    @app.post("/foro/r/<int:respuestaId>/borrar")
    @requiereSesion
    def foroBorrar(respuestaId):
        if g.usuario["rol"] not in MODERADORES:
            return app.aviso("Solo un moderador puede borrar respuestas.", 403)
        hiloId = ctx.entero(ctx.texto("hilo_id") or "0", "hilo")
        # Antes de borrar se lee del primario (fuerte) para saber qué imagen tenía la respuesta
        anteriores = leer("respuestas_de_hilo", {"hilo_id": hiloId}, "fuerte") if hiloId else []
        ctx.escribir("borrar_respuesta", {"respuesta_id": respuestaId})
        imagenes.borrar(ctx.dirImagenes, "foro",
                        [r["imagen"] for r in anteriores if r["id"] == respuestaId and r["imagen"]])
        return redirect(f"/foro/h/{hiloId}" if hiloId else "/foro")
