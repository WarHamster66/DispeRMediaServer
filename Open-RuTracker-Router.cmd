@echo off
rem Use this launcher when the home router already handles network routing.
if /i "%~1"=="--check" (
    call "%~dp0Open-RuTracker.cmd" --router --check
) else (
    call "%~dp0Open-RuTracker.cmd" --router
)
