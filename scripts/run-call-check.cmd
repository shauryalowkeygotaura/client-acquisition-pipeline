@echo off
rem Launched by Task Scheduler (AfterHoursCallCheck) at 20:30 IST daily.
rem Finds the paired phone over Wi-Fi, plans 5 calls in 20:40-22:10, auto-dials.
cd /d "%~dp0.."
set "PATH=%PATH%;C:\phone-flash\platform-tools"
set "PYTHONIOENCODING=utf-8"
"C:\Users\shaur\.local\bin\doppler.exe" run --project client-acquisition-pipeline --config dev -- "C:\Users\shaur\AppData\Local\Programs\Python\Python313\python.exe" -u scripts\after_hours_check.py nightly >> "C:\Users\shaur\OneDrive\Desktop\Vault\Logs\after-hours-calls.log" 2>&1
