' douyin-watchdog-hidden.vbs - launch douyin-watchdog.ps1 with zero console
' window (wscript has no console; pwsh -WindowStyle Hidden alone still
' flashes a console at process-start, 2026-12-14 lesson re-learned 12-23).
Set sh = CreateObject("WScript.Shell")
sh.Run "pwsh.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""D:\code\myweb\douyin\scripts\douyin-watchdog.ps1""", 0, False
