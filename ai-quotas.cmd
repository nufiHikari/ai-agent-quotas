@echo off
setlocal
set "SCRIPT=%~dp0ai-quotas-cli.py"
set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist "%PY%" (
  "%PY%" "%SCRIPT%" %*
) else (
  py -3 "%SCRIPT%" %*
)
exit /b %ERRORLEVEL%
