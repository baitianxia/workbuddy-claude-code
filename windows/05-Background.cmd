@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title WorkBuddy - Claude Code / Windows
set "WB_ACTION=background"
set "WB_ENTRY=%~dp0app\install.py"
set "NoDefaultCurrentDirectoryInExePath=1"
cd /d "%SystemRoot%\System32" || exit /b 1
if not exist "%WB_ENTRY%" (
  echo Extract the whole ZIP before running this file.
  goto failure
)
call :detect
if defined WB_PY goto launch
if not "%WB_ACTION%"=="setup" goto missing
where.exe winget.exe >nul 2>nul || goto missing
echo Python 3.12+ x64 is required. Install Python 3.13 via WinGet?
choice /C YN /N /M "Install Python [Y/N] "
if not "%ERRORLEVEL%"=="1" goto missing
winget.exe install --id Python.Python.3.13 --exact --source winget --scope user
call :detect
if not defined WB_PY goto missing
:launch
"%WB_PY%" %WB_OPT% -I -B -X utf8 "%WB_ENTRY%" %WB_ACTION%
if errorlevel 1 goto failure
if "%WB_ACTION%"=="check" pause
if "%WB_ACTION%"=="rollback" pause
exit /b 0
:detect
set "WB_PY="
set "WB_OPT="
for %%V in (313 314 312) do (
  if not defined WB_PY if exist "%LocalAppData%\Programs\Python\Python%%V\python.exe" call :try "%LocalAppData%\Programs\Python\Python%%V\python.exe"
  if not defined WB_PY if exist "%ProgramFiles%\Python%%V\python.exe" call :try "%ProgramFiles%\Python%%V\python.exe"
)
if not defined WB_PY call :try "py.exe" -3
if not defined WB_PY call :try "python.exe"
exit /b 0
:try
"%~1" %2 -I -B -c "import sys,struct,tkinter;sys.exit(0 if sys.version_info >= (3,12) and struct.calcsize('P')==8 else 1)" >nul 2>nul
if errorlevel 1 exit /b 1
set "WB_PY=%~1"
set "WB_OPT=%2"
exit /b 0
:missing
echo Install 64-bit Python 3.13 with Tcl/Tk from https://www.python.org/downloads/windows/
echo Then reopen 01-Setup.cmd. Do not run as Administrator.
:failure
pause
exit /b 1
