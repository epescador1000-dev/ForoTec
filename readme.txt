FORO TEC - FORO, TIENDA Y CHAT DISTRIBUIDOS
===========================================

Sistema distribuido con 3 nodos de datos SQLite replicados (primario por
prioridad, mayoria = 2), un servicio de autenticacion, 2 replicas de la
aplicacion Flask y un gateway nginx con HTTPS. Todo corre en Docker.

Archivos de ayuda:
    manual.txt            como correrlo en una computadora, desde la red
                          local y en GitHub Codespaces; como modificar
                          el codigo y la base de datos
    comandos_docker.txt   comandos de Docker y los 16 escenarios de falla
                          (E0 a E15), en Windows y en Codespaces

La simulacion automatica de fallas, el manual tecnico (PDF) y las
evidencias estan en ProyFin_archivos_no_funcionales.zip, en la carpeta
superior.


FORMAS DE USARLO
----------------
1. En una computadora con Windows y Docker Desktop: iniciar.bat
   (ver manual.txt, pasos 1 a 4).
2. Desde otras computadoras o celulares de la misma red: con la IP que
   muestra iniciar.bat (ver manual.txt, "Desde otra computadora de la red").
3. En GitHub Codespaces, sin instalar nada y sin aviso de certificado
   (ver abajo y manual.txt).


EN GITHUB
---------
El repositorio es privado: solo lo ven las cuentas agregadas en
Settings > Collaborators.

Abrirlo en Codespaces:
    Boton verde "Code" > pestana "Codespaces" > "Create codespace on main".
    La carpeta .devcontainer instala Docker, genera un .env propio y
    levanta los 8 contenedores. Tarda unos 5 minutos la primera vez.
    En la pestana PUERTOS: 8443 es la pagina y 8090 el monitor.
    Usuario admin: admin / TecPuebla2026 (o la del secreto de Codespaces
    ADMIN_CONTRASENA, si se creo antes).

Aplicar un cambio de codigo en el Codespace (los datos se conservan):
    En tu computadora: commit y push. En la terminal del Codespace:
        git pull
        docker compose up -d --build
    Los datos NO estan en GitHub, viven en el Codespace. Para pasarlos
    a otro Codespace: bash respaldo.sh guardar / restaurar (ver
    manual.txt, "Cambiar el codigo sin perder los datos").

Hacer publica la pagina (para que entre gente sin cuenta de GitHub):
    En el Codespace, pestana PUERTOS > clic derecho en el 8443 >
    Visibilidad del puerto > Public. Al terminar, regresalo a Private.

Hacer publico el repositorio (el codigo):
    Settings > General > hasta abajo, "Danger Zone" > Change visibility >
    Make public. Antes de hacerlo, cambia la contrasena de practica del
    admin (ver manual.txt): al ser publico, cualquiera puede leerla.

Los escenarios de falla en Codespaces estan en comandos_docker.txt,
seccion "EN GITHUB CODESPACES".


CONFIGURACION (.env)
--------------------
Copia .env.ejemplo a .env y cambia cada CAMBIAR. El .env esta fuera de
git; nunca lo subas.

    CLAVE_HMAC, CLAVE_JWT y CLAVE_SESION:
        python -c "import secrets; print(secrets.token_hex(32))"
    CLAVE_CHAT (clave Fernet):
        python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    ADMIN_CONTRASENA: contrasena del usuario admin (minimo 8, con letras
        y numeros; mejor 12 o mas).

En Codespaces el .env se genera solo.


ARRANQUE A MANO
---------------
    docker compose up -d --build     levantar
    docker compose down              detener (conserva datos e imagenes)
    docker compose down -v           detener y BORRAR datos e imagenes

Volumenes: datos-1, datos-2 y datos-3 (una base SQLite por nodo) e
imagenes (fotos del foro y la tienda, compartido por app-1, app-2 y el
gateway). El volumen de imagenes no se replica.

Con 4 nodos (mayoria = 3):
    docker compose -f docker-compose.yml -f docker-compose.4nodos.yml up -d --build

Herramienta para los escenarios con fallas de red (una sola vez):
    docker build -t forotec-red fallas


DIRECCIONES
-----------
https://localhost:8443        la aplicacion
https://IP-DE-LA-PC:8443      desde otras computadoras de la red (Windows
                              solo deja entrar a Docker en redes Privadas)
http://localhost:8080         redirige a https://localhost:8443
https://forotec.test:8443     con el dominio local (ver "Dominio")
http://localhost:8090         monitor (solo desde esta computadora)
http://localhost:5001-5003    nodos de datos (solo desde esta computadora)


DOMINIO Y CERTIFICADO
---------------------
En .env (todos opcionales):
    DOMINIO=forotec.test       por defecto localhost
    PUERTO_HTTPS=8443          443 con un dominio publico
    PUERTO_HTTP=8080           80 con un dominio publico
Despues de cambiarlos: docker compose up -d gateway

El gateway usa gateway/tls/cert.pem y gateway/tls/llave.pem si existen;
si no, genera un certificado autofirmado para DOMINIO y localhost.

Para no tener aviso de certificado en esta computadora (mkcert):
    1. winget install FiloSottile.mkcert   (abre otra terminal despues)
    2. mkcert -install
    3. dentro de gateway/tls:
       mkcert -cert-file cert.pem -key-file llave.pem forotec.test localhost 127.0.0.1 IP-DE-LA-PC
    4. PowerShell como administrador:
       Add-Content C:\Windows\System32\drivers\etc\hosts "`r`n127.0.0.1  forotec.test"; ipconfig /flushdns
    5. DOMINIO=forotec.test en .env y docker compose up -d gateway
Otros dispositivos de la red tienen que instalar el certificado raiz de
mkcert (ver manual.txt) o usar Codespaces.


USUARIOS
--------
admin, con la contrasena de ADMIN_CONTRASENA. Los demas se registran en
/registro. En el perfil de un usuario, el admin le cambia el rol
(usuario, moderador o admin) y un moderador o el admin borra
calificaciones. Cada usuario cambia su contrasena desde su perfil.


RED DE LOS NODOS
----------------
Los nodos tienen IP fija en la red datos (172.30.20.0/24) y en la red
replicacion (172.30.30.0/24), y sus nombres van en /etc/hosts: con un
contenedor detenido, el DNS de Docker tarda unos 3 segundos en contestar,
mas que el timeout de 0.5 s de los heartbeats.
