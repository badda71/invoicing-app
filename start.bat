@echo off
rem Starts the invoicing app. On first start it creates a private Python environment and installs the packages.
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto run

echo Erste Einrichtung - das dauert ein, zwei Minuten ...
where py >nul 2>nul
if %errorlevel%==0 (py -3 -m venv .venv) else (python -m venv .venv)
if not exist ".venv\Scripts\python.exe" goto nopython
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
if errorlevel 1 goto pipfail

:run
rem looks for a newer version on GitHub (silently skipped without internet); set RECHNUNGEN_NO_UPDATE=1 to switch it off
".venv\Scripts\python.exe" update.py
".venv\Scripts\python.exe" run.py
pause
exit /b 0

:nopython
echo Python wurde nicht gefunden. Bitte Python 3.9 oder neuer von https://www.python.org installieren
echo und dabei "Add python.exe to PATH" ankreuzen.
pause
exit /b 1

:pipfail
echo Die Installation der Pakete ist fehlgeschlagen. Ist der Computer mit dem Internet verbunden?
rmdir /s /q .venv
pause
exit /b 1
