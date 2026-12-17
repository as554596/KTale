@echo off
cd /d "%~dp0"
echo ========================================
echo Starting Novel Translator Server...
echo ========================================
echo.
echo Backend is starting with Waitress WSGI (0.0.0.0:5000)...
python -m waitress --host=0.0.0.0 --port=5000 --threads=8 backend.wsgi:app
