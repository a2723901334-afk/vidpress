@echo off
chcp 65001>nul
title VidPress
cd /d "%~dp0"
if not exist "ffmpeg\bin\ffmpeg.exe" goto noff
set "PYW="
if exist "D:\Python\pythonw.exe" set "PYW=D:\Python\pythonw.exe"
if not defined PYW if exist "C:\Python314\pythonw.exe" set "PYW=C:\Python314\pythonw.exe"
if not defined PYW if exist "C:\Python313\pythonw.exe" set "PYW=C:\Python313\pythonw.exe"
if not defined PYW for /f "delims=" %%I in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%I"
if not defined PYW for /f "delims=" %%I in ('where python 2^>nul') do if not defined PYW set "PYW=%%I"
if not defined PYW goto nopy
start "" "%PYW%" "%~dp0app.py"
timeout /t 2 /nobreak >nul
set "BR="
if exist "%ProgramFiles%\Mozilla Firefox\firefox.exe" set "BR=%ProgramFiles%\Mozilla Firefox\firefox.exe"
if not defined BR if exist "%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe" set "BR=%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe"
if not defined BR if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "BR=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined BR if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" set "BR=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not defined BR if exist "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" set "BR=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
if defined BR (start "" "%BR%" "http://127.0.0.1:8787/") else (start "" "http://127.0.0.1:8787/")
exit /b 0
:noff
echo.
echo [!] 缺少 ffmpeg\bin\ffmpeg.exe ，请把 ffmpeg 解压到本目录下的 ffmpeg 文件夹
pause
exit /b 1
:nopy
echo.
echo [!] 没有找到 Python 3，请先安装，或把 pythonw.exe 放进本文件夹
pause
exit /b 1