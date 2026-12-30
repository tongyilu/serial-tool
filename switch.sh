#!/usr/bin/env bash
# 启动串口切换器: 在 Windows 和 WSL 之间手动切换 USB 串口
win_dir=""
if command -v powershell.exe >/dev/null && command -v wslpath >/dev/null; then
    localapp=$(powershell.exe -NoProfile -Command '[Console]::OutputEncoding=[Text.Encoding]::UTF8; [Console]::Write($env:LOCALAPPDATA)' 2>/dev/null)
    [[ -n "$localapp" ]] && win_dir="$(wslpath -u "$localapp")/SerialTool"
fi
if [[ -x "$win_dir/python/Scripts/pythonw.exe" && -f "$win_dir/serial_switch.py" ]]; then
    if [[ "$1" != --legacy ]]; then
        exec "$(dirname "$(readlink -f "$0")")/run.sh" "$@"
    fi
    shift
    exec "$win_dir/python/Scripts/pythonw.exe" -E -B -X utf8 "$(wslpath -w "$win_dir/serial_switch.py")" "$@"
fi
export DISPLAY="${DISPLAY:-:0}"
exec python3 "$(dirname "$(readlink -f "$0")")/serial_switch.py" "$@"
