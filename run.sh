#!/usr/bin/env bash
# 默认进入 Windows / WSL 统一窗口
# 用法: ./run.sh [--port /dev/ttyUSB0] [--baud 115200] [--open] [--send "ls"]
win_dir=""
if command -v powershell.exe >/dev/null && command -v wslpath >/dev/null; then
    localapp=$(powershell.exe -NoProfile -Command '[Console]::OutputEncoding=[Text.Encoding]::UTF8; [Console]::Write($env:LOCALAPPDATA)' 2>/dev/null)
    [[ -n "$localapp" ]] && win_dir="$(wslpath -u "$localapp")/SerialTool"
fi
if [[ "$1" == --wsl-gui ]]; then
    shift
elif [[ -x "$win_dir/python/Scripts/pythonw.exe" && -f "$win_dir/serial_gui.py" ]]; then
    exec "$win_dir/python/Scripts/pythonw.exe" -E -B -X utf8 "$(wslpath -w "$win_dir/serial_gui.py")" "$@"
fi
export DISPLAY="${DISPLAY:-:0}"
exec python3 "$(dirname "$(readlink -f "$0")")/serial_gui.py" "$@"
