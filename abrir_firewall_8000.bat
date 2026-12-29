@echo off
echo Abriendo puertos TCP 8000, 5001 y 5002 en el Firewall de Windows para el Servidor Central...
netsh advfirewall firewall delete rule name="Servidor Ajedrez Robotico 8000" >nul 2>&1
netsh advfirewall firewall delete rule name="Servidor Ajedrez Robotico Puertos" >nul 2>&1
netsh advfirewall firewall add rule name="Servidor Ajedrez Robotico 8000" dir=in action=allow protocol=TCP localport=8000,5001,5002
echo.
if %errorlevel%==0 (
    echo [OK] Puertos 8000 (Web/WS/REST), 5001 (Vision Blancas TCP) y 5002 (Vision Negras TCP) abiertos.
) else (
    echo [ERROR] Haz clic derecho en este archivo y elige "Ejecutar como administrador".
)
pause
