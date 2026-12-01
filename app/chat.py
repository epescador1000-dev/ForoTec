"""Chat privado entre comprador y vendedor.

Los mensajes se cifran en la app con Fernet, de modo que los nodos solo guardan texto cifrado.
Las lecturas son de consistencia de sesión (tema 6.4): con seq_min, cada usuario siempre ve sus
propios mensajes. Como las consultas del nodo no saben quién pregunta, aquí se comprueba que el
usuario sea parte de la conversación.
"""
import re
import uuid

from cryptography.fernet import InvalidToken
from flask import abort, g, jsonify, redirect, render_template, request, session

from comun.seguridad import cifrar, descifrar

MAX_MENSAJE = 2000
_RE_ENLACE = re.compile(  # detecta enlaces para mostrar una advertencia
    r"(https?://|www\.)", re.IGNORECASE)


def registrar(app, ctx, requiereSesion):
    """Registra las rutas del chat."""

    def conversacionPropia(cid: int) -> dict:
        """La conversación, si existe (404) y si el usuario participa en ella (403)."""
        filas = ctx.leerSesion("conversacion", {"conversacion_id": cid})
        if not filas:
            abort(404)
        conv = filas[0]
        if g.usuario["id"] not in (conv["usuario_a"], conv["usuario_b"]):
            ctx.registro.warning("usuario %s intentó acceder a la conversación %s", g.usuario["id"], cid)
            abort(403)
        return conv

    def mensajes(cid: int, despuesDe: int) -> list[dict]:
        """Los mensajes posteriores a `despuesDe`, ya descifrados y listos para el navegador."""
        salida = []
        for m in ctx.leerSesion("mensajes", {"conversacion_id": cid, "despues_de_seq": despuesDe}):
            try:
                texto = descifrar(ctx.claveChat, m["contenido_cifrado"])
            except (InvalidToken, ValueError):
                texto = "[mensaje ilegible]"
            salida.append({"seq": m["seq"], "autor": m["autor_nombre"], "texto": texto,
                           "creado": m["creado"], "propio": m["autor_id"] == g.usuario["id"],
                           "enlace_externo": bool(_RE_ENLACE.search(texto))})
        return salida

    @app.get("/chat")
    @requiereSesion
    def chatLista():
        return render_template("chat_lista.html",
                               conversaciones=ctx.leerSesion("conversaciones_de", {"usuario_id": g.usuario["id"]}))

    @app.get("/chat/<int:cid>")
    @requiereSesion
    def chatConversacion(cid):
        conv = conversacionPropia(cid)
        otro = next((c["otro_nombre"] for c in ctx.leerSesion("conversaciones_de", {"usuario_id": g.usuario["id"]})
                     if c["id"] == cid), "")
        lista = mensajes(cid, 0)
        return render_template("chat_conversacion.html", conv=conv, otro=otro, mensajes=lista,
                               ultimo=lista[-1]["seq"] if lista else 0, maxMensaje=MAX_MENSAJE)

    @app.get("/chat/<int:cid>/mensajes")
    @requiereSesion
    def chatMensajes(cid):
        despuesDe = ctx.entero(request.args.get("despues_de") or "0", "despues_de")
        # El navegador envía el seq más alto que conoce. Así, una consulta antigua que llega tarde con
        # su cookie no hace retroceder la sesión, porque seq_min solo aumenta. Un valor inventado
        # únicamente afectaría a la sesión de quien lo envía.
        ctx.subirSeqMin(ctx.entero(request.args.get("seq_min") or "0", "seq_min"))
        conversacionPropia(cid)
        lista = mensajes(cid, max(despuesDe, 0))
        return jsonify(mensajes=lista, seq_min=session.get("seq_min", 0))

    @app.post("/chat/<int:cid>/enviar")
    @requiereSesion
    def chatEnviar(cid):
        # chat.js envía con fetch y recibe JSON; sin JavaScript es un formulario normal y se redirige.
        texto = ctx.texto("texto")
        if not texto:
            return app.aviso("El mensaje no puede estar vacío.", 400)
        if len(texto) > MAX_MENSAJE:
            return app.aviso(f"El mensaje no puede tener más de {MAX_MENSAJE} caracteres.", 400)
        conversacionPropia(cid)
        resp = ctx.escribir("enviar_mensaje", {"conversacion_id": cid,
                                               "contenido_cifrado": cifrar(ctx.claveChat, texto)})
        ctx.subirSeqMin(resp.get("seq"))
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(seq=resp.get("seq"), siguiente_id=str(uuid.uuid4()))
        return redirect(f"/chat/{cid}")
