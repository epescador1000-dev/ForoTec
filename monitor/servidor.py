"""Monitor del clúster (http://localhost:8090/status).

Cada segundo le pregunta GET /salud a los tres nodos y a las dos apps, y arma una página
con una tarjeta por nodo: si está vivo, su rol, su época y qué tan atrasado va.

- Un nodo que no contesta en 0.5 s se marca como caído (llega como None).
- El retraso de un nodo es el seq_confirmado más alto de los vivos menos el suyo.
- Si hay dos primarios en la misma época se avisa como "split brain".
"""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, redirect, render_template

from comun.http import ErrorRed, Transporte, parsearPares, transporteHttp
from comun.registro import obtenerRegistro

UMBRAL_RETRASO = 50   # operaciones de atraso a partir de las cuales se pinta en amarillo
TIMEOUT_SALUD = 0.5
PERIODO = 1.0


def estadoCluster(saludes: dict) -> dict:
    """Aquí se calcula todo el estado a partir de las respuestas de /salud. No usa red: solo junta lo que ya se recibió."""
    vivos = {n: s for n, s in saludes.items() if s is not None}
    maxSeq = max((s["seq_confirmado"] for s in vivos.values()), default=0)
    nodos = {}
    for n, s in saludes.items():
        if s is None:
            nodos[n] = {"vivo": False, "rol": None, "epoca": None, "seq_confirmado": None,
                        "retraso": None, "alerta": True, "listo": False}
        else:
            retraso = maxSeq - s["seq_confirmado"]
            nodos[n] = {"vivo": True, "rol": s.get("rol"), "epoca": s.get("epoca"),
                        "seq_confirmado": s["seq_confirmado"], "retraso": retraso,
                        "alerta": retraso > UMBRAL_RETRASO, "listo": bool(s.get("listo"))}
    # El primario "real" es el de la época más alta; un primario viejo aislado no cuenta.
    maxEpoca = max((s["epoca"] for s in vivos.values()), default=None)
    primarios = sorted(n for n, s in vivos.items()
                       if s.get("rol") == "primario" and s["epoca"] == maxEpoca)
    return {"nodos": nodos, "primario": primarios[0] if primarios else None,
            "split_brain": len(primarios) > 1}


def _color(n: dict) -> str:
    """Clase CSS de la tarjeta: rojo caído, amarillo con alerta, verde bien."""
    if not n["vivo"]:
        return "nodo-caido"
    return "nodo-alerta" if n["alerta"] or not n["listo"] else "nodo-ok"


def _esInt(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _valida(s: dict) -> bool:
    """Revisa que la respuesta de /salud traiga rol (texto), epoca y seq_confirmado (enteros)."""
    return (isinstance(s.get("rol"), str) and _esInt(s.get("epoca"))
            and _esInt(s.get("seq_confirmado")))


def _consultar(transporte: Transporte, url: str) -> dict | None:
    """GET /salud a un servicio. None si no contesta."""
    try:
        r = transporte("GET", url, "/salud", None, TIMEOUT_SALUD)
    except ErrorRed:
        return None
    return r.cuerpo if r.status == 200 and r.cuerpo else None


def crearApp(nodos: dict, transporte: Transporte, iniciarHilo: bool = True,
              apps: dict | None = None) -> Flask:
    """Crea la app del monitor y, si iniciarHilo, el hilo que sondea cada segundo."""
    app = Flask(__name__)
    registro = obtenerRegistro("monitor")
    apps = apps or {}
    lock = threading.Lock()
    ultimo = {"estado": estadoCluster({n: None for n in nodos}), "apps": {}, "actualizado": None}
    alertasPrevias: set = set()   # para escribir en el log solo cuando una alerta empieza o termina
    malformados = [set()]
    detener = threading.Event()

    def alertasDe(estado: dict) -> set:
        # Textos de las alertas activas en este momento.
        a = set()
        for n, d in estado["nodos"].items():
            if not d["vivo"]:
                a.add(f"nodo-{n} caído")
            elif d["alerta"]:
                a.add(f"nodo-{n} con retraso {d["retraso"]} > {UMBRAL_RETRASO}")
        if estado["split_brain"]:
            a.add("split brain: más de un primario en la época máxima")
        return a

    def sondear() -> None:
        # Una vuelta: consulta a todos al mismo tiempo (un hilo por destino) y guarda el resultado.
        nonlocal alertasPrevias
        destinos = [("n", n, u) for n, u in nodos.items()] + [("a", k, u) for k, u in apps.items()]
        with ThreadPoolExecutor(max_workers=max(1, len(destinos))) as pool:
            resultados = list(pool.map(lambda d: (d[0], d[1], _consultar(transporte, d[2])),
                                       destinos))
        saludes, malos = {}, set()
        for t, k, s in resultados:
            if t == "n":
                if s is not None and not _valida(s):
                    malos.add(k)
                    s = None  # si la respuesta viene rara se toma como nodo caído
                saludes[k] = s
        for k in sorted(malos - malformados[0]):
            registro.warning(f"respuesta de /salud inválida de nodo-{k}; se trata como caído")
        malformados[0] = malos
        estado = estadoCluster(saludes)
        estadoApps = {k: (s or {"estado": "caida"}) for t, k, s in resultados if t == "a"}
        with lock:
            ultimo.update(estado=estado, apps=estadoApps, actualizado=time.time())
        nuevas = alertasDe(estado)
        for msg in sorted(nuevas - alertasPrevias):
            registro.warning(f"ALERTA {msg}")
        for msg in sorted(alertasPrevias - nuevas):
            registro.info(f"RECUPERADO {msg}")
        alertasPrevias = nuevas

    def bucle() -> None:
        while not detener.is_set():
            inicio = time.monotonic()
            try:
                sondear()
            except Exception as e:  # Ojo: un sondeo que falla no debe tumbar el monitor
                registro.error(f"error sondeando: {e}")
            detener.wait(max(0.0, PERIODO - (time.monotonic() - inicio)))

    def instantanea() -> dict:
        # Copia del último estado, para leerlo sin que el hilo lo cambie a la mitad.
        with lock:
            return {**ultimo["estado"], "apps": dict(ultimo["apps"]),
                    "actualizado": ultimo["actualizado"]}

    @app.get("/")
    def raiz():
        return redirect("/status")

    @app.get("/status.json")
    def statusJson():
        return jsonify(instantanea())

    @app.get("/status")
    def status():
        d = instantanea()
        tarjetas = [{"id": n, "color": _color(v), **v} for n, v in sorted(d["nodos"].items())]
        return render_template("status.html", tarjetas=tarjetas, primario=d["primario"],
                               splitBrain=d["split_brain"], apps=sorted(d["apps"].items()))

    app.sondear = sondear
    app.detener = detener.set
    if iniciarHilo:
        threading.Thread(target=bucle, name="sondeador", daemon=True).start()
    return app


def main() -> None:
    env = os.environ
    nodos = {int(k): u for k, u in parsearPares(env["NODOS"]).items()}
    apps = parsearPares(env.get("APPS", "app-1=http://app-1:5000,app-2=http://app-2:5000"))
    app = crearApp(nodos, transporteHttp(env["CLAVE_HMAC"].encode()), apps=apps)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # la página se recarga cada segundo, sin esto se llena el log
    obtenerRegistro("monitor").info("monitor escuchando en el puerto 5000")
    app.run(host="0.0.0.0", port=5000, threaded=True)


if __name__ == "__main__":
    main()
