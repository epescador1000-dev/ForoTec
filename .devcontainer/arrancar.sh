#!/bin/bash
# Se corre cada vez que el Codespace arranca: espera a Docker y levanta ForoTec.
cd "$(dirname "$0")/.."

for i in $(seq 1 60); do
    docker info >/dev/null 2>&1 && break
    sleep 2
done
if ! docker info >/dev/null 2>&1; then
    echo "ForoTec: Docker no respondió. Corre a mano: docker compose up -d --build"
    exit 0
fi

echo "ForoTec: levantando los contenedores (la primera vez tarda unos minutos)..."
docker compose up -d --build

echo
echo "ForoTec listo."
echo "  Página:  pestaña PUERTOS > 8443 (ForoTec) > abrir en el navegador"
echo "  Monitor: pestaña PUERTOS > 8090 (Monitor)"
echo "  Admin:   usuario admin; contraseña TecPuebla2026 si no creaste el secreto (grep ADMIN_CONTRASENA .env)"
echo "  Para que otros entren sin cuenta de GitHub: clic derecho en el puerto 8443 >"
echo "  Visibilidad del puerto > Public"
