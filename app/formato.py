"""Aquí están los filtros de Jinja que usan las plantillas:

- formatoPost: citas con > y enlaces >>N dentro de los posts
- fecha4chan: fechas al estilo 4chan en hora de Puebla
- hace: "hace X minutos"
- abreviatura: el /tec/ de cada tablón
Nada de esto se guarda en la base; se calcula cada vez que se arma la página.
"""
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from markupsafe import Markup, escape

# Puebla es UTC-6 todo el año (México quitó el horario de verano en 2022)
ZONA_PUEBLA = timezone(timedelta(hours=-6))
DIAS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")

# Ojo: se busca &gt; y no > porque cuando se aplican, el texto ya está escapado
patronEnlace = re.compile(r"&gt;&gt;(\d+)")
patronEnlaceInicial = re.compile(r"&gt;&gt;\d")


def leerFecha(iso: str) -> datetime:
    fecha = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")
    return fecha.replace(tzinfo=timezone.utc)


def formatoPost(texto: str, urlHilo: str = "") -> Markup:
    # Ojo con el orden: primero se escapa todo y luego se agregan nuestras etiquetas;
    # al revés, alguien podría meter HTML en un post
    base = str(escape(urlHilo))
    lineas = []
    for linea in str(escape(texto or "")).split('\n'):
        esCita = linea.startswith("&gt;") and not patronEnlaceInicial.match(linea)
        linea = patronEnlace.sub(
            lambda m: f'<a class="cita-enlace" href="{base}#p{m.group(1)}">&gt;&gt;{m.group(1)}</a>', linea)
        if esCita:
            linea = f'<span class="cita">{linea}</span>'
        lineas.append(linea)
    return Markup('\n'.join(lineas))


def fecha4chan(iso: str) -> str:
    # Por ejemplo '2026-11-28T15:04:05Z' queda '28/11/26(Sáb)09:04:05' (hora de Puebla)
    if not iso:
        return ""
    try:
        fecha = leerFecha(iso).astimezone(ZONA_PUEBLA)
    except (TypeError, ValueError):
        return iso
    return f"{fecha:%d/%m/%y}({DIAS[fecha.weekday()]}){fecha:%H:%M:%S}"


def plural(n: int, singular: str, varios: str) -> str:
    return f"hace {n} {singular if n == 1 else varios}"


def hace(iso: str, ahora: datetime | None = None) -> str:
    try:
        fecha = leerFecha(iso)
    except (TypeError, ValueError):
        return iso or ""
    segundos = ((ahora or datetime.now(timezone.utc)) - fecha).total_seconds()
    if segundos < 60:
        return "hace un momento"
    if segundos < 3600:
        return plural(int(segundos // 60), "minuto", "minutos")
    if segundos < 86400:
        return plural(int(segundos // 3600), "hora", "horas")
    return plural(int(segundos // 86400), "día", "días")


def abreviatura(nombre: str) -> str:
    # 'Tecnología' queda 'tec': minúsculas, sin acentos, 3 letras
    sinAcentos = unicodedata.normalize("NFKD", nombre or "").encode("ascii", "ignore").decode()
    return "".join(c for c in sinAcentos.lower() if c.isalnum())[:3]


def registrar(app) -> None:
    app.add_template_filter(formatoPost, "formatoPost")
    app.add_template_filter(fecha4chan, "fecha4chan")
    app.add_template_filter(hace, "hace")
    app.add_template_filter(abreviatura, "abreviatura")
