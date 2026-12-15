[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$clsid = '{6F2B8C1E-4A7D-4E93-9C5B-1D8E7A3F2B64}'
$toolbarKeyPath = 'SOFTWARE\Microsoft\Internet Explorer\Toolbar'
$approvedKeyPath = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Shell Extensions\Approved'

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-IsAdministrator)) {
    throw 'Unregistration writes HKLM (64-bit view). Run this script from an elevated 64-bit PowerShell.'
}

$removed = New-Object System.Collections.Generic.List[string]
$hklm = $null
$toolbarKey = $null
$approvedKey = $null
try {
    $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey(
        [Microsoft.Win32.RegistryHive]::LocalMachine,
        [Microsoft.Win32.RegistryView]::Registry64)

    $toolbarKey = $hklm.OpenSubKey($toolbarKeyPath, $true)
    if ($null -ne $toolbarKey -and $null -ne $toolbarKey.GetValue($clsid, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)) {
        $toolbarKey.DeleteValue($clsid, $false)
        $removed.Add("HKLM\$toolbarKeyPath\\$clsid")
    }

    $approvedKey = $hklm.OpenSubKey($approvedKeyPath, $true)
    if ($null -ne $approvedKey -and $null -ne $approvedKey.GetValue($clsid, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)) {
        $approvedKey.DeleteValue($clsid, $false)
        $removed.Add("HKLM\$approvedKeyPath\\$clsid")
    }

    $clsidPath = "SOFTWARE\Classes\CLSID\$clsid"
    $existingClsid = $hklm.OpenSubKey($clsidPath, $false)
    if ($null -ne $existingClsid) {
        $existingClsid.Dispose()
        $hklm.DeleteSubKeyTree($clsidPath, $false)
        $removed.Add("HKLM\$clsidPath")
    }
} finally {
    foreach ($key in @($approvedKey, $toolbarKey, $hklm)) {
        if ($null -ne $key) {
            $key.Dispose()
        }
    }
}

if ($removed.Count -eq 0) {
    Write-Host "No registration entries found for $clsid."
} else {
    Write-Host "Removed registration entries for ${clsid}:"
    foreach ($entry in $removed) {
        Write-Host "  $entry"
    }
}
Write-Host 'Not touched: other deskbands, the Python host, startup shortcuts, or files under the data directory.'
Write-Host 'Restart Explorer or sign out manually if the toolbar entry remains visible.'
