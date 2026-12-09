@echo off
title Oficina - Gestion de causas
cd /d "%~dp0"
echo Iniciando la oficina... (cierra esta ventana para detenerla)
python -m gestion_causas.oficina_servidor
echo.
echo La oficina se detuvo. Si fue por un error, copialo antes de cerrar.
pause
