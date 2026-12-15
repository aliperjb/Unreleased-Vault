@echo off
rem Normally just double-click "SoundCloud Vault.pyw" (or the desktop shortcut).
rem This version shows a console with all messages, useful if something goes wrong.
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py) || (set PY=python)
%PY% -m pip install -U --timeout 180 --retries 10 --disable-pip-version-check yt-dlp
%PY% -c "import imageio_ffmpeg" 2>nul || %PY% -m pip install --timeout 180 --retries 10 imageio-ffmpeg
%PY% -c "import numpy" 2>nul || %PY% -m pip install --timeout 180 --retries 10 numpy
%PY% app.py
pause
