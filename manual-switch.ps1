param(
    [Parameter(Mandatory)][ValidateSet('wsl','windows')][string]$Target,
    [Parameter(Mandatory)][string]$EncodedDeviceId,
    [Parameter(Mandatory)][ValidatePattern('^\d+-\d+(\.\d+)*$')][string]$ExpectedBusId,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{32}$')][string]$RequestId
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$exe = 'C:\Program Files\usbipd-win\usbipd.exe'
$deviceId = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($EncodedDeviceId))
if ($deviceId -notmatch '^USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}\\[^\\]+$') {
    throw 'Expected a USB device instance ID'
}

function Get-Device([int]$WaitSeconds = 0) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do {
        $json = & $exe state
        if ($LASTEXITCODE -ne 0) { throw 'usbipd state failed' }
        $devices = ($json | Out-String | ConvertFrom-Json).Devices
        $found = @($devices | Where-Object { $_.InstanceId -ieq $deviceId -and $_.BusId })
        if ($found.Count -eq 1 -and $found[0].BusId -eq $ExpectedBusId) { return $found[0] }
        if ($found.Count -gt 0 -or $timer.Elapsed.TotalSeconds -ge $WaitSeconds) { break }
        Start-Sleep -Milliseconds 250
    } while ($true)
    throw 'Selected USB device was removed or moved. Refresh and select the port again.'
}

function Run-Usbipd([string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { throw "usbipd $($arguments -join ' ') failed (exit $LASTEXITCODE)" }
}

Start-Transcript -Path (Join-Path $PSScriptRoot "manual-switch-$RequestId.log") -Force | Out-Null
$boundHere = $false
try {
    $d = Get-Device
    if ($Target -eq 'wsl') {
        if (-not $d.PersistedGuid -and -not $d.IsForced) {
            Run-Usbipd @('bind','--busid',$ExpectedBusId)
            $boundHere = $true
        }
        $d = Get-Device 5
        if (-not $d.ClientIPAddress) { Run-Usbipd @('attach','--wsl','--busid',$ExpectedBusId) }
        $d = Get-Device 5
        if (-not $d.ClientIPAddress) { throw 'Device is not attached after operation' }
    } else {
        if ($d.ClientIPAddress) { Run-Usbipd @('detach','--busid',$ExpectedBusId) }
        if ($d.PersistedGuid) {
            # The device can disappear briefly while Windows restores the serial driver.
            Run-Usbipd @('unbind','--guid',$d.PersistedGuid)
        } elseif ($d.IsForced) {
            $d = Get-Device 5
            Run-Usbipd @('unbind','--busid',$d.BusId)
        }
        $d = Get-Device 8
        if ($d.ClientIPAddress -or $d.PersistedGuid -or $d.IsForced) { throw 'Device is still shared after operation' }
    }
    exit 0
} catch {
    Write-Host ('ERROR: ' + $_.Exception.Message)
    if ($boundHere) {
        try {
            $d = Get-Device
            if (-not $d.ClientIPAddress -and $d.PersistedGuid) {
                Run-Usbipd @('unbind','--busid',$ExpectedBusId)
            }
        } catch {
            Write-Host ('ERROR: Could not undo USB sharing: ' + $_.Exception.Message)
        }
    }
    exit 1
} finally {
    Stop-Transcript | Out-Null
}
