@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\.ready" (
  echo Первый запуск: устанавливаю зависимости...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  ".venv\Scripts\python" -m pip install -q -r requirements.txt || (echo Ошибка установки & pause & exit /b 1)
  echo ok> ".venv\.ready"
)
".venv\Scripts\python" cli.py %*
