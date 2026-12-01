"""Funciones de seguridad que comparten la app, auth y los nodos.

Incluye la firma HMAC de las peticiones entre servicios, los tokens de sesión (JWT), el manejo
de contraseñas con bcrypt y el cifrado de los mensajes del chat.
"""
import hashlib
import hmac

import bcrypt
import jwt
from cryptography.fernet import Fernet


def firmar(clave: bytes, metodo: str, ruta: str, cuerpo: bytes, ts: int) -> str:
    """Calcula el HMAC-SHA256 del método, la ruta, la hora y el cuerpo de la petición."""
    mensaje = f"{metodo}\n{ruta}\n{ts}\n".encode() + cuerpo
    return hmac.new(clave, mensaje, hashlib.sha256).hexdigest()


def verificarFirma(clave: bytes, metodo: str, ruta: str, cuerpo: bytes, ts: int,
                    firma: str, ahora: int, tolerancia: int = 30) -> bool:
    """Comprueba la firma de una petición. Se rechazan las que tienen más de 30 s de diferencia."""
    if abs(ahora - ts) > tolerancia:  # evita que una petición grabada se repita más tarde
        return False
    esperada = firmar(clave, metodo, ruta, cuerpo, ts)
    # compare_digest tarda lo mismo sin importar dónde difieren, lo que evita ataques de tiempo.
    return hmac.compare_digest(esperada.encode(), firma.encode("utf-8", "replace"))


def emitirJwt(clave: str, usuarioId: int, nombre: str, rol: str,
               ahora: int, minutos: int = 30) -> str:
    """Genera el token de sesión con el id, el nombre y el rol del usuario. Vence en 30 minutos."""
    datos = {"sub": str(usuarioId), "nombre": nombre, "rol": rol,
             "iat": ahora, "exp": ahora + minutos * 60}
    return jwt.encode(datos, clave, algorithm="HS256")


def validarJwt(clave: str, token: str, ahora: int) -> dict | None:
    """Regresa los datos del token, o None si no es válido.

    El vencimiento se revisa contra `ahora` y no con el reloj de la librería, para poder probarlo.
    """
    try:
        datos = jwt.decode(token, clave, algorithms=["HS256"],
                           options={"verify_exp": False, "verify_iat": False})
    except jwt.PyJWTError:
        return None
    if ahora >= datos.get("exp", 0):
        return None
    return datos


def hashContrasena(texto: str) -> str:
    """Hash bcrypt con sal aleatoria; el mismo texto produce un hash distinto cada vez."""
    return bcrypt.hashpw(texto.encode(), bcrypt.gensalt()).decode()


def verificarContrasena(texto: str, hash_: str) -> bool:
    """Compara una contraseña con su hash."""
    try:
        return bcrypt.checkpw(texto.encode(), hash_.encode())
    except ValueError:  # el hash guardado no tiene un formato válido
        return False


def cifrar(clave: bytes, texto: str) -> str:
    """Cifra un mensaje del chat con Fernet (AES más HMAC) usando CLAVE_CHAT."""
    return Fernet(clave).encrypt(texto.encode()).decode()


def descifrar(clave: bytes, cifrado: str) -> str:
    """Descifra un mensaje. Si fue alterado, Fernet lanza InvalidToken."""
    return Fernet(clave).decrypt(cifrado.encode()).decode()
