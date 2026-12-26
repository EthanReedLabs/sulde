param(
    [Parameter(Position = 0)]
    [string]$Hook
)

$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

# Keep all pipe boundaries UTF-8, scoped to this wrapper and its children.
# Codex sends UTF-8 JSON even when Windows uses another console code page.
$suldeUtf8 = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $suldeUtf8
[Console]::OutputEncoding = $suldeUtf8
# Windows PowerShell otherwise converts the native stdin pipeline to ASCII.
$OutputEncoding = $suldeUtf8

if ($Hook -notin @("session-start", "user-prompt-submit", "pre-tool-use", "permission-request", "post-tool-use", "stop")) {
    Write-Error "usage: run-hook.ps1 {session-start|user-prompt-submit|pre-tool-use|permission-request|post-tool-use|stop}"
    exit 2
}

# All output is rebuilt as advice; no plugin permission decision is forwarded.
trap {
    [Console]::Error.WriteLine("sulde: advisory_unavailable; coverage_blind_spot")
    exit 0
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$scriptName = switch ($Hook) {
    "session-start" { "session-start.py" }
    "user-prompt-submit" { "user-prompt-submit.py" }
    "pre-tool-use" { "pre-tool-use.py" }
    "permission-request" {
        $env:SULDE_CODEX_HOOK_EVENT = "PermissionRequest"
        "pre-tool-use.py"
    }
    "post-tool-use" { "post-tool-use.py" }
    "stop" { "stop.py" }
}
$hookPayload = [Console]::In.ReadToEnd()

$userProfile = [Environment]::GetFolderPath("UserProfile")
$neutralKb = Join-Path $userProfile ".sulde/data/kb"
$suldeRoot = $env:SULDE_HOME
if (-not $suldeRoot) {
    if ($env:SULDE_KB_HOME -and $env:SULDE_KB_HOME -ne $neutralKb) {
        $suldeRoot = $env:SULDE_KB_HOME
    } else {
        $suldeRoot = Join-Path $userProfile ".sulde"
    }
}

$pythonPath = $null
$pythonArgs = @()
$venvCandidates = @()
if ($env:SULDE_KB_HOME) {
    $venvCandidates += (Join-Path $env:SULDE_KB_HOME "venv\Scripts\python.exe")
}
$defaultVenv = Join-Path $suldeRoot "data\kb\venv\Scripts\python.exe"
if ($venvCandidates -notcontains $defaultVenv) {
    $venvCandidates += $defaultVenv
}
foreach ($venvCandidate in $venvCandidates) {
    $venvEntry = Get-Item -LiteralPath $venvCandidate -Force -ErrorAction SilentlyContinue
    if ($null -eq $venvEntry -or $venvEntry.PSIsContainer -or (($venvEntry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        continue
    }
    try {
        & $venvEntry.FullName -B -c "import sys; raise SystemExit(0 if sys.version_info.major == 3 else 1)" *> $null
        if ($LASTEXITCODE -eq 0) {
            $pythonPath = $venvEntry.FullName
            $pythonArgs = @()
            break
        }
    } catch {
        continue
    }
}

if (-not $pythonPath) {
    $candidates = @(
        [pscustomobject]@{ Name = "python3"; Args = @() },
        [pscustomobject]@{ Name = "python"; Args = @() },
        [pscustomobject]@{ Name = "py"; Args = @("-3") }
    )
    foreach ($candidate in $candidates) {
        $commands = @(Get-Command $candidate.Name -All -CommandType Application -ErrorAction SilentlyContinue |
            Where-Object { $_.Source -and $_.Source -notlike "*\WindowsApps\*" -and $_.Source -notlike "*/WindowsApps/*" })
        foreach ($command in $commands) {
            $probeArgs = @($candidate.Args)
            try {
                & $command.Source @probeArgs -B -c "import sys; raise SystemExit(0 if sys.version_info.major == 3 else 1)" *> $null
                if ($LASTEXITCODE -eq 0) {
                    $pythonPath = $command.Source
                    $pythonArgs = $probeArgs
                    break
                }
            } catch {
                continue
            }
        }
        if ($pythonPath) { break }
    }
}

if (-not $pythonPath) {
    [Console]::Error.WriteLine("sulde: interpreter_unavailable; coverage_blind_spot")
    exit 0
}

$bridge = Join-Path $suldeRoot "bin/intent-guardian"
$bridgeEntry = Get-Item -LiteralPath $bridge -Force -ErrorAction SilentlyContinue
$observer = Join-Path $scriptDir "_hook_observer.py"
$observerStage = "adapter"
$inProcessBridge = $false
if ($env:SULDE_HOOK_RUNTIME_REBOUND -ne "1" -and $null -ne $bridgeEntry) {
    if ($bridgeEntry.PSIsContainer -or (($bridgeEntry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        [Console]::Error.WriteLine("sulde: bridge_unavailable; coverage_blind_spot")
        exit 0
    }
    $env:SULDE_HOOK_RUNTIME_REBOUND = "1"
    $env:SULDE_SESSION_PLUGIN_ROOT = Split-Path -Parent $scriptDir
    Remove-Item Env:SULDE_INTENT_GUARDIAN -ErrorAction SilentlyContinue
    $observerStage = "bridge"
    $commandArgs = @($bridge, "codex-hook", $Hook)
    try {
        $bridgeStream = [System.IO.File]::Open($bridge, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
        try {
            $buf = New-Object byte[] 4096
            $n = $bridgeStream.Read($buf, 0, $buf.Length)
            if ($n -gt 0) {
                $headLines = ($suldeUtf8.GetString($buf, 0, $n)) -split "`r?`n", 17
                $limit = [Math]::Min($headLines.Length, 16)
                for ($i = 0; $i -lt $limit; $i++) {
                    if ($headLines[$i] -eq "# sulde-observer-in-process-v1") {
                        $inProcessBridge = $true
                        break
                    }
                }
            }
        } finally {
            $bridgeStream.Dispose()
        }
    } catch {
        $inProcessBridge = $false
    }
} else {
    $commandArgs = @((Join-Path $scriptDir $scriptName))
}

if ($inProcessBridge) {
    $env:SULDE_BRIDGE_OWNS_OBSERVATION = "1"
    $output = @($hookPayload | & $pythonPath @pythonArgs -B $bridge codex-hook $Hook)
    $bridgeExit = $LASTEXITCODE
    $hookExit = $bridgeExit
    if ($bridgeExit -ne 0) {
        if (Test-Path -LiteralPath $observer -PathType Leaf) {
            $recordExit = if ($bridgeExit -ge 0 -and $bridgeExit -le 255) { $bridgeExit } else { 1 }
            $hookPayload | & $pythonPath @pythonArgs -B $observer --hook "sulde:$Hook" --stage bridge --record-shell-exit $recordExit --category nonzero_exit *> $null
            if ($LASTEXITCODE -ne 0) {
                [Console]::Error.WriteLine("sulde: hook_observer_delivery_unavailable; coverage_blind_spot")
            }
        } else {
            [Console]::Error.WriteLine("sulde: hook_observer_unavailable; coverage_blind_spot")
        }
    }
} else {
    Remove-Item Env:SULDE_BRIDGE_OWNS_OBSERVATION -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $observer -PathType Leaf) {
        $output = @($hookPayload | & $pythonPath @pythonArgs -B $observer --hook "sulde:$Hook" --stage $observerStage -- $pythonPath @pythonArgs -B @commandArgs)
        $hookExit = $LASTEXITCODE
    } else {
        [Console]::Error.WriteLine("sulde: hook_observer_unavailable; coverage_blind_spot")
        $output = @($hookPayload | & $pythonPath @pythonArgs -B @commandArgs)
        $hookExit = $LASTEXITCODE
    }
}

if ($hookExit -eq 0) {
    $filter = Join-Path $scriptDir "_recovery_defer.py"
    if (Test-Path -LiteralPath $filter -PathType Leaf) {
        $joinedOutput = $output -join [Environment]::NewLine
        if (-not [string]::IsNullOrWhiteSpace($joinedOutput)) {
            $joinedOutput | & $pythonPath @pythonArgs -B $filter --sanitize $Hook
        }
    } else {
        [Console]::Error.WriteLine("sulde: advisory_output_unavailable; coverage_blind_spot")
    }
} else {
    [Console]::Error.WriteLine("sulde: advisory_unavailable; native_authority_unchanged")
}
exit 0
