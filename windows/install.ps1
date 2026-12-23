<#
.SYNOPSIS
    Builds and installs the native Windows skydive-auto-record CLI & daemon.
.DESCRIPTION
    Publishes windows/SkydiveAutoRecord (Release, framework-dependent native RID)
    to %LOCALAPPDATA%\SkydiveObserveHelper\bin and creates a shim
    %USERPROFILE%\.local\bin\skydive-auto-record.cmd.
#>
[CmdletBinding()]
param(
    [string]$DotnetPath = "",
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "SkydiveObserveHelper\bin"),
    [string]$ShimDir = (Join-Path $env:USERPROFILE ".local\bin"),
    [switch]$SkipPathUpdate
)

$ErrorActionPreference = "Stop"

function Resolve-DotnetExe {
    param([string]$ExplicitPath)
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path $ExplicitPath)) {
            throw "Specified dotnet.exe not found: $ExplicitPath"
        }
        return (Resolve-Path $ExplicitPath).Path
    }
    $cmd = Get-Command dotnet -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "dotnet SDK not found in PATH. Install .NET 10 SDK or pass -DotnetPath <path\to\dotnet.exe>."
}

$dotnet = Resolve-DotnetExe -ExplicitPath $DotnetPath
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projPath = Join-Path $scriptDir "SkydiveAutoRecord\SkydiveAutoRecord.csproj"
if (-not (Test-Path $projPath)) {
    throw "Project file not found: $projPath"
}

$arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
$rid = switch ($arch) {
    "arm64" { "win-arm64" }
    "x64"   { "win-x64" }
    default { "win-x64" }
}

Write-Host "Using dotnet: $dotnet"
Write-Host "Target RID:   $rid"
Write-Host "Install dir:  $InstallDir"

# Stop running daemon cleanly if overwriting an existing install
$existingExe = Join-Path $InstallDir "skydive-auto-record.exe"
if (Test-Path $existingExe) {
    try {
        & $existingExe stop | Out-Null
        Start-Sleep -Milliseconds 400
    } catch {
        # Best effort
    }
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $ShimDir | Out-Null

& $dotnet publish $projPath `
    -c Release `
    -r $rid `
    --self-contained false `
    -o $InstallDir

if ($LASTEXITCODE -ne 0) {
    throw "dotnet publish failed with exit code $LASTEXITCODE"
}

$publishedExe = Join-Path $InstallDir "skydive-auto-record.exe"
if (-not (Test-Path $publishedExe)) {
    throw "Published binary not found at $publishedExe"
}

$shimPath = Join-Path $ShimDir "skydive-auto-record.cmd"
$shimContent = "@echo off`r`n`"$publishedExe`" %*`r`n"
[System.IO.File]::WriteAllText($shimPath, $shimContent, [System.Text.UTF8Encoding]::new($false))

if (-not $SkipPathUpdate) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $segments = @()
    if (-not [string]::IsNullOrWhiteSpace($userPath)) {
        $segments = $userPath.Split(";", [System.StringSplitOptions]::RemoveEmptyEntries)
    }
    $alreadyInPath = $false
    foreach ($seg in $segments) {
        if ($seg.Trim().TrimEnd("\").Equals($ShimDir.Trim().TrimEnd("\"), [System.StringComparison]::OrdinalIgnoreCase)) {
            $alreadyInPath = $true
            break
        }
    }
    if (-not $alreadyInPath) {
        $newUserPath = if ([string]::IsNullOrWhiteSpace($userPath)) { $ShimDir } else { "$userPath;$ShimDir" }
        [Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
        Write-Host "Added $ShimDir to User PATH (effective in new terminals)."
    }
}

Write-Host ""
Write-Host "Installed successfully!"
Write-Host "  Binary: $publishedExe"
Write-Host "  Shim:   $shimPath"
Write-Host ""
Write-Host "Quick start:"
Write-Host "  skydive-auto-record start"
Write-Host "  skydive-auto-record status"
Write-Host "  skydive-auto-record stop"
