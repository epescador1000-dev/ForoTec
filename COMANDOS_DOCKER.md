# Comandos de Docker y escenarios de falla — ForoTec

Todo se escribe en PowerShell, dentro de esta carpeta. Servicios: `nodo-1`, `nodo-2`, `nodo-3`,
`auth`, `app-1`, `app-2`, `gateway`, `monitor`.

## Levantar y detener

```
docker compose up -d --build        # construir y levantar todo
docker compose up -d                # levantar sin reconstruir
docker compose down                 # detener (conserva datos e imágenes)
docker compose down -v              # detener y BORRAR datos e imágenes
docker compose restart              # reiniciar todo
```

## Estado y logs

```
docker compose ps                   # estado de los contenedores
docker compose logs -f              # logs de todo, en vivo (Ctrl+C para salir)
docker compose logs -f nodo-1       # logs de un servicio
docker compose logs --tail 50 app-1 # últimas 50 líneas
docker compose logs nodo-3 | Select-String "recuperaci"   # buscar algo en los logs
```

## Un servicio

```
docker compose stop nodo-2          # detenerlo
docker compose start nodo-2         # encenderlo de nuevo
docker compose kill nodo-1          # matarlo de golpe (caída abrupta)
docker compose pause nodo-2         # congelar el proceso
docker compose unpause nodo-2       # descongelarlo
docker compose restart gateway      # reiniciarlo
docker compose up -d --build app-1  # reconstruirlo después de cambiar su código
docker compose up -d gateway        # aplicar cambios de DOMINIO o puertos en .env
docker compose exec nodo-1 sh       # abrir una terminal dentro (exit para salir)
```

## Agregar un servidor más (4 nodos)

`docker-compose.4nodos.yml` suma `nodo-4`. Con 4 nodos la mayoría es 3 (aguanta 1 caído, no 2).
`nodo-4` arranca vacío, se pone al día solo y es el último en la prioridad de failover.

```
docker compose -f docker-compose.yml -f docker-compose.4nodos.yml up -d --build   # 4 nodos
docker compose -f docker-compose.yml -f docker-compose.4nodos.yml stop nodo-4     # caída de nodo-4
docker compose up -d --remove-orphans                                             # volver a 3 nodos
docker volume rm proyfin_datos-4                                                  # borrar sus datos
```

---

# Escenarios de falla

## Preparación (una sola vez)

1. Todo arriba: `docker compose up -d`. Abre el monitor en http://localhost:8090; ahí se ve quién es
   el primario, la época y qué tan atrasado va cada nodo.
2. Construye la herramienta de fallas de red (solo la primera vez, necesita internet):

   ```
   docker build -t forotec-red fallas
   ```

   Es un contenedor que se "pega" a la red de un nodo y le mete retraso, pérdida de paquetes o
   bloqueos, solo en la red de replicación (el tráfico entre nodos). No cambia el sistema.

3. En cada ventana de PowerShell nueva, pega estas tres funciones:

   ```
   function red { param($nodo) docker run --rm --net "container:nodo-$nodo" --cap-add NET_ADMIN forotec-red @args }
   function escrituras { param($n) docker compose exec -T app-1 python -c "import os,uuid; from app.cliente_datos import ClienteDatos; d=ClienteDatos.desdeEntorno(os.environ); [d.escribir('auditar', {'evento': 'prueba', 'detalle': str(i)}, str(uuid.uuid4())) for i in range($n)]; print('$n escrituras listas')" }
   function comparar { foreach ($n in 1,2,3) { docker compose exec -T "nodo-$n" python -c "import sqlite3; c=sqlite3.connect('file:/data/nodo.db?mode=ro', uri=True); print('nodo-$n', dict(c.execute('select clave, valor from estado_nodo')))" } }
   ```

   | Función | Para qué |
   |---|---|
   | `red 3 retraso 300` | 300 ms de retraso en la red de replicación de nodo-3 |
   | `red 3 perdida 20` | pierde el 20 % de los paquetes de nodo-3 |
   | `red 2 bloquear 1` | corta la comunicación entre nodo-2 y nodo-1 |
   | `red 2 desbloquear 1` | la regresa |
   | `red 3 limpiar` | quita todo lo anterior en nodo-3 |
   | `red 3 ver` | muestra lo que tiene aplicado nodo-3 |
   | `escrituras 50` | hace 50 escrituras (eventos de auditoría) usando el cliente de la app |
   | `comparar` | muestra `ultimo_seq`, `seq_confirmado` y `epoca` de los 3 nodos; si coinciden, los nodos convergieron |

4. Cuentas para los escenarios con la tienda (E9, E13, E14, E15): en https://localhost:8443/registro
   crea tres usuarios: `vendedor1`, `ana1` y `luis1`, los tres con la contraseña de práctica
   `Practica2026`. Usa tres navegadores o ventanas de incógnito, una por usuario. El admin es
   `admin` (en el zip y en Codespaces, `TecPuebla2026`).

Ojo: los escenarios dejan datos de prueba en la base. Para empezar de cero: `docker compose down -v`
y luego `docker compose up -d` (borra TODO).

Si algo queda raro después de un escenario: `red 1 limpiar`, `red 2 limpiar`, `red 3 limpiar` y
`docker compose up -d --force-recreate` (conserva los datos).

## E0. Prueba de humo

- **Provocar:** nada. Entra al foro y abre un hilo con imagen.
- **Esperado:** el monitor muestra los 3 nodos en verde y nodo-1 como primario. `comparar` da el mismo
  `ultimo_seq` en los tres.

## E1. Caída de una réplica

- **Provocar:** `docker compose stop nodo-3`
- **Esperado:** nodo-1 sigue de primario. Con 2 de 3 hay mayoría: publicar en la tienda y en el foro
  sigue funcionando. El monitor marca nodo-3 en rojo.
- **Restaurar:** `docker compose start nodo-3`. Se pone al día solo; `comparar` vuelve a coincidir.
- **Evidencia:** `docker compose logs nodo-3 | Select-String "recuperaci"`

## E2. Caída del primario

- **Provocar:** `docker compose kill nodo-1`
- **Esperado:** en unos 3 a 5 segundos nodo-2 pasa a primario con la época + 1. La página sigue
  funcionando y no se pierde nada de lo que ya estaba confirmado.
- **Restaurar:** `docker compose start nodo-1`
- **Evidencia:** `docker compose logs nodo-2 | Select-String "rol=primario"`

## E3. Regreso del primario original

- **Provocar:** haz E2 y, cuando nodo-2 ya sea primario, `docker compose start nodo-1`.
- **Esperado:** nodo-1 entra como réplica, baja lo que le falta y, como tiene más prioridad, nodo-2
  le cede el puesto (traspaso). nodo-1 vuelve a ser primario con otra época más.
- **Evidencia:** `docker compose logs nodo-2 | Select-String "cedo el rol"` y
  `docker compose logs nodo-1 | Select-String "rol=primario"`

## E4. Proceso congelado

- **Provocar:** `docker compose pause nodo-2`
- **Esperado:** el monitor lo marca caído (no contesta los heartbeats). Siguen nodo-1 y nodo-3.
- **Restaurar:** `docker compose unpause nodo-2`. Se pone al día; `comparar` coincide.

## E5. El primario queda aislado (partición)

- **Provocar:**
  ```
  docker network disconnect proyfin_replicacion nodo-1
  docker network disconnect proyfin_datos nodo-1
  ```
- **Esperado:** nodo-1 queda solo y sin mayoría: deja de aceptar escrituras. nodo-2 pasa a primario.
  Nunca hay dos primarios en la misma época (el monitor no muestra "split brain").
- **Restaurar:**
  ```
  docker network connect --ip 172.30.30.11 --alias nodo-1 proyfin_replicacion nodo-1
  docker network connect --ip 172.30.20.11 --alias nodo-1 proyfin_datos nodo-1
  ```
  nodo-1 ve la época mayor, se retira y se pone al día.
- **Evidencia:** `docker compose logs nodo-1 | Select-String "me retiro"`

## E6. Latencia entre nodos

- **Provocar:** `red 3 retraso 300`
- **Esperado:** publicar en la tienda (espera mayoría) y crear hilos (inmediato) siguen respondiendo en
  menos de 1 segundo, porque el primario confirma con nodo-2. nodo-3 recibe los cambios con retraso.
- **Restaurar:** `red 3 limpiar`
- **Evidencia:** `red 3 ver` muestra `netem delay 300ms`.

## E7. Pérdida de mensajes

- **A. Pérdida de paquetes en una réplica:** `red 3 perdida 20`, luego `escrituras 50`, luego
  `red 3 limpiar` y `comparar`. TCP vuelve a mandar lo que se pierde; los 3 nodos terminan iguales.
- **B. Pérdida en el primario:** `red 1 perdida 20`, `escrituras 50`, `red 1 limpiar`, `comparar`.
  Algunos envíos a las réplicas fallan y se reintentan; no quedan huecos.
- **C. Una réplica se queda atrás y cambia el primario:**
  1. `red 1 bloquear 3` (nodo-1 ya no le manda nada a nodo-3)
  2. `escrituras 20` (nodo-3 se queda atrás; nodo-2 sí las tiene)
  3. `docker compose kill nodo-1` → nodo-2 pasa a primario y le manda a nodo-3 lo que le falta.
  4. `docker compose start nodo-1` (al reiniciar, el bloqueo desaparece) y `comparar`.
- **Evidencia:** `docker compose logs nodo-3 | Select-String "hueco"` o
  `docker compose logs nodo-2 | Select-String "reconfirmado"` (depende del momento exacto del kill).

## E8. Dos nodos caídos

- **Provocar:** `docker compose stop nodo-2 nodo-3`
- **Esperado:** sin mayoría. El foro y la tienda se pueden ver, pero publicar, responder o vender
  muestra "Servicio temporalmente no disponible".
- **Restaurar:** `docker compose start nodo-2` (con 2 de 3 ya se puede escribir) y luego
  `docker compose start nodo-3`.

## E9. Venta concurrente

- **Preparar:** `vendedor1` publica un artículo. `ana1` y `luis1` entran a la publicación y pulsan
  "Enviar mensaje al vendedor" (así quedan como interesados). Luego `docker compose stop nodo-3`.
- **Provocar:** `vendedor1` abre la publicación en **dos pestañas**. En una elige a ana1 y en la otra a
  luis1 en "Comprador". Pulsa "Marcar vendido" en la primera y luego en la segunda, sin recargar.
- **Esperado:** solo una venta pasa. La segunda pestaña muestra "Esta publicación ya se marcó como
  vendido a ana1" (409), porque su formulario lleva una versión vieja. Los nodos quedan con el mismo
  comprador.
- **Restaurar:** `docker compose start nodo-3` y `comparar`.

## E10. Caída de una app y de auth

- **Provocar:** `docker compose stop app-1`, recarga la página varias veces; luego
  `docker compose stop auth`.
- **Esperado:** sin app-1, nginx manda todo a app-2 y la página sigue igual. Sin auth, quien ya tenía
  sesión sigue navegando, pero entrar o registrarse muestra "Servicio temporalmente no disponible".
  En el monitor, la tabla de apps muestra el circuito de auth abierto.
- **Restaurar:** `docker compose start app-1 auth`

## E11. Log truncado (recuperación con checkpoint)

- **Provocar:**
  1. `docker compose stop nodo-3`
  2. `escrituras 450` (tarda un poco). Cada 200 operaciones se crea un checkpoint y el primario borra
     del log lo que ya quedó guardado ahí.
  3. `docker compose start nodo-3`
- **Esperado:** el primario ya no tiene en su log lo que le falta a nodo-3, así que nodo-3 descarga el
  checkpoint completo y luego el resto del log. `comparar` coincide.
- **Evidencia:** `docker compose logs nodo-3 | Select-String "checkpoint"`

## E12. Partición parcial

- **Provocar:** `red 2 bloquear 1` (nodo-2 deja de ver a nodo-1, pero nodo-3 sí lo ve). Espera 10 s.
- **Esperado:** nodo-2 cree que nodo-1 se cayó e intenta ser primario, pero nodo-3 lo rechaza porque
  todavía ve a nodo-1. nodo-1 sigue como único primario; el monitor nunca muestra "split brain".
- **Restaurar:** `red 2 desbloquear 1`
- **Evidencia:** `docker compose logs nodo-3 | Select-String "rechazada"`

## E13. Timeout de mayoría al vender

- **Preparar:** `vendedor1` publica y `ana1` le escribe. El vendedor deja abierta la publicación con
  ana1 elegida en "Comprador", listo para pulsar "Marcar vendido".
- **Provocar:** en PowerShell `red 2 retraso 2500; red 3 retraso 2500` y, **en cuanto termine** (tienes
  unos 3 segundos), pulsa "Marcar vendido".
- **Esperado:** la página dice "No pudimos confirmar el cambio; recarga la publicación en unos
  segundos": el primario la guardó, pero los ACK tardan más de 2 s. Si tardas más de 3 s, los nodos
  se dan por caídos y lo que sale es "Servicio temporalmente no disponible"; en ese caso limpia y
  vuelve a intentarlo.
- **Restaurar:** `red 2 limpiar; red 3 limpiar`. Luego el vendedor pulsa **Atrás** en el navegador y
  vuelve a enviar el mismo formulario (mismo id de solicitud).
- **Esperado al reintentar:** la publicación queda vendida a ana1 una sola vez (versión 2); el
  reintento no crea otra operación.

## E14. Calificación durante un failover

- **Preparar:** haz una venta de `vendedor1` a `ana1` (como en E9, sin detener nodos). `ana1` abre
  "Calificar al vendedor" y llena las estrellas. En PowerShell deja escrito, sin dar Enter,
  `docker compose kill nodo-1`.
- **Provocar:** `red 1 retraso 1000`; luego `ana1` pulsa "Enviar calificación" e inmediatamente das
  Enter al kill.
- **Esperado:** nodo-2 pasa a primario. ana1 vuelve con **Atrás** y reenvía el mismo formulario. Al
  final hay **exactamente una** calificación: si la primera alcanzó a confirmarse, el reintento la
  reconoce por su id; si se quedó solo en nodo-1, al volver nodo-1 se descarta.
- **Restaurar:** `docker compose start nodo-1` (al reiniciar, el retraso desaparece) y `comparar`.
- **Evidencia:** `docker compose logs nodo-1 | Select-String "DESCARTADA"` (solo si la primera no se
  confirmó).

## E15. Recorrido completo sin fallas

Por la página, como un usuario normal:

1. Registrar dos cuentas e iniciar sesión.
2. Foro: abrir un hilo con imagen, responder con una cita (`>texto`) y un enlace (`>>número`).
3. Tienda: publicar con fotos, buscar por texto y por categoría.
4. Desde la otra cuenta: "Enviar mensaje al vendedor" y platicar por el chat.
5. Vendedor: marcar pendiente, editar el precio y marcar vendido al interesado.
6. Comprador: calificar; revisar Mis compras y el perfil del vendedor.
7. Cambiar la contraseña, salir y volver a entrar.
8. Accesos prohibidos: abrir el chat de otra persona por URL (403) y entrar a /tienda sin sesión
   (manda al login).

Al final, `comparar` da lo mismo en los 3 nodos.

---

## Direcciones

- Aplicación: https://localhost:8443 (o https://forotec.test:8443 con el dominio local)
- Desde otra computadora de la red: https://IP-de-la-PC:8443 (la IP la muestra `iniciar.bat`; la red
  debe ser de tipo Privada, ver el manual)
- Monitor: http://localhost:8090
- Nodos: http://localhost:5001, 5002, 5003 (solo /salud responde sin firma)
