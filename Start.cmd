@echo off
setlocal
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
call :findpython
if defined BUNNY_PY goto run
where winget >nul 2>nul || goto manual
choice /C YN /M "Install Python 3.12 using WinGet? تثبيت بايثون؟"
if errorlevel 2 exit /b 1
winget install --id Python.Python.3.12 --exact --source winget --scope user
call :findpython
if not defined BUNNY_PY goto manual
:run
"%BUNNY_PY%" bootstrap.py %*
if errorlevel 1 goto failed
exit /b 0

:findpython
set "BUNNY_PY="
for %%P in (".venv\Scripts\python.exe" "%LocalAppData%\Programs\Python\Python312\python.exe" "%ProgramFiles%\Python312\python.exe") do if exist "%%~P" call :probe "%%~fP"
if defined BUNNY_PY exit /b 0
for /f "delims=" %%P in ('where python.exe 2^>nul ^| findstr /V /I "WindowsApps"') do call :probe "%%P"
if defined BUNNY_PY exit /b 0
for %%V in (3.12 3.13 3.14 3.15 3.11) do for /f "delims=" %%P in ('py -%%V -c "import sys; print(sys.executable)" 2^>nul') do call :probe "%%P"
exit /b 0

:probe
if defined BUNNY_PY exit /b 0
"%~1" -c "import sys,venv,ensurepip,sqlite3; sys.exit(not ((3,11)<=sys.version_info[:2]<=(3,15) and hasattr(sqlite3.Connection,'serialize')))" >nul 2>nul
if not errorlevel 1 set "BUNNY_PY=%~1"
exit /b 0

:manual
echo Install Python 3.12 from https://www.python.org/downloads/windows/ then reopen Start.cmd.
:failed
echo Bunny stopped. Check the message above. / توقف التشغيل. راجع الرسالة أعلاه.
if not defined CI pause
exit /b 1
