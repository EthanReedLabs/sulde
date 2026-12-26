$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:SULDE_HOST_PROVIDER = 'agy'

$candidates = @()
if ($env:SULDE_KB_HOME) { $candidates += (Join-Path $env:SULDE_KB_HOME 'venv\Scripts\python.exe') }
if ($env:SULDE_HOME) { $candidates += (Join-Path $env:SULDE_HOME 'data\kb\venv\Scripts\python.exe') }
if ($env:USERPROFILE) { $candidates += (Join-Path $env:USERPROFILE '.sulde\data\kb\venv\Scripts\python.exe') }

$py = $null
foreach ($c in $candidates) {
    if (Test-Path -LiteralPath $c -PathType Leaf) { $py = $c; break }
}
if (-not $py) {
    $cmd = Get-Command python.exe -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -and ($_.Source -notlike '*WindowsApps*') } |
        Select-Object -First 1
    if ($cmd) { $py = $cmd.Source }
}
if (-not $py) { throw 'Sulde AGY MCP: python.exe not found' }

& $py -B (Join-Path $scriptDir 'run-mcp.py') @args
exit $LASTEXITCODE
