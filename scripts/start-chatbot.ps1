$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv-embedding/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Run scripts/setup.ps1 first.'
}

Push-Location -LiteralPath $repo
try {
    $port = & $python -B -m scripts.windows_setup port
    if ($LASTEXITCODE -ne 0) { throw 'Chatbot configuration check failed.' }

    try {
        $listeners = @(Get-NetTCPConnection -State Listen -LocalPort ([int]$port) -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique)
    } catch {
        $lines = & netstat.exe -ano -p tcp
        if ($LASTEXITCODE -ne 0) { throw 'Could not check existing TCP listeners.' }
        $listeners = @($lines | ForEach-Object {
            if ($_ -match "^\s*TCP\s+\S+:${port}\s+\S+\s+LISTENING\s+(\d+)\s*$") { [int]$Matches[1] }
        } | Sort-Object -Unique)
    }
    if ($listeners.Count) {
        $owners = foreach ($ownerId in $listeners) {
            $process = Get-Process -Id $ownerId -ErrorAction SilentlyContinue
            $name = if ($process) { $process.ProcessName } else { 'process name unavailable' }
            "PID $ownerId ($name)"
        }
        throw "TCP port $port is already in use by $($owners -join ', ')."
    }

    # The application's Aura connection configures the certifi CA bundle.
    & $python -B -m app.api
    if ($LASTEXITCODE -ne 0) { throw "FastAPI exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
