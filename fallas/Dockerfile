# Herramienta para simular fallas de red en un nodo sin cambiar el sistema.
# Se construye una vez:   docker build -t forotec-red fallas
# Se usa "pegada" a la red de un nodo, por ejemplo:
#   docker run --rm --net container:nodo-3 --cap-add NET_ADMIN forotec-red retraso 300
# Solo toca la interfaz de la red "replicacion" del nodo (el tráfico entre nodos).
FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends iproute2 iptables \
    && rm -rf /var/lib/apt/lists/*
COPY red.sh /usr/local/bin/red
RUN chmod +x /usr/local/bin/red
ENTRYPOINT ["red"]
