# ForoTec — foro, tienda y chat distribuidos

Sistema distribuido con 3 nodos de datos SQLite replicados (primario por prioridad, mayoría = 2),
un servicio de autenticación, 2 réplicas de la aplicación Flask y un gateway Nginx con HTTPS.

Esta carpeta contiene el sistema funcional. Para correrlo en otra computadora o entrar desde otra
computadora de la red, ver [MANUAL.txt](MANUAL.txt); los mismos comandos en texto plano están en
[COMANDOS_DOCKER.txt](COMANDOS_DOCKER.txt). También se puede abrir en **GitHub Codespaces** (botón
"Code" > "Codespaces"): `.devcontainer/` instala Docker, genera un `.env` propio y levanta todo, y la
página queda en una dirección `https://…app.github.dev` con certificado válido. Los 16 escenarios de falla (E0 a E15) se reproducen a mano
con Docker, la herramienta `fallas/` (retraso, pérdida y bloqueos de red) y la página: ver
[COMANDOS_DOCKER.md](COMANDOS_DOCKER.md#escenarios-de-falla). La explicación del proyecto archivo por
archivo está en `docs/`. Las pruebas unitarias y la simulación automática de fallas están archivadas
en `ProyFin_archivos_no_funcionales.zip`, en la carpeta superior.

## Requisitos

- Docker Desktop (Docker Compose v2)
- Python 3 en el host, solo para generar las claves de `.env`, o `iniciar.bat` en Windows

## Configuración

```
cp .env.ejemplo .env
```

Edita `.env` y reemplaza cada valor. El archivo `.env` está fuera de git; nunca lo subas.

```
# CLAVE_HMAC, CLAVE_JWT (y opcionalmente CLAVE_SESION):
python -c "import secrets; print(secrets.token_hex(32))"

# CLAVE_CHAT (clave Fernet):
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

`ADMIN_CONTRASENA` es la contraseña que tendrá el usuario `admin`; elige una de al menos 8 caracteres
con letras y números.

## Arranque

En Windows, `iniciar.bat` revisa Docker y `.env`, levanta todo y abre el navegador. A mano:

```
docker compose up -d --build
docker compose down        # detener (conserva los volúmenes de datos y de imágenes)
```

Volúmenes: `datos-1`, `datos-2` y `datos-3` (una base SQLite por nodo) e `imagenes` (las fotos y
miniaturas WebP de foro y tienda, compartido por `app-1` y `app-2` y servido por el gateway). El volumen
`imagenes` queda fuera de los nodos: no se replica. **`docker compose down -v` borra también las
imágenes**; los posts y artículos
sobreviven en los nodos pero sus imágenes darían 404.

Para simular un servidor más (4 nodos de datos, mayoría = 3):
`docker compose -f docker-compose.yml -f docker-compose.4nodos.yml up -d --build`. Ver
[COMANDOS_DOCKER.md](COMANDOS_DOCKER.md#agregar-un-servidor-más-4-nodos).

Para los escenarios con fallas de red, construye una vez la herramienta: `docker build -t forotec-red fallas`.

## URLs

| URL | Qué es |
|---|---|
| https://forotec.test:8443 | Aplicación con el dominio local (requiere `hosts` y el certificado de mkcert, ver [Dominio](#dominio)) |
| https://localhost:8443 | Aplicación (sin certificado de mkcert, el autofirmado hace que el navegador pida confirmar la excepción) |
| https://IP-de-la-PC:8443 | Aplicación desde otras computadoras de la misma red (`iniciar.bat` muestra la IP). Windows solo deja entrar a Docker en redes de perfil **Privado** |
| http://localhost:8080 | Redirige (301) a https://localhost:8443 (o a `DOMINIO`) |
| http://localhost:5001, 5002, 5003 | Nodos de datos (firmados con HMAC; solo desde este host) |
| http://localhost:8090 | Monitor de estado (solo desde este host) |

## Dominio

El gateway toma el dominio y los puertos de `.env` (todos opcionales):

```
DOMINIO=forotec.test     # por defecto localhost
PUERTO_HTTPS=8443        # 443 con un dominio público
PUERTO_HTTP=8080         # 80 con un dominio público
```

Tras cambiarlos: `docker compose up -d gateway`. Al arrancar, el gateway usa `gateway/tls/cert.pem` y
`gateway/tls/llave.pem` si existen (mkcert, Let's Encrypt; fuera de git) y, si no, genera un
certificado autofirmado para `DOMINIO` y `localhost`. `localhost` sigue funcionando con cualquier
dominio.

- **Dominio local** (presentación), una sola vez por máquina:
  1. Instala mkcert: `winget install FiloSottile.mkcert` (abre una terminal nueva para que quede en el PATH).
  2. Crea e instala la CA local: `mkcert -install` (Windows pide confirmar con "Sí").
  3. Genera el certificado dentro de `gateway/tls/`:
     `mkcert -cert-file cert.pem -key-file llave.pem forotec.test localhost 127.0.0.1` (vale ~2 años).
  4. En una PowerShell **como administrador** agrega el dominio a `hosts`:
     `Add-Content C:\Windows\System32\drivers\etc\hosts "`r`n127.0.0.1  forotec.test"; ipconfig /flushdns`
  5. `DOMINIO=forotec.test` en `.env` y `docker compose up -d gateway`. En sus logs debe aparecer
     `usando el certificado de gateway/tls/ para forotec.test`.
  6. Cierra y vuelve a abrir el navegador y entra a https://forotec.test:8443: candado, sin advertencia.

  La CA solo existe en la máquina donde corriste `mkcert -install`: en otra computadora el navegador sí
  avisará. Firefox usa su propio almacén y puede seguir avisando. Con `curl` en Windows agrega
  `--ssl-no-revoke` (los certificados de mkcert no tienen lista de revocación); los navegadores no lo
  necesitan.
- **Dominio público**: registro DNS `A` hacia la IP del servidor, `PUERTO_HTTPS=443`,
  `PUERTO_HTTP=80` y el certificado de Let's Encrypt en `gateway/tls/`. Los nodos y el monitor solo
  escuchan en `127.0.0.1`; el único puerto expuesto es el del gateway.

## Usuario administrador

Usuario `admin`, con la contraseña definida en `ADMIN_CONTRASENA`. Los demás usuarios se crean en
`/registro`. En el perfil de cualquier usuario (`/perfil/<nombre>`), `admin` le cambia el rol
(`usuario`, `moderador`, `admin`) y un moderador o `admin` borra calificaciones abusivas. Cada usuario
cambia su contraseña en `/cuenta/contrasena` (enlace en su propio perfil).

## Red de los nodos

Los nodos tienen IP fija en `datos` (`172.30.20.0/24`) y en `replicacion` (`172.30.30.0/24`), y sus
nombres (`nodo-N`, `rep-nodo-N`) van en `/etc/hosts`: con un contenedor detenido, el DNS de Docker
tarda ~3 s en responder que no existe, más que los timeouts de 0.5 s de los heartbeats.
