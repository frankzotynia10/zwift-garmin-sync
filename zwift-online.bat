@echo off
taskkill /F /IM ZwiftLauncher.exe >nul 2>&1
taskkill /F /IM ZwiftApp.exe >nul 2>&1
copy /Y C:\ZwiftHosts\hosts.online C:\Windows\System32\drivers\etc\hosts
ipconfig /flushdns
echo Switched to ONLINE (real Zwift)