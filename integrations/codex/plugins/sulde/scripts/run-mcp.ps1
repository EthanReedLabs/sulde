$ErrorActionPreference = "Stop"

$suldeRoot = if ($env:SULDE_HOME) {
    $env:SULDE_HOME
} else {
    Join-Path $HOME ".sulde"
}
$launcher = Join-Path $suldeRoot "bin/sulde-kb-mcp"
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    [Console]::Error.WriteLine("sulde-kb-mcp: stable launcher unavailable: $launcher")
    exit 2
}

# Reuse the installer's selected interpreter; SULDE_HOME is the public home,
# not the KB/venv home. PATH guessing can select a different Python or an alias.
$manifestPath = Join-Path $suldeRoot "bin/.sulde-launchers.json"
try {
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $python = $manifest.interpreter
    if ($manifest.schema -ne "sulde-launcher-install-v1" -or
        $python -isnot [string] -or -not [IO.Path]::IsPathRooted($python) -or
        -not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw "invalid pinned interpreter"
    }
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString($sha256.ComputeHash([IO.File]::ReadAllBytes($python))).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha256.Dispose()
    }
    if ($manifest.interpreter_sha256 -cne $digest) { throw "pinned interpreter digest changed" }
} catch {
    [Console]::Error.WriteLine("sulde-kb-mcp: installed interpreter unavailable: $($_.Exception.Message)")
    exit 2
}

# Windows PowerShell 5.1 has no ProcessStartInfo.ArgumentList. Quote each native
# argument with the Windows CRT rules (including quotes and trailing slashes).
function ConvertTo-SuldeNativeArgument([AllowEmptyString()][string] $Value) {
    '"' + [regex]::Replace([regex]::Replace($Value, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
}

$start = New-Object System.Diagnostics.ProcessStartInfo
$start.FileName = $python
$start.Arguments = (@($launcher) + @($args) | ForEach-Object { ConvertTo-SuldeNativeArgument $_ }) -join ' '
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
$start.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
$start.EnvironmentVariables['PYTHONUTF8'] = '1'
$start.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
# Do not route MCP through PowerShell's native-command pipeline. Pump the raw
# streams concurrently: neither text conversion nor waiting for stdin EOF may
# delay a response. Explicit redirection avoids inherited stale console handles.
$start.RedirectStandardInput = $true
$start.RedirectStandardOutput = $true
$start.RedirectStandardError = $true
Add-Type -TypeDefinition @'
using System.IO;
using System.Threading.Tasks;
public static class SuldeMcpStreams {
    public static async Task Copy(Stream source, Stream destination, bool closeDestination) {
        var buffer = new byte[8192];
        try {
            int count;
            while ((count = await source.ReadAsync(buffer, 0, buffer.Length).ConfigureAwait(false)) != 0) {
                await destination.WriteAsync(buffer, 0, count).ConfigureAwait(false);
                await destination.FlushAsync().ConfigureAwait(false);
            }
        } finally {
            if (closeDestination) destination.Close();
        }
    }
}
'@
$process = New-Object System.Diagnostics.Process
$process.StartInfo = $start
# PowerShell 5.1 under CP65001 uses UTF8Encoding(BOM=true), which Process.Start() flushes onto redirected stdin.
try { [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false) } catch {}
try {
    if (-not $process.Start()) { throw "interpreter did not start" }
    $inputCopy = [SuldeMcpStreams]::Copy([Console]::OpenStandardInput(), $process.StandardInput.BaseStream, $true)
    $outputCopy = [SuldeMcpStreams]::Copy($process.StandardOutput.BaseStream, [Console]::OpenStandardOutput(), $false)
    $errorCopy = [SuldeMcpStreams]::Copy($process.StandardError.BaseStream, [Console]::OpenStandardError(), $false)
    $process.WaitForExit()
    $null = $outputCopy.GetAwaiter().GetResult()
    $null = $errorCopy.GetAwaiter().GetResult()
    $exitCode = $process.ExitCode
    if ($exitCode -eq 0 -and $inputCopy.IsFaulted) { $null = $inputCopy.GetAwaiter().GetResult() }
} catch {
    [Console]::Error.WriteLine("sulde-kb-mcp: interpreter failed: $($_.Exception.Message)")
    $exitCode = 2
} finally {
    $process.Dispose()
}
exit $exitCode
