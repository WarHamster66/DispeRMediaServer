@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Uses the same trusted OpenSSH host alias as Open-RuTracker.ps1.
set "run=exec"
if /i "%~1"=="--router" (
    rem Affect only this interactive window. Leave the bot and its .env unchanged.
    set "run=exec env PROXY_URL="
    echo Using the server's system network for this window.
    shift
)
set "remoteHome="
for /f "delims=" %%H in ('ssh -T -o "StrictHostKeyChecking=yes" -o "ConnectTimeout=8" mediasrv pwd') do set "remoteHome=%%H"
if not defined remoteHome goto failed
setlocal EnableDelayedExpansion
set remoteHome | findstr.exe /r /x /c:"remoteHome=/[a-zA-Z0-9_./-]*" >nul
if errorlevel 1 goto failed
if /i "%~1"=="--check" exit /b 0
echo Open the address printed below. Enter the temporary password only in the viewer.
echo Send /rtbrowser and a title to your own bot. Leave this window open. Ctrl+C to stop.
ssh -tt -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L "127.0.0.1:8789:!remoteHome!/.local/state/dispermedia/rt/view.sock" mediasrv "cd ~/DispeRMediaServer && !run! venv/bin/python -B -m services.rt_window"
if not errorlevel 1 exit /b 0
:failed
echo Cannot open viewer. Check your mediasrv SSH alias and close any previous session.
if /i not "%~1"=="--check" pause
exit /b 1
