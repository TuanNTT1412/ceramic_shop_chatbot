[CmdletBinding()]
param(
    [string] $Python,
    [switch] $VerifyOnly
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repo = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $repo '.venv-embedding'
$runtimePython = Join-Path $venv 'Scripts/python.exe'
$checkPython = "import platform, sys; sys.exit(0 if sys.version_info[:2] == (3, 14) and platform.machine().upper() == 'AMD64' else 1)"

function Test-CompatiblePython([string] $Executable, [string[]] $Prefix = @()) {
    try {
        & $Executable @Prefix -B -c $checkPython 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Invoke-CheckedPython([string[]] $Arguments, [string] $Failure) {
    & $runtimePython @Arguments
    if ($LASTEXITCODE -ne 0) { throw $Failure }
}

Push-Location -LiteralPath $repo
try {
    if (-not (Test-Path -LiteralPath '.env' -PathType Leaf)) {
        throw 'Supply the deployment .env in the repository root before setup.'
    }
    if (-not (Test-Path -LiteralPath $runtimePython -PathType Leaf)) {
        if ($VerifyOnly) { throw 'No prepared environment. Run setup.ps1 first.' }
        $prefix = @()
        if ($Python) {
            if (-not (Test-CompatiblePython $Python)) { throw '-Python must point to Python 3.14 x64.' }
            $bootstrap = $Python
        } elseif (Test-CompatiblePython 'py.exe' @('-3.14')) {
            $bootstrap = 'py.exe'
            $prefix = @('-3.14')
        } elseif (Test-CompatiblePython 'python.exe') {
            $bootstrap = 'python.exe'
        } else {
            throw 'Install Python 3.14 x64 or pass -Python with the path to its executable.'
        }
        & $bootstrap @prefix -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw 'Could not create .venv-embedding.' }
    }
    if (-not (Test-CompatiblePython $runtimePython)) {
        throw 'The existing .venv-embedding is not a working Python 3.14 x64 environment. Set it aside before rerunning setup.'
    }

    if (-not $VerifyOnly) {
        $pip = @('-m', 'pip', '--isolated', 'install', '--disable-pip-version-check', '--no-input')
        $torchInstalled = "from importlib.metadata import distributions; import sys; sys.exit(0 if any(d.metadata['Name'] == 'torch' and d.version == '2.15.0+cpu' for d in distributions()) else 1)"
        & $runtimePython -B -c $torchInstalled 2>$null
        if ($LASTEXITCODE -ne 0) {
            Invoke-CheckedPython ($pip + @('--index-url', 'https://download.pytorch.org/whl/cpu', 'torch==2.15.0+cpu')) 'PyTorch CPU installation failed.'
        }
        Invoke-CheckedPython ($pip + @('--index-url', 'https://pypi.org/simple', '-r', 'requirements-embedding.txt')) 'Dependency installation failed.'
    }
    Invoke-CheckedPython @('-m', 'pip', 'check') 'The Python environment has incompatible or missing dependencies.'
    $prepare = @('-B', '-m', 'scripts.windows_setup', 'prepare')
    if ($VerifyOnly) { $prepare += '--offline' }
    Invoke-CheckedPython $prepare 'Configuration, release, or model verification failed.'
} finally {
    Pop-Location
}
