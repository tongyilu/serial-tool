$ErrorActionPreference = 'Stop'
$dest = Join-Path $env:LOCALAPPDATA 'SerialTool'
[void][IO.Directory]::CreateDirectory($dest)
$venv = Join-Path $dest 'python'
if ((Test-Path $venv) -and !(Test-Path "$venv\pyvenv.cfg")) {
    throw 'An existing non-venv installation was found. Back it up and move it before installing.'
}
python -m venv $venv
if ($LASTEXITCODE) { throw 'Python venv failed' }
& "$venv\Scripts\python.exe" -m pip install -r "$PSScriptRoot\requirements.txt"
if ($LASTEXITCODE) { throw 'pyserial installation failed' }
foreach ($item in 'serial_ai.py','serial_share.py','serial_gui.py','serial_switch.py','cat1_trace.py','serial_wsl.py','serial_forward.py','serial-ai.cmd','manual-switch.ps1') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $item) -Destination $dest -Force
}
Write-Host "Installed in $dest"
