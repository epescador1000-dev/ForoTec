#!/bin/sh
# Fallas de red sobre la interfaz de "replicacion" del nodo al que se pega el contenedor.
#   red retraso MS       retrasa todo lo que sale por esa interfaz (ej. red retraso 300)
#   red perdida PCT      pierde ese porcentaje de paquetes (ej. red perdida 20)
#   red bloquear N       corta el tráfico con nodo-N (1, 2 o 3) en los dos sentidos
#   red desbloquear N    lo vuelve a permitir
#   red limpiar          quita retraso, pérdida y bloqueos
#   red ver              muestra lo que está aplicado
set -e

IF=$(ip -o -4 addr show | awk '/ 172\.30\.30\./ {print $2}' | head -n 1)
if [ -z "$IF" ]; then
    echo "No encontré la red replicacion. ¿Usaste --net container:nodo-N?" >&2
    exit 1
fi

ipNodo() {
    case "$1" in
        1|2|3|4) echo "172.30.30.1$1" ;;
        *) echo "Nodo inválido: $1 (usa 1, 2, 3 o 4)" >&2; exit 1 ;;
    esac
}

case "$1" in
    retraso)
        tc qdisc replace dev "$IF" root netem delay "${2:?falta el retraso en ms}ms"
        echo "retraso de $2 ms en $IF" ;;
    perdida)
        tc qdisc replace dev "$IF" root netem loss "${2:?falta el porcentaje}%"
        echo "pérdida de $2 % en $IF" ;;
    bloquear)
        IP=$(ipNodo "${2:?falta el número de nodo}")
        iptables -A OUTPUT -d "$IP" -j DROP
        iptables -A INPUT -s "$IP" -j DROP
        echo "bloqueado el tráfico con nodo-$2 ($IP)" ;;
    desbloquear)
        IP=$(ipNodo "${2:?falta el número de nodo}")
        while iptables -D OUTPUT -d "$IP" -j DROP 2>/dev/null; do :; done
        while iptables -D INPUT -s "$IP" -j DROP 2>/dev/null; do :; done
        echo "desbloqueado nodo-$2" ;;
    limpiar)
        tc qdisc del dev "$IF" root 2>/dev/null || true
        iptables -F INPUT
        iptables -F OUTPUT
        echo "red limpia en $IF" ;;
    ver)
        echo "interfaz de replicacion: $IF"
        tc qdisc show dev "$IF"
        iptables -S INPUT
        iptables -S OUTPUT ;;
    *)
        sed -n '2,8p' "$0"
        exit 1 ;;
esac
