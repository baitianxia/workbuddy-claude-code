@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title WorkBuddy - Claude Code / Windows
set "WB_ENTRY=%~dp0app\uninstall.py"
set "NoDefaultCurrentDirectoryInExePath=1"
cd /d "%SystemRoot%\System32" || exit /b 1
if not exist "%WB_ENTRY%" (
  echo Extract the whole ZIP before running this file.
  goto failure
)
call :detect
if not defined WB_PY goto missing
rem End the batch context before Python may remove this launcher.
rem Keep cmd.exe out of the installation directory during cleanup.
(goto) 2>nul & cd /d "%SystemRoot%\System32" && "%WB_PY%" %WB_OPT% -I -B -X utf8 "%WB_ENTRY%"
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
"%~1" %2 -I -B -c "import sys,struct;sys.exit(0 if sys.version_info >= (3,12) and struct.calcsize('P')==8 else 1)" >nul 2>nul
if errorlevel 1 exit /b 1
set "WB_PY=%~1"
set "WB_OPT=%2"
exit /b 0
:missing
echo Install 64-bit Python 3.13 from https://www.python.org/downloads/windows/
echo Then reopen 06-Uninstall.cmd. Do not run as Administrator.
:failure
pause
exit /b 1
