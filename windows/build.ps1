[CmdletBinding()]
param(
    [string]$OutputDir = '',
    [string]$Python = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Windows PowerShell 5.1 does not populate $PSScriptRoot inside param()
# defaults, so resolve the default output directory after param binding.
if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $OutputDir = Join-Path $PSScriptRoot 'build'
}

$sourceDir = Join-Path $PSScriptRoot 'deskband\src'
$testsDir = Join-Path $PSScriptRoot 'tests'

function Find-VcVars {
    $candidates = @()
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (Test-Path -LiteralPath $vswhere) {
        $found = & $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -find 'VC\Auxiliary\Build\vcvars64.bat' 2>$null
        if ($found) {
            $candidates += @($found)
        }
    }
    foreach ($root in @(${env:ProgramFiles(x86)}, $env:ProgramFiles)) {
        if ([string]::IsNullOrWhiteSpace($root)) {
            continue
        }
        foreach ($edition in @('BuildTools', 'Community', 'Professional', 'Enterprise', 'Preview')) {
            $candidates += (Join-Path $root "Microsoft Visual Studio\2022\$edition\VC\Auxiliary\Build\vcvars64.bat")
        }
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return (Resolve-Path -LiteralPath $candidate).ProviderPath
        }
    }
    throw 'vcvars64.bat not found. Install MSVC Build Tools 2022 (Desktop C++ x64) and Windows 10 SDK 19041.'
}

function Find-Python {
    if (-not [string]::IsNullOrWhiteSpace($Python)) {
        if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
            throw "Python interpreter not found: $Python"
        }
        return (Resolve-Path -LiteralPath $Python).ProviderPath
    }
    $localPython = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'
    if (Test-Path -LiteralPath $localPython -PathType Leaf) {
        return (Resolve-Path -LiteralPath $localPython).ProviderPath
    }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command -and $command.Source) {
        return $command.Source
    }
    throw 'Python not found. Pass -Python <path-to-python.exe> (Python 3.13 x64 is expected).'
}

$vcvars = Find-VcVars
$pythonExe = Find-Python
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
$resolvedOutput = (Resolve-Path -LiteralPath $OutputDir).ProviderPath

$saved = @{
    AIQ_VCVARS = $env:AIQ_VCVARS
    AIQ_SRC = $env:AIQ_SRC
    AIQ_OUT = $env:AIQ_OUT
    AIQ_TESTS = $env:AIQ_TESTS
    PYTHONDONTWRITEBYTECODE = $env:PYTHONDONTWRITEBYTECODE
}

try {
    $env:AIQ_VCVARS = $vcvars
    $env:AIQ_SRC = (Resolve-Path -LiteralPath $sourceDir).ProviderPath
    $env:AIQ_OUT = $resolvedOutput
    $env:AIQ_TESTS = (Resolve-Path -LiteralPath $testsDir).ProviderPath
    $env:PYTHONDONTWRITEBYTECODE = '1'

    $cmdPath = Join-Path $resolvedOutput '_build.cmd'
    $cmdLines = @(
        '@echo off',
        'call "%AIQ_VCVARS%" >nul',
        'if errorlevel 1 exit /b 1',
        'cd /d "%AIQ_OUT%"',
        'cl /nologo /std:c++17 /utf-8 /W4 /WX /EHsc /O2 /DUNICODE /D_UNICODE /DWIN32_LEAN_AND_MEAN /DNOMINMAX /D_WIN32_WINNT=0x0A00 /I"%AIQ_SRC%" /LD "%AIQ_SRC%\AiQuotasDeskBand.cpp" "%AIQ_SRC%\snapshot.cpp" "%AIQ_SRC%\presentation.cpp" /Fe"AiQuotasDeskBand.dll" /link /DEF:"%AIQ_SRC%\AiQuotasDeskBand.def" user32.lib gdi32.lib advapi32.lib ole32.lib uuid.lib /SUBSYSTEM:WINDOWS',
        'if errorlevel 1 exit /b 1',
        'cl /nologo /std:c++17 /utf-8 /W4 /WX /EHsc /O2 /DUNICODE /D_UNICODE /DWIN32_LEAN_AND_MEAN /DNOMINMAX /D_WIN32_WINNT=0x0A00 /I"%AIQ_SRC%" "%AIQ_TESTS%\DeskBandTests.cpp" "%AIQ_SRC%\snapshot.cpp" "%AIQ_SRC%\presentation.cpp" /Fe"DeskBandTests.exe" /link user32.lib gdi32.lib advapi32.lib ole32.lib uuid.lib',
        'if errorlevel 1 exit /b 1'
    )
    Set-Content -LiteralPath $cmdPath -Value $cmdLines -Encoding Ascii

    Write-Host "[ai-quotas] vcvars: $vcvars"
    Write-Host "[ai-quotas] output: $resolvedOutput"
    Write-Host '[ai-quotas] Compiling x64 Release DLL and native tests...'
    & $env:ComSpec /d /c $cmdPath
    if ($LASTEXITCODE -ne 0) {
        throw "Native build failed with exit code $LASTEXITCODE"
    }

    Write-Host '[ai-quotas] Running native tests...'
    & (Join-Path $resolvedOutput 'DeskBandTests.exe')
    if ($LASTEXITCODE -ne 0) {
        throw "Native tests failed with exit code $LASTEXITCODE"
    }

    Write-Host '[ai-quotas] Running COM load/QueryInterface smoke test...'
    & (Join-Path $resolvedOutput 'DeskBandTests.exe') --com (Join-Path $resolvedOutput 'AiQuotasDeskBand.dll')
    if ($LASTEXITCODE -ne 0) {
        throw "COM smoke test failed with exit code $LASTEXITCODE"
    }

    Write-Host '[ai-quotas] Running offline Python tests...'
    & $pythonExe -m unittest discover -s $env:AIQ_TESTS -p 'test_*.py' -v
    if ($LASTEXITCODE -ne 0) {
        throw "Python tests failed with exit code $LASTEXITCODE"
    }

    Write-Host ''
    Write-Host '[ai-quotas] Build and offline tests finished.'
    Write-Host "  DLL:   $(Join-Path $resolvedOutput 'AiQuotasDeskBand.dll')"
    Write-Host "  Tests: $(Join-Path $resolvedOutput 'DeskBandTests.exe')"
    Write-Host '  Nothing was registered, installed, started, or restarted.'
}
finally {
    foreach ($key in @('AIQ_VCVARS', 'AIQ_SRC', 'AIQ_OUT', 'AIQ_TESTS', 'PYTHONDONTWRITEBYTECODE')) {
        $value = $saved[$key]
        if ($null -eq $value) {
            Remove-Item -Path "Env:$key" -ErrorAction SilentlyContinue
        } else {
            Set-Item -Path "Env:$key" -Value $value
        }
    }
}
