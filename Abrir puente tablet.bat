@echo off
title Puente tablet - Oficina de causas
cd /d "%~dp0"
echo Enviando la oficina a la tablet... (deja esta ventana abierta; cierrala para detener el envio)
python -m gestion_causas.phonebox_puente
echo.
echo El puente se detuvo. Si fue por un error, copialo antes de cerrar.
pause
