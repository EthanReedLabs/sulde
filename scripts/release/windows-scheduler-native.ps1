param([Parameter(Mandatory=$true)][ValidateSet('inventory', 'normalize', 'replace')][string]$Mode)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()

function Read-SuldeInventory {
    $rows = @(Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.TaskName -like 'Sulde-*' } | ForEach-Object {
        [ordered]@{
            name = [string]$_.TaskName
            path = [string]$_.TaskPath
            enabled = [bool]$_.Settings.Enabled
            state = [string]$_.State
            xml = [string](Export-ScheduledTask -TaskName $_.TaskName -TaskPath $_.TaskPath -ErrorAction Stop)
            security_descriptor = [string]$service.GetFolder($_.TaskPath).GetTask($_.TaskName).GetSecurityDescriptor(7)
        }
    })
    return ,$rows
}

function Assert-TaskIdentity($Row, [string]$Sid) {
    if ($Row.name -notin @('Sulde-Codex-Harvest','Sulde-Daily-Distill','Sulde-Memory-Embed',
                          'Sulde-Claude-Harvest','Sulde-Claude-Distill','Sulde-Status-Refresh') -or
        $Row.path -cne '\' -or $Row.enabled -isnot [bool] -or
        $Row.state -notin @('Ready','Disabled') -or
        $Row.state -cne $(if ($Row.enabled) { 'Ready' } else { 'Disabled' }) -or
        $Row.xml.Length -gt 1048576 -or [string]::IsNullOrEmpty($Row.security_descriptor)) {
        throw 'Task identity is not supported'
    }
    $settings = [Xml.XmlReaderSettings]::new()
    $settings.DtdProcessing = [Xml.DtdProcessing]::Prohibit
    $settings.XmlResolver = $null
    $reader = [Xml.XmlReader]::Create([IO.StringReader]::new([string]$Row.xml), $settings)
    try { $xml = [Xml.XmlDocument]::new(); $xml.XmlResolver = $null; $xml.Load($reader) }
    finally { $reader.Dispose() }
    $ns = [Xml.XmlNamespaceManager]::new($xml.NameTable)
    $ns.AddNamespace('t', 'http://schemas.microsoft.com/windows/2004/02/mit/task')
    $principal = @($xml.SelectNodes('/t:Task/t:Principals/t:Principal', $ns))
    $actions = @($xml.SelectNodes('/t:Task/t:Actions/*', $ns))
    if ($principal.Count -ne 1 -or $actions.Count -ne 1 -or $actions[0].LocalName -cne 'Exec') {
        throw 'Task principal/action is unsupported'
    }
    $users = @($principal[0].SelectNodes('t:UserId', $ns))
    $logons = @($principal[0].SelectNodes('t:LogonType', $ns))
    $levels = @($principal[0].SelectNodes('t:RunLevel', $ns))
    # Match the parent execution_identity contract: omission alone means the
    # Windows default LeastPrivilege. Do not rewrite the exact rollback XML.
    if ($users.Count -ne 1 -or $logons.Count -ne 1 -or $levels.Count -gt 1 -or
        $principal[0].SelectNodes('*', $ns).Count -ne (2 + $levels.Count) -or
        $users[0].InnerText -cne $Sid -or $logons[0].InnerText -cne 'InteractiveToken' -or
        ($levels.Count -eq 1 -and $levels[0].InnerText -cne 'LeastPrivilege')) {
        throw 'Task principal/action is unsupported'
    }
    $enabled = $xml.SelectSingleNode('/t:Task/t:Settings/t:Enabled', $ns)
    if ($null -eq $enabled -or $enabled.InnerText -cne ([string]$Row.enabled).ToLowerInvariant()) {
        throw 'Task enabled state differs'
    }
}

if ($Mode -eq 'inventory') {
    ConvertTo-Json -InputObject (Read-SuldeInventory) -Depth 12 -Compress
    exit 0
}
$requestText = [Console]::In.ReadToEnd()
if ($requestText.Length -gt 16777216) { throw 'Request exceeds bound' }
$request = $requestText | ConvertFrom-Json
if ($Mode -eq 'normalize') {
    # In-memory definition only: no RegisterTask, ValidateOnly registration,
    # Run, Enable, Disable or Delete call is made on this route.
    if ($request.xml.Length -gt 1048576) { throw 'XML exceeds bound' }
    $definition = $service.NewTask(0)
    $definition.XmlText = [string]$request.xml
    ConvertTo-Json -InputObject @{ xml = [string]$definition.XmlText } -Compress
    exit 0
}

$operation = $request.operation
$effectAttempted = $false
try {
    if ($request.schema -cne 'sulde-windows-scheduler-native-request-v1' -or
        $operation.operation_sha256 -cnotmatch '^[0-9a-f]{64}$') { throw 'Request identity invalid' }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($request.user_sid -cne $sid) { throw 'Current principal differs' }
    $expected = @($request.expected_rows)
    if ($expected.Count -gt 6) { throw 'Inventory exceeds bound' }
    $names = @{}
    foreach ($row in $expected) {
        Assert-TaskIdentity $row $sid
        if ($names.ContainsKey($row.name)) { throw 'Duplicate task' }
        $names[$row.name] = $true
    }
    if ($null -ne $operation.after) {
        Assert-TaskIdentity $operation.after $sid
        if ($operation.after.name -cne $operation.name) { throw 'Target name differs' }
        # Syntax validation in a detached definition happens before the effect
        # boundary; the actual registration is never used as a validator.
        $definition = $service.NewTask(0)
        $definition.XmlText = [string]$operation.after.xml
    }
    $old = @($expected | Where-Object { $_.name -ceq $operation.name })
    if (($null -eq $operation.before) -ne ($old.Count -eq 0)) { throw 'Operation presence differs' }
    if ($null -eq $operation.before -and $null -eq $operation.after) { throw 'Empty operation' }
    # Re-read the FULL inventory in the process that will call the service.
    # This is compare-before-write, not an atomic Task Scheduler CAS.
    $observed = Read-SuldeInventory
    if ($observed.Count -ne $expected.Count) { throw 'Inventory count changed' }
    foreach ($row in $expected) {
        $found = @($observed | Where-Object { $_.name -ceq $row.name })
        if ($found.Count -ne 1) { throw 'Inventory identity changed' }
        foreach ($field in @('name','path','enabled','state','xml','security_descriptor')) {
            if ($found[0][$field] -cne $row.$field) { throw 'Task prestate changed' }
        }
    }
    $folder = $service.GetFolder('\')
    if ($null -eq $operation.after) {
        if ($old.Count -ne 1) { throw 'Delete target is absent' }
        $effectAttempted = $true
        $folder.DeleteTask([string]$operation.name, 0)
    } else {
        # CREATE vs UPDATE is intentional: never overwrite a foreign winner
        # with CREATE_OR_UPDATE. Ignore registration triggers and preserve ACEs
        # on updates; the XML/SDDL is the sealed parent snapshot's exact value.
        $flags = 0x20 -bor 0x10 -bor $(if ($old.Count -eq 0) { 0x2 } else { 0x4 })
        if (-not $operation.after.enabled) { $flags = $flags -bor 0x8 }
        $effectAttempted = $true
        $registered = $folder.RegisterTask([string]$operation.name, [string]$operation.after.xml,
            $flags, $sid, $null, 3, [string]$operation.after.security_descriptor)
        if ($null -eq $registered) { throw 'Registration returned no task' }
    }
    $status = 'api_returned'
} catch {
    # Any failure after entering an API boundary is unknown, even if the
    # HRESULT looks like access denied. Only prior rejection proves no write.
    $status = if ($effectAttempted) { 'outcome_unknown' } else { 'rejected_before_api' }
}
ConvertTo-Json -InputObject @{status=$status; operation_sha256=$operation.operation_sha256} -Compress
