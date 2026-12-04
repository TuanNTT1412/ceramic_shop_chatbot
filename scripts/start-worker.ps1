$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv-embedding/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Run scripts/setup.ps1 first.'
}

$mutex = [System.Threading.Mutex]::new($false, 'Global\CeramicShopChatbotOutboxWorker')
$acquired = $false
try {
    try {
        $acquired = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $acquired = $true
    }
    if (-not $acquired) { throw 'The chatbot Outbox Worker is already running on this machine.' }

    # Also detect a worker launched directly with python -m.
    try {
        $existing = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction Stop |
            Where-Object { $_.CommandLine -match '(?:^|\s)-m\s+["'']?pipelines\.product_graph\.worker(?:["'']|\s|$)' })
    } catch {
        $existing = @()
        Write-Warning 'Could not inspect manually started workers. The launcher mutex is active.'
    }
    if ($existing.Count) {
        throw "The chatbot Outbox Worker is already running (PID $($existing.ProcessId -join ', '))."
    }

    Push-Location -LiteralPath $repo
    try {
        & $python -B -m scripts.windows_setup worker-config
        if ($LASTEXITCODE -ne 0) { throw 'Outbox Worker configuration check failed.' }

        $previousEnabled = [Environment]::GetEnvironmentVariable('OUTBOX_WORKER_ENABLED', 'Process')
        try {
            $env:OUTBOX_WORKER_ENABLED = 'true'
            & $python -B -m pipelines.product_graph.worker --scope all
            if ($LASTEXITCODE -ne 0) { throw "Outbox Worker exited with code $LASTEXITCODE." }
        } finally {
            [Environment]::SetEnvironmentVariable('OUTBOX_WORKER_ENABLED', $previousEnabled, 'Process')
        }
    } finally {
        Pop-Location
    }
} finally {
    if ($acquired) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
