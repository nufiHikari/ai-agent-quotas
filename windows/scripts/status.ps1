[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$clsid = '{6F2B8C1E-4A7D-4E93-9C5B-1D8E7A3F2B64}'
$category = '{00021492-0000-0000-C000-000000000046}'
$toolbarKeyPath = 'SOFTWARE\Microsoft\Internet Explorer\Toolbar'
$approvedKeyPath = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Shell Extensions\Approved'

function Get-RegistryValue {
    param($Key, [string]$Name)
    if ($null -eq $Key) {
        return $null
    }
    return $Key.GetValue($Name, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
}

$hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey(
    [Microsoft.Win32.RegistryHive]::LocalMachine,
    [Microsoft.Win32.RegistryView]::Registry64)
$clsidKey = $null
$inprocKey = $null
$categoryKey = $null
try {
    $clsidKey = $hklm.OpenSubKey("SOFTWARE\Classes\CLSID\$clsid", $false)
    if ($null -ne $clsidKey) {
        $inprocKey = $clsidKey.OpenSubKey('InprocServer32', $false)
        $categoryKey = $clsidKey.OpenSubKey("Implemented Categories\$category", $false)
    }
    $dll = Get-RegistryValue -Key $inprocKey -Name ''
    $threading = Get-RegistryValue -Key $inprocKey -Name 'ThreadingModel'
    $hasCategory = ($null -ne $categoryKey)
    $toolbarKey = $hklm.OpenSubKey($toolbarKeyPath, $false)
    $approvedKey = $hklm.OpenSubKey($approvedKeyPath, $false)

    Write-Host 'AI Agent Quotas status (64-bit registry view; read-only)'
    Write-Host "  CLSID key:          $(if ($null -ne $clsidKey) { 'present' } else { 'missing' })"
    Write-Host "  InprocServer32:     $(if ($dll) { $dll } else { '(not set)' })"
    Write-Host "  ThreadingModel:     $(if ($threading) { $threading } else { '(not set)' })"
    Write-Host "  DeskBand category:  $(if ($hasCategory) { 'present' } else { 'missing' })"
    Write-Host "  Toolbar list value: $(if ($null -ne $toolbarKey -and $null -ne (Get-RegistryValue -Key $toolbarKey -Name $clsid)) { 'present' } else { '(not set)' })"
    Write-Host "  Approved value:     $(if ($null -ne $approvedKey -and $null -ne (Get-RegistryValue -Key $approvedKey -Name $clsid)) { 'present' } else { '(not set)' })"
    Write-Host "  DLL file exists:    $(if ($dll -and (Test-Path -LiteralPath $dll -PathType Leaf)) { 'True' } else { 'False' })"
    if ($dll) {
        Write-Host "  Registered DLL:     $dll"
    }
} finally {
    foreach ($key in @($categoryKey, $inprocKey, $clsidKey, $hklm)) {
        if ($null -ne $key) {
            $key.Dispose()
        }
    }
}

$hostState = 'unknown'
try {
    $mutex = [System.Threading.Mutex]::OpenExisting('Local\AiAgentQuotas.HostMutex')
    $mutex.Dispose()
    $hostState = 'running'
} catch [System.Threading.WaitHandleCannotBeOpenedException] {
    $hostState = 'not running'
} catch {
    $hostState = 'not running'
}
Write-Host "  Python host:        $hostState"

$snapshotPath = Join-Path $env:LOCALAPPDATA 'ai-agent-quotas\taskbar-snapshot.json'
if (Test-Path -LiteralPath $snapshotPath -PathType Leaf) {
    $info = Get-Item -LiteralPath $snapshotPath
    Write-Host "  Snapshot file:      $snapshotPath"
    Write-Host "  Snapshot size:      $($info.Length) bytes"
    try {
        $snapshot = Get-Content -LiteralPath $snapshotPath -Raw -Encoding UTF8 | ConvertFrom-Json
        Write-Host "  Snapshot visible:   $($snapshot.visible)"
        Write-Host "  Snapshot stale:     $($snapshot.stale)"
        Write-Host "  Snapshot updated:   $($snapshot.updated_text)"
        if ($snapshot.PSObject.Properties.Name -contains 'groups') {
            Write-Host "  Snapshot groups:    $(@($snapshot.groups).Count)"
        }
        if ($snapshot.notice) {
            Write-Host "  Snapshot notice:    $($snapshot.notice)"
        }
    } catch {
        Write-Host '  Snapshot content:   unreadable'
    }
} else {
    Write-Host "  Snapshot file:      missing ($snapshotPath)"
}
