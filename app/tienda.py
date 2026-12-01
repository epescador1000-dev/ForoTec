# tienda tipo marketplace: publicar, editar, estados, vender a un interesado, calificar, perfiles.
# todo pide sesion.
# listado, busqueda y perfil -> eventual (cualquier replica, si va 1 s atrasado no importa)
# publicacion, mis ventas y mis compras -> fuerte (primario), ahi se decide vender/calificar
import re

from flask import abort, g, redirect, render_template, request

from app import imagenes
from app.cliente_datos import ErrorDatos

# copia de nodo.operaciones.CATEGORIAS_TIENDA (el contenedor de la app no trae nodo/)
# si se cambia alla hay que cambiarla aqui
CATEGORIAS = ('Electrónica', 'Hogar', 'Ropa', 'Vehículos', 'Libros', 'Otros')
MODERADORES = ('moderador', 'admin')
ROLES = ('usuario', 'moderador', 'admin')
# nombre de usuario valido, para no redirigir a cualquier cosa del form
_RE_NOMBRE = re.compile(r'[a-z0-9_]{3,30}')


def precioTexto(centavos):
    # 15050 -> '150.50'. el precio se guarda en centavos, nada de floats
    return f'{centavos // 100}.{centavos % 100:02d}'


def registrar(app, ctx, requiereSesion):
    def leer(consulta, params, modo):
        return ctx.datos.leer(consulta, params, modo)[0]

    def publicacion(pid):
        # del primario; si no esta -> 404
        filas = leer('publicacion', {'publicacion_id': pid}, 'fuerte')
        if not filas:
            abort(404)
        return filas[0]

    def camposPublicacion():
        # campos del form; los valida el nodo, no aqui
        return {'titulo': ctx.texto('titulo'), 'descripcion': ctx.texto('descripcion'),
                'precio': ctx.texto('precio'), 'categoria': ctx.texto('categoria'),
                'zona': ctx.texto('zona')}

    def version():
        # version que tenia cuando se abrio el form (para detectar cambios a la vez)
        return ctx.entero(ctx.texto('version'), 'version')

    @app.get('/imagenes/tienda/<nombre>')
    @requiereSesion
    def imagenTienda(nombre):
        # ojo: aqui si pide sesion, en el foro no
        resp = ctx.servirImagen('tienda', nombre)
        if resp is None:
            abort(404)
        return resp

    @app.get('/tienda')
    @requiereSesion
    def tienda():
        texto = (request.args.get('texto') or '').strip()[:100]
        categoria = (request.args.get('categoria') or '').strip()
        params = {k: v for k, v in (('texto', texto), ('categoria', categoria)) if v}
        return render_template('tienda_listado.html', publicaciones=leer('publicaciones', params, 'eventual'),
                               categorias=CATEGORIAS, texto=texto, categoria=categoria)

    @app.route('/tienda/nueva', methods=['GET', 'POST'])
    @requiereSesion
    def tiendaNueva():
        if request.method == 'GET':
            return render_template('tienda_nueva.html', categorias=CATEGORIAS)
        # 1 a 4 fotos
        fotos = [f for f in request.files.getlist('fotos') if f.filename]
        if not 1 <= len(fotos) <= 4:
            raise ErrorDatos(400, 'fotos_invalidas', 'Sube de 1 a 4 fotos del artículo.')
        # guardar fotos y mandar la publicacion con sus ids (si el nodo la rechaza se borran)
        solicitud = camposPublicacion()
        ids = ctx.guardarImagenes('tienda', fotos)
        resp = ctx.escribirConArchivos('publicar', {**solicitud, 'imagenes': ids}, 'tienda', ids)
        return redirect(f"/tienda/p/{resp['datos']['id']}")

    @app.get('/tienda/p/<int:pid>')
    @requiereSesion
    def tiendaPublicacion(pid):
        pub = publicacion(pid)
        esVendedor = pub['vendedor_id'] == g.usuario['id']
        # interesados = los que le escribieron por chat; solo los ve el vendedor
        interesados = leer('interesados', {'publicacion_id': pid}, 'fuerte') if esVendedor else []
        perfil = leer('perfil_vendedor', {'usuario_id': pub['vendedor_id']}, 'eventual')
        return render_template('tienda_publicacion.html', pub=pub, esVendedor=esVendedor,
                               interesados=interesados, perfil=perfil[0] if perfil else None,
                               categorias=CATEGORIAS, precio=precioTexto(pub['precio_centavos']),
                               moderador=g.usuario['rol'] in MODERADORES)

    @app.post('/tienda/p/<int:pid>/editar')
    @requiereSesion
    def tiendaEditar(pid):
        # version vieja -> 409
        ctx.escribir('editar_publicacion', {'publicacion_id': pid, 'version': version(), **camposPublicacion()})
        return redirect(f'/tienda/p/{pid}')

    @app.post('/tienda/p/<int:pid>/estado')
    @requiereSesion
    def tiendaEstado(pid):
        ctx.escribir('cambiar_estado', {'publicacion_id': pid, 'estado': ctx.texto('estado'), 'version': version()})
        return redirect(f'/tienda/p/{pid}')

    @app.post('/tienda/p/<int:pid>/vendido')
    @requiereSesion
    def tiendaVendido(pid):
        # se vende a un interesado. dos ventas a la vez: solo pasa una (version)
        ctx.escribir('marcar_vendido', {'publicacion_id': pid,
                                        'comprador_id': ctx.entero(ctx.texto('comprador_id'), 'comprador'),
                                        'version': version()})
        ctx.registro.info('publicación %s marcada vendida por usuario %s', pid, g.usuario['id'])
        return redirect(f'/tienda/p/{pid}')

    @app.post('/tienda/p/<int:pid>/borrar')
    @requiereSesion
    def tiendaBorrar(pid):
        # ids de las fotos -> borrar en nodos -> borrar archivos
        fotos = publicacion(pid)['imagenes']
        ctx.escribir('borrar_publicacion', {'publicacion_id': pid})
        imagenes.borrar(ctx.dirImagenes, 'tienda', fotos)
        return redirect('/tienda')

    @app.post('/tienda/p/<int:pid>/contactar')
    @requiereSesion
    def tiendaContactar(pid):
        pub = publicacion(pid)  # del primario, para no escribirle a algo ya vendido (6.5)
        if pub['estado'] == 'vendido':
            return app.aviso('Esta publicación ya se vendió.', 409)
        if pub['vendedor_id'] == g.usuario['id']:
            return app.aviso('Es tu propia publicación.', 400)
        resp = ctx.escribir('abrir_conversacion', {'otro_id': pub['vendedor_id'], 'publicacion_id': pid})
        ctx.subirSeqMin(resp.get('seq'))  # para que el chat ya vea la conversacion
        d = resp['datos']
        return redirect(f"/chat/{d.get('conversacion_id') or d['id']}")

    @app.route('/tienda/p/<int:pid>/calificar', methods=['GET', 'POST'])
    @requiereSesion
    def tiendaCalificar(pid):
        # GET revisa que sea el comprador; en POST lo revisa el nodo otra vez
        if request.method == 'GET':
            pub = publicacion(pid)
            if pub['estado'] != 'vendido' or pub['comprador_id'] != g.usuario['id']:
                return app.aviso('Solo el comprador de esta venta puede calificarla.', 403)
            return render_template('tienda_calificar.html', pub=pub)
        ctx.escribir('calificar', {'publicacion_id': pid,
                                   'estrellas': ctx.entero(ctx.texto('estrellas'), 'estrellas'),
                                   'comentario': ctx.texto('comentario')})
        return redirect('/tienda/mis-compras')

    @app.get('/tienda/mis-ventas')
    @requiereSesion
    def tiendaMisVentas():
        return render_template('tienda_mis_ventas.html',
                               ventas=leer('mis_ventas', {'usuario_id': g.usuario['id']}, 'fuerte'),
                               categorias=CATEGORIAS)

    @app.get('/tienda/mis-compras')
    @requiereSesion
    def tiendaMisCompras():
        return render_template('tienda_mis_compras.html',
                               compras=leer('mis_compras', {'usuario_id': g.usuario['id']}, 'fuerte'),
                               categorias=CATEGORIAS)

    @app.get('/perfil/<nombre>')
    @requiereSesion
    def perfil(nombre):
        # perfil publico; el admin tambien ve el rol
        filas = leer('usuario_por_nombre', {'nombre': nombre.strip()[:30]}, 'eventual')
        if not filas:
            abort(404)
        datos = leer('perfil_vendedor', {'usuario_id': filas[0]['id']}, 'eventual')
        if not datos:
            abort(404)
        esAdmin = g.usuario['rol'] == 'admin'
        return render_template('perfil.html', perfil=datos[0], propio=filas[0]['id'] == g.usuario['id'],
                               moderador=g.usuario['rol'] in MODERADORES, esAdmin=esAdmin,
                               rol=filas[0]['rol'] if esAdmin else None, roles=ROLES)

    # moderacion. el nodo vuelve a revisar el rol en la base (el del jwt puede tener 30 min)
    @app.post('/perfil/<nombre>/rol')
    @requiereSesion
    def perfilRol(nombre):
        if g.usuario['rol'] != 'admin':
            abort(403)
        filas = leer('usuario_por_nombre', {'nombre': nombre.strip()[:30]}, 'fuerte')
        if not filas:
            abort(404)
        rol = ctx.texto('rol')
        ctx.escribir('cambiar_rol', {'usuario_id': filas[0]['id'], 'rol': rol})
        ctx.registro.info('usuario %s cambió el rol de %s a %r', g.usuario['id'], filas[0]['id'], rol[:20])
        return redirect(f"/perfil/{filas[0]['nombre']}")

    @app.post('/tienda/calificacion/<int:cid>/borrar')
    @requiereSesion
    def tiendaBorrarCalificacion(cid):
        if g.usuario['rol'] not in MODERADORES:
            abort(403)
        ctx.escribir('borrar_calificacion', {'calificacion_id': cid})
        ctx.registro.info('calificación %s borrada por usuario %s', cid, g.usuario['id'])
        vendedor = ctx.texto('vendedor')
        return redirect(f'/perfil/{vendedor}' if _RE_NOMBRE.fullmatch(vendedor) else '/tienda')
