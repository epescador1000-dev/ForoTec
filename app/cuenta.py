# cuenta: login, registro, cambio de contrasena y salir.
# la app no revisa contrasenas, todo eso se lo pasa al servicio auth.
# si auth contesta con un token (JWT) se guarda en una cookie.
import secrets

from flask import g, redirect, render_template, request, session

from app.cliente_datos import ServicioDegradado

# codigo de error de auth -> texto para el usuario
MENSAJES_AUTH = {
    'credenciales': 'Usuario o contraseña incorrectos.',
    'demasiados_intentos': 'Demasiados intentos. Espera un minuto e inténtalo de nuevo.',
    'usuario_existente': 'Ese nombre de usuario ya está en uso.',
}
MENSAJES_CONTRASENA = {
    'credenciales': 'La contraseña actual no es correcta.',
    'demasiados_intentos': 'Demasiados intentos. Espera un minuto e inténtalo de nuevo.',
}


def ipCliente():
    # nginx pone la ip real en X-Real-IP; si se corre sin nginx se usa la del socket
    return (request.headers.get('X-Real-IP') or request.remote_addr or 'desconocida').strip()


def registrar(app, ctx, requiereSesion, cookieJwt, minutos):
    reg = ctx.registro

    # guarda el token en la cookie y manda a la tienda
    def _abrirSesion(token):
        seqMin = session.get('seq_min', 0)
        session.clear()  # csrf nuevo al entrar
        session['csrf'] = secrets.token_urlsafe(32)
        if seqMin:
            session['seq_min'] = seqMin
        resp = redirect('/tienda')
        resp.set_cookie(cookieJwt, token, max_age=minutos * 60, httponly=True, secure=True,
                        samesite='Strict', path='/')
        return resp

    # login y registro hacen casi lo mismo, por eso esta funcion
    def _llamar(ruta, cuerpo, plantilla, nombre):
        status, c = ctx.auth(ruta, cuerpo)
        if status in (200, 201) and isinstance(c.get('token'), str):
            return _abrirSesion(c['token'])
        if status >= 500 or status < 400:  # 5xx o 2xx sin token = auth fallo
            raise ServicioDegradado(f'auth respondió {status}')
        codigo = str(c.get('error', ''))
        mensaje = MENSAJES_AUTH.get(codigo) or str(c.get('mensaje') or 'Datos inválidos.')
        return render_template(plantilla, error=mensaje, nombre=nombre), status

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request.method == 'GET':
            return render_template('login.html', nombre='')
        nombre = ctx.texto('nombre')
        # ojo: la contrasena NO se le quita espacio, son parte de ella
        cuerpo = {'nombre': nombre, 'contrasena': request.form.get('contrasena', ''), 'ip': ipCliente()}
        resp = _llamar('/login', cuerpo, 'login.html', nombre)
        ok = not isinstance(resp, tuple)
        reg.info('login %s: %r desde %s', 'ok' if ok else 'rechazado', nombre[:50], cuerpo['ip'][:45])
        return resp

    @app.route('/registro', methods=['GET', 'POST'])
    def registro():
        if request.method == 'GET':
            return render_template('registro.html', nombre='')
        nombre = ctx.texto('nombre')
        cuerpo = {'nombre': nombre, 'contrasena': request.form.get('contrasena', '')}
        resp = _llamar('/registro', cuerpo, 'registro.html', nombre)
        if not isinstance(resp, tuple):
            reg.info('registro: %r', nombre[:50])
        return resp

    @app.route('/cuenta/contrasena', methods=['GET', 'POST'])
    @requiereSesion
    def cuentaContrasena():
        # se manda el token para que auth sepa de quien es la cuenta
        if request.method == 'GET':
            return render_template('cuenta_contrasena.html')
        nueva = request.form.get('nueva', '')
        if nueva != request.form.get('confirmar', ''):
            return render_template('cuenta_contrasena.html',
                                   error='La contraseña nueva y su confirmación no coinciden.'), 400
        status, c = ctx.auth('/contrasena', {'token': request.cookies.get(cookieJwt, ''),
                                             'actual': request.form.get('actual', ''),
                                             'nueva': nueva})
        if status == 204:
            reg.info('contraseña cambiada: usuario %s', g.usuario['id'])
            return render_template('cuenta_contrasena.html', ok=True)
        if status >= 500 or status < 400:
            raise ServicioDegradado(f'auth respondió {status}')
        if c.get('error') == 'sesion_invalida':
            return redirect('/login')
        codigo = str(c.get('error', ''))
        mensaje = MENSAJES_CONTRASENA.get(codigo) or str(c.get('mensaje') or 'Datos inválidos.')
        return render_template('cuenta_contrasena.html', error=mensaje), status

    @app.post('/salir')
    def salir():
        # borra la sesion de flask y la cookie del jwt
        session.clear()
        resp = redirect('/login')
        resp.delete_cookie(cookieJwt, path='/', secure=True, httponly=True, samesite='Strict')
        return resp
