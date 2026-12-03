@echo off
setlocal
cd /d "%~dp0"

echo === ProyFin: arranque ===

where docker >nul 2>&1
if errorlevel 1 (
    echo [ERROR] No se encontro "docker". Instala Docker Desktop.
    goto :fin
)

docker info >nul 2>&1
if errorlevel 1 (
    echo Docker no esta corriendo. Intentando abrir Docker Desktop...
    if exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" (
        start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
    )
    echo Esperando a que Docker responda...
    for /l %%i in (1,1,60) do (
        docker info >nul 2>&1 && goto :docker_listo
        timeout /t 2 /nobreak >nul
    )
    echo [ERROR] Docker no respondio en 2 minutos.
    goto :fin
)
:docker_listo

if not exist ".env" (
    echo [ERROR] Falta el archivo .env. Copia .env.ejemplo a .env y llena las claves ^(ver README^).
    goto :fin
)

findstr /c:"=CAMBIAR" ".env" >nul && (
    echo [ERROR] .env aun tiene valores CAMBIAR. Genera cada clave ^(ver README^).
    goto :fin
)

set "DOMINIO=localhost"
set "PUERTO_HTTPS=8443"
for /f "usebackq tokens=1,* delims==" %%a in (".env") do (
    if /i "%%a"=="DOMINIO" set "DOMINIO=%%b"
    if /i "%%a"=="PUERTO_HTTPS" set "PUERTO_HTTPS=%%b"
)
rem Sin la entrada en hosts el navegador no resuelve el dominio local; localhost sigue sirviendo.
if /i not "%DOMINIO%"=="localhost" findstr /i /c:"%DOMINIO%" "%SystemRoot%\System32\drivers\etc\hosts" >nul || (
    echo [AVISO] %DOMINIO% no esta en el archivo hosts. Agrega "127.0.0.1  %DOMINIO%" como administrador ^(ver README^); se abrira localhost.
    set "DOMINIO=localhost"
)

echo Construyendo y levantando contenedores...
docker compose up -d --build
if errorlevel 1 (
    echo [ERROR] docker compose fallo.
    goto :fin
)

echo.
docker compose ps
echo.
echo Aplicacion:  https://%DOMINIO%:%PUERTO_HTTPS%
echo Monitor:     http://localhost:8090
rem Direccion para otras computadoras de la misma red (la IP del adaptador con puerta de enlace).
set "IPRED="
for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "(Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway } | Select-Object -First 1).IPv4Address.IPAddress"`) do set "IPRED=%%i"
if defined IPRED echo En la red:   https://%IPRED%:%PUERTO_HTTPS%   (desde otras computadoras; ver manual.txt)
echo Para detener: docker compose down
start "" "https://%DOMINIO%:%PUERTO_HTTPS%"

:fin
echo.
pause
endlocal
