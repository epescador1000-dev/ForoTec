"""Aquí se manejan las imágenes que suben los usuarios (foro y tienda).

- Se revisa que de verdad sea una imagen.
- Se convierte a WebP; así se pierden los metadatos, como el GPS de la foto.
- Se guarda en disco en dos tamaños: grande y miniatura (_t).
"""
import io
import os
import re
import secrets
import warnings
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageOps

# Ojo: arriba de esto Pillow avisa de una posible "bomba de descompresión"
Image.MAX_IMAGE_PIXELS = 40_000_000

SECCIONES = ("foro", "tienda")
MAX_BYTES = 5 * 1024 * 1024      # 5 MB
MAX_PIXELES = 40_000_000         # 40 megapixeles
LADO_GRANDE = 1600
LADO_MINIATURA = 250
FORMATOS = ["JPEG", "PNG", "GIF", "WEBP"]

# Nombres válidos: 32 caracteres hex, "_t" opcional (miniatura) y ".webp"
NOMBRE_VALIDO = re.compile(r"[0-9a-f]{32}(_t)?\.webp")
ID_VALIDO = re.compile(r"[0-9a-f]{32}")

MSG_INVALIDA = "El archivo no es una imagen válida (JPEG, PNG, GIF o WebP)."
MSG_PESO = "La imagen pesa más de 5 MB."
MSG_PIXELES = "La imagen es demasiado grande (máximo 40 megapíxeles)."


class ImagenInvalida(Exception):
    def __init__(self, mensaje: str):
        super().__init__(mensaje)
        self.mensaje = mensaje


def aWebp(imagen: Image.Image, ladoMaximo: int) -> bytes:
    # Ojo: thumbnail() cambia la imagen original, por eso se usa una copia
    copia = imagen.copy()
    copia.thumbnail((ladoMaximo, ladoMaximo))
    buffer = io.BytesIO()
    copia.save(buffer, "WEBP", quality=82)
    return buffer.getvalue()


def aRgb(imagen: Image.Image) -> Image.Image:
    # Lo transparente se pone sobre fondo blanco; si no, saldría negro
    tieneTransparencia = imagen.mode in ("RGBA", "LA") or (
        imagen.mode == "P" and "transparency" in imagen.info)
    if tieneTransparencia:
        rgba = imagen.convert("RGBA")
        fondo = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(fondo, rgba).convert("RGB")
    return imagen.convert("RGB")


def procesar(datos: bytes) -> tuple[bytes, bytes]:
    """Aquí se valida y se convierte: regresa (webpGrande, webpMiniatura) o lanza ImagenInvalida."""
    if len(datos) > MAX_BYTES:
        raise ImagenInvalida(MSG_PESO)

    try:
        with warnings.catch_warnings():
            # el aviso de bomba de descompresión se vuelve error para poder atraparlo
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            # - primera apertura: verify() revisa que no esté roto, pero deja la imagen inservible
            with Image.open(io.BytesIO(datos), formats=FORMATOS) as prueba:
                prueba.verify()

            # - segunda apertura: ahora sí para trabajar
            with Image.open(io.BytesIO(datos), formats=FORMATOS) as imagen:
                if imagen.width * imagen.height > MAX_PIXELES:
                    raise ImagenInvalida(MSG_PIXELES)
                imagen.seek(0)  # en un GIF animado se queda solo el primer cuadro
                rgb = aRgb(ImageOps.exif_transpose(imagen))

            return aWebp(rgb, LADO_GRANDE), aWebp(rgb, LADO_MINIATURA)
    except ImagenInvalida:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise ImagenInvalida(MSG_PIXELES) from None
    except Exception:
        raise ImagenInvalida(MSG_INVALIDA) from None


def escribirArchivo(ruta: Path, contenido: bytes) -> None:
    # Aquí se escribe a un .tmp y luego se renombra: nunca queda un archivo a medias
    temporal = ruta.with_name(ruta.name + ".tmp")
    try:
        temporal.write_bytes(contenido)
        os.chmod(temporal, 0o644)
        os.replace(temporal, ruta)
    except BaseException:
        temporal.unlink(missing_ok=True)
        raise


def guardar(dirBase: Path, seccion: str, archivo) -> str:
    """Procesa el archivo subido y lo guarda en <dirBase>/<seccion>/. Regresa su id."""
    if seccion not in SECCIONES:
        raise ValueError("sección desconocida")

    # Ojo: se lee un byte de más para saber si se pasó del límite
    datos = archivo.stream.read(MAX_BYTES + 1)
    grande, miniatura = procesar(datos)

    carpeta = Path(dirBase) / seccion
    carpeta.mkdir(parents=True, exist_ok=True)
    os.chmod(carpeta, 0o755)

    idImagen = secrets.token_hex(16)
    try:
        escribirArchivo(carpeta / f"{idImagen}_t.webp", miniatura)
        escribirArchivo(carpeta / f"{idImagen}.webp", grande)
    except BaseException:
        borrar(dirBase, seccion, [idImagen])
        raise
    return idImagen


def borrar(dirBase: Path, seccion: str, ids: Iterable[str]) -> None:
    """Borra la grande y la miniatura de cada id. Los ids inválidos o ya borrados se saltan."""
    if seccion not in SECCIONES:
        return
    for idImagen in ids:
        if not isinstance(idImagen, str) or not ID_VALIDO.fullmatch(idImagen):
            continue
        for sufijo in ("", "_t"):
            try:
                (Path(dirBase) / seccion / f"{idImagen}{sufijo}.webp").unlink()
            except OSError:
                pass


def rutaSegura(dirBase: Path, seccion: str, nombre: str) -> Path | None:
    # Aquí se evita que alguien pida "../../etc/passwd": solo pasan nombres con el formato esperado
    if seccion not in SECCIONES or not isinstance(nombre, str) or not NOMBRE_VALIDO.fullmatch(nombre):
        return None
    return Path(dirBase) / seccion / nombre
