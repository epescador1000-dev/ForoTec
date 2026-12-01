#!/bin/bash
# Se corre una sola vez, al crear el Codespace: genera un .env con claves nuevas.
# Si el .env ya existe no lo toca (así no se pierden los datos cifrados del chat).
#
# Contraseña del admin: si existe el secreto de Codespaces ADMIN_CONTRASENA (GitHub > Settings >
# Codespaces > Secrets) se usa esa; si no, la de práctica (TecPuebla2026). Las demás claves siempre
# son aleatorias porque nadie las escribe.
set -e
cd "$(dirname "$0")/.."

if [ -f .env ]; then
    echo "ForoTec: el .env ya existe, no se cambia."
    exit 0
fi

python3 - <<'EOF'
import base64, os, re, secrets

PRACTICA = "TecPuebla2026"   # larga y fácil de teclear; para algo real, usa el secreto

def segura(texto):
    # 12 a 72 caracteres, con letras y números (auth pide 8; aquí más, por si el puerto es público)
    return (12 <= len(texto) <= 72 and len(texto.encode()) <= 72
            and re.search(r"[A-Za-z]", texto) and re.search(r"\d", texto))

elegida = os.environ.get("ADMIN_CONTRASENA", "").strip()
if elegida and segura(elegida):
    contrasena, origen = elegida, "la del secreto ADMIN_CONTRASENA"
else:
    if elegida:
        print("ForoTec: el secreto ADMIN_CONTRASENA no es seguro (12 a 72 caracteres, con letras y",
              "números); se usa la de práctica.")
    contrasena, origen = PRACTICA, "practica"

clave_chat = base64.urlsafe_b64encode(os.urandom(32)).decode()   # formato de clave Fernet

with open(".env", "w", encoding="utf-8") as f:
    f.write(f"""# Generado por .devcontainer/preparar.sh al crear el Codespace.
CLAVE_HMAC={secrets.token_hex(32)}
CLAVE_JWT={secrets.token_hex(32)}
CLAVE_CHAT={clave_chat}
ADMIN_CONTRASENA={contrasena}
CLAVE_SESION={secrets.token_hex(32)}
DOMINIO=localhost
PUERTO_HTTPS=8443
PUERTO_HTTP=8080
""")
if origen == "practica":
    print("ForoTec: .env creado. Usuario admin, contraseña de práctica:", contrasena)
else:
    print("ForoTec: .env creado. El usuario admin usa", origen + ".")
EOF
