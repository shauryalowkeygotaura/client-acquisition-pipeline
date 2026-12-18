@echo off
rem Launched by Task Scheduler (AfterHoursCallCheck) at 14:00 IST daily.
rem Finds the paired phone over Wi-Fi, waits for the phone, calls the 5 best held leads in 14:05-15:55.
cd /d "%~dp0.."
set "PATH=%PATH%;C:\phone-flash\platform-tools"
set "PYTHONIOENCODING=utf-8"
"C:\Users\shaur\.local\bin\doppler.exe" run --project client-acquisition-pipeline --config dev -- "C:\Users\shaur\AppData\Local\Programs\Python\Python313\python.exe" -u scripts\after_hours_check.py daily >> "C:\Users\shaur\OneDrive\Desktop\Vault\Logs\after-hours-calls.log" 2>&1
