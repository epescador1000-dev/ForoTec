"""
Ver y modificar la base desde la terminal sin romper la replicación. Se corre dentro de un nodo:

    docker compose exec nodo-1 python -m nodo.modificar_bd "SELECT id, nombre, rol FROM usuarios"
    docker compose exec nodo-1 python -m nodo.modificar_bd "UPDATE usuarios SET rol='moderador' WHERE nombre='ana'"

- SELECT, PRAGMA, EXPLAIN y WITH se leen de la base de este nodo, en solo lectura.
- INSERT, UPDATE, DELETE, REPLACE, CREATE, ALTER y DROP se mandan al primario como la operación
  "sql" (ver operaciones.py): pasa por el log y se aplica igual en todos los nodos.
Un comando por llamada.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import uuid

from comun.http import ErrorRed, transporteHttp
from nodo.config import Config, cargarConfig
from nodo.operaciones import SQL_PERMITIDO


def leer(config: Config, sql: str) -> int:
    ruta = (config.dirDatos / "nodo.db").resolve().as_uri()
    con = sqlite3.connect(f"{ruta}?mode=ro", uri=True, timeout=5)
    try:
        cur = con.execute(sql)
        if cur.description:
            print("\t".join(c[0] for c in cur.description))
            for fila in cur:
                print("\t".join("" if v is None else str(v) for v in fila))
    except sqlite3.Error as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        con.close()
    return 0


def escribir(config: Config, sql: str) -> int:
    enviar = transporteHttp(config.claveHmac)
    # El mismo id_solicitud en cada intento: si un nodo ya la aplicó, no se repite.
    cuerpo = {"tipo": "sql", "solicitud": {"sql": sql}, "id_solicitud": uuid.uuid4().hex}
    urls = {config.nodoId: "http://localhost:5000", **config.pares}
    for nodoId, url in urls.items():
        try:
            r = enviar("POST", url, "/escribir", cuerpo, 15)
        except ErrorRed:
            continue
        if r.cuerpo.get("error") == "no_soy_primario":
            continue
        if r.status == 200:
            print(f"Listo: operación {r.cuerpo['seq']} ({r.cuerpo['estado']}), primario nodo-{nodoId}.")
            return 0
        print(f"Error {r.status} (nodo-{nodoId}): {r.cuerpo.get('mensaje') or r.cuerpo}", file=sys.stderr)
        return 1
    print("Ningún nodo aceptó la escritura: revisa que haya primario y mayoría (monitor).",
          file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    sql = " ".join(argv).strip()
    if not sql:
        print(__doc__)
        return 2
    config = cargarConfig(os.environ)
    if sql.split(None, 1)[0].lower() in SQL_PERMITIDO:
        return escribir(config, sql)
    return leer(config, sql)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
