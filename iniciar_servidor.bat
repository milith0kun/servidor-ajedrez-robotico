@echo off
cd /d "%~dp0"
echo ============================================================
echo   Servidor Central de Ajedrez Robotico (4 Nodos)
echo   Dashboard / API : http://192.168.0.191:8000
echo   Docs Swagger    : http://192.168.0.191:8000/docs
echo   TCP entrega_v2  : Blancas :5001 | Negras :5002
echo ============================================================
python -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
