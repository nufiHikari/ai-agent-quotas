[CmdletBinding()]
param(
    [string]$DllPath = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$clsid = '{6F2B8C1E-4A7D-4E93-9C5B-1D8E7A3F2B64}'
$category = '{00021492-0000-0000-C000-000000000046}'
$title = 'AI Agent Quotas'
$toolbarTitle = 'AI Quotas'
$toolbarKeyPath = 'SOFTWARE\Microsoft\Internet Explorer\Toolbar'
$approvedKeyPath = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Shell Extensions\Approved'

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-X64Pe {
    param([Parameter(Mandatory = $true)][string]$Path)
    $bytes = [IO.File]::ReadAllBytes($Path)
    if ($bytes.Length -lt 0x40 -or $bytes[0] -ne 0x4D -or $bytes[1] -ne 0x5A) {
        return $false
    }
    $peOffset = [BitConverter]::ToInt32($bytes, 0x3C)
    if ($peOffset -lt 0 -or ($peOffset + 6) -gt $bytes.Length) {
        return $false
    }
    if ([BitConverter]::ToUInt32($bytes, $peOffset) -ne 0x00004550) {
        return $false
    }
    return ([BitConverter]::ToUInt16($bytes, $peOffset + 4) -eq 0x8664)
}

if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'AI Agent Quotas supports 64-bit Windows 10 only.'
}
if (-not (Test-IsAdministrator)) {
    throw 'Registration writes HKLM (64-bit view). Run this script from an elevated 64-bit PowerShell.'
}
if ([string]::IsNullOrWhiteSpace($DllPath)) {
    $DllPath = Join-Path $PSScriptRoot '..\build\AiQuotasDeskBand.dll'
}
if (-not (Test-Path -LiteralPath $DllPath -PathType Leaf)) {
    throw "DLL not found: $DllPath. Build it first with windows\build.ps1."
}
$resolvedDll = (Resolve-Path -LiteralPath $DllPath).ProviderPath
if (-not (Test-X64Pe -Path $resolvedDll)) {
    throw "Refusing to register an invalid or non-x64 PE file: $resolvedDll"
}

$hklm = $null
$clsidKey = $null
$inprocKey = $null
$categoryKey = $null
$toolbarKey = $null
$approvedKey = $null
try {
    $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey(
        [Microsoft.Win32.RegistryHive]::LocalMachine,
        [Microsoft.Win32.RegistryView]::Registry64)

    $clsidKey = $hklm.CreateSubKey("SOFTWARE\Classes\CLSID\$clsid")
    $clsidKey.SetValue('', $title, [Microsoft.Win32.RegistryValueKind]::String)

    $inprocKey = $clsidKey.CreateSubKey('InprocServer32')
    $inprocKey.SetValue('', $resolvedDll, [Microsoft.Win32.RegistryValueKind]::String)
    $inprocKey.SetValue('ThreadingModel', 'Apartment', [Microsoft.Win32.RegistryValueKind]::String)

    $categoryKey = $clsidKey.CreateSubKey("Implemented Categories\$category")

    $toolbarKey = $hklm.CreateSubKey($toolbarKeyPath)
    $toolbarKey.SetValue($clsid, $toolbarTitle, [Microsoft.Win32.RegistryValueKind]::String)

    $approvedKey = $hklm.CreateSubKey($approvedKeyPath)
    $approvedKey.SetValue($clsid, $title, [Microsoft.Win32.RegistryValueKind]::String)
} catch {
    throw "Registration failed: $($_.Exception.Message). Run windows\scripts\unregister.ps1 to clean up partial entries."
} finally {
    foreach ($key in @($approvedKey, $toolbarKey, $categoryKey, $inprocKey, $clsidKey, $hklm)) {
        if ($null -ne $key) {
            $key.Dispose()
        }
    }
}

Write-Host "Registered $title in the 64-bit registry view."
Write-Host "  CLSID:              $clsid"
Write-Host "  DLL:                $resolvedDll"
Write-Host "  CLSID key:          HKLM\SOFTWARE\Classes\CLSID\$clsid"
Write-Host "  DeskBand category:  $category"
Write-Host "  Toolbar list value: HKLM\$toolbarKeyPath -> $clsid"
Write-Host "  Approved value:     HKLM\$approvedKeyPath -> $clsid"
Write-Host ''
Write-Host 'This script did not copy files, start the Python host, restart Explorer, or touch other deskbands.'
Write-Host 'Manual next steps:'
Write-Host '  1. Start the Python host and confirm windows\scripts\status.ps1 reports a visible snapshot.'
Write-Host '  2. Right-click the taskbar, open Toolbars, and check "AI Quotas".'
Write-Host '  3. If it is not listed, restart Explorer or sign out and back in manually.'
