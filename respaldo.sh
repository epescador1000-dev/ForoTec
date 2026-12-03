#!/bin/bash
# Guarda o restaura los datos de ForoTec (las 3 bases, las imagenes y el .env) en un solo archivo.
#   bash respaldo.sh guardar                     crea respaldo-forotec-FECHA.tar.gz
#   bash respaldo.sh restaurar ARCHIVO.tar.gz    reemplaza los datos actuales por los del archivo
# El .env va incluido porque sin su CLAVE_CHAT los chats cifrados no se pueden leer.
# El archivo tiene claves: no lo subas a git (.gitignore ya lo excluye).
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash en Windows: no convertir /v en C:/...
cd "$(dirname "$0")"

VOLUMENES="datos-1 datos-2 datos-3 imagenes"
PROYECTO=proyfin   # el "name:" de docker-compose.yml
tmp=$(mktemp -d ./.respaldo-tmp.XXXX)
trap 'rm -rf "$tmp"' EXIT

case "${1:-}" in
guardar)
    salida="respaldo-forotec-$(date +%Y%m%d-%H%M).tar.gz"
    docker compose stop   # copia consistente: nadie escribe mientras se copia
    for v in $VOLUMENES; do
        docker run --rm -v "${PROYECTO}_$v:/v:ro" alpine tar cf - -C /v . > "$tmp/$v.tar"
    done
    cp .env "$tmp/.env"
    tar czf "$salida" -C "$tmp" .
    docker compose up -d
    echo "Respaldo listo: $salida"
    echo "En Codespaces: clic derecho sobre el archivo en el explorador > Download."
    ;;
restaurar)
    archivo="${2:?Falta el archivo: bash respaldo.sh restaurar respaldo-forotec-....tar.gz}"
    tar xzf "$archivo" -C "$tmp"
    for v in $VOLUMENES; do [ -f "$tmp/$v.tar" ] || { echo "El respaldo no trae $v"; exit 1; }; done
    docker compose down
    [ -f .env ] && cp .env ".env.antes-de-restaurar"
    cp "$tmp/.env" .env
    docker compose up --no-start --build   # crea los volumenes vacios, con sus etiquetas de compose
    for v in $VOLUMENES; do
        docker run --rm -i -v "${PROYECTO}_$v:/v" alpine \
            sh -c 'find /v -mindepth 1 -delete && tar xf - -C /v' < "$tmp/$v.tar"
    done
    docker compose up -d
    echo "Datos restaurados de $archivo (el .env anterior quedo en .env.antes-de-restaurar)."
    ;;
*)
    echo "Uso: bash respaldo.sh guardar | bash respaldo.sh restaurar ARCHIVO.tar.gz"
    exit 1
    ;;
esac
