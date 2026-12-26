# Test-only in-memory service. Never delegates to a native COM mutation API.
# The harness supplies inputFixture as encoded fixture DATA; stdin is reserved
# for the real script's request reader, including its encoding initialization.
$global:suldeFixtureRows = @($inputFixture.rows)
$global:suldeFixtureCase = $inputFixture.case
$global:suldeFixtureEffects = @()
if ($global:suldeFixtureCase -eq 'foreign') { $global:suldeFixtureRows[0].xml = $global:suldeFixtureRows[0].xml.Replace('pythonw.exe','foreign.exe') }
function Get-ScheduledTask {
    param($ErrorAction)
    foreach ($row in $global:suldeFixtureRows) {
        [pscustomobject]@{TaskName=$row.name; TaskPath=$row.path; State=$row.state; Settings=@{Enabled=$row.enabled}}
    }
}
function Export-ScheduledTask {
    param($TaskName, $TaskPath, $ErrorAction)
    return [string](@($global:suldeFixtureRows | Where-Object { $_.name -ceq $TaskName })[0].xml)
}
$global:suldeFixtureFolder = [pscustomobject]@{}
$global:suldeFixtureFolder | Add-Member ScriptMethod GetTask {
    param($Name)
    $record = @($global:suldeFixtureRows | Where-Object { $_.name -ceq $Name })[0]
    $task = [pscustomobject]@{Security=$record.security_descriptor}
    $task | Add-Member ScriptMethod GetSecurityDescriptor { param($Flags); return $this.Security }
    return $task
}
$global:suldeFixtureFolder | Add-Member ScriptMethod RegisterTask {
    param($Name, $Xml, $Flags, $User, $Password, $LogonType, $Security)
    $global:suldeFixtureEffects += @{kind='register'; name=$Name; flags=$Flags; logon_type=$LogonType; security_descriptor=$Security}
    if ($global:suldeFixtureCase -eq 'api_failure') { throw 'injected native API failure' }
    return [pscustomobject]@{Name=$Name}
}
$global:suldeFixtureFolder | Add-Member ScriptMethod DeleteTask {
    param($Name, $Flags)
    $global:suldeFixtureEffects += @{kind='delete'; name=$Name; flags=$Flags}
    if ($global:suldeFixtureCase -eq 'api_failure') { throw 'injected native API failure' }
}
$global:suldeFixtureService = [pscustomobject]@{}
$global:suldeFixtureService | Add-Member ScriptMethod Connect {}
$global:suldeFixtureService | Add-Member ScriptMethod GetFolder { param($Name); return $global:suldeFixtureFolder }
$global:suldeFixtureService | Add-Member ScriptMethod NewTask { param($Flags); return [pscustomobject]@{XmlText=''} }
function New-Object {
    param($ComObject)
    if ($ComObject -cne 'Schedule.Service') { throw 'unexpected COM class in fixture' }
    return $global:suldeFixtureService
}
