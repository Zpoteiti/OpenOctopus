param(
    [string]$Server = "__OPENOCTOPUS_DEFAULT_SERVER__",
    [string]$PairCode = "",
    [string]$Version = "auto",
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"

$DefaultVersion = "__OPENOCTOPUS_DEFAULT_VERSION__"
$Repo = if ($env:OPENOCTOPUS_RELEASE_REPO) { $env:OPENOCTOPUS_RELEASE_REPO } else { "__OPENOCTOPUS_DEFAULT_REPO__" }
$DownloadBase = $env:OPENOCTOPUS_DOWNLOAD_BASE_URL

if ([string]::IsNullOrWhiteSpace($PairCode)) {
    $PairCode = $env:OPENOCTOPUS_PAIR_CODE
}

$Server = $Server.TrimEnd("/")
if ([string]::IsNullOrWhiteSpace($Server)) {
    throw "Server URL is required (-Server)."
}
if ([string]::IsNullOrWhiteSpace($PairCode)) {
    throw "Pairing code is required (-PairCode)."
}

function Resolve-ReleaseTag {
    param([string]$AssetPattern)

    if ($Version -ne "auto") {
        if ($Version.StartsWith("v")) { return $Version }
        return "v$Version"
    }
    if (-not [string]::IsNullOrWhiteSpace($DownloadBase)) {
        return "v$DefaultVersion"
    }

    $headers = @{
        "Accept"     = "application/vnd.github+json"
        "User-Agent" = "openoctopus-installer"
    }
    $releases = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases?per_page=20" -Headers $headers
    $candidates = @($releases | Where-Object { -not $_.draft })
    $preferred = "v$DefaultVersion"

    foreach ($rel in $candidates) {
        if ($rel.tag_name -eq $preferred -and ($rel.assets | Where-Object { $_.name -match $AssetPattern })) {
            return $rel.tag_name
        }
    }
    foreach ($rel in $candidates) {
        if ($rel.assets | Where-Object { $_.name -match $AssetPattern }) {
            return $rel.tag_name
        }
    }
    throw "No Windows release asset matching '$AssetPattern' found in $Repo."
}

$tag = Resolve-ReleaseTag -AssetPattern "^OpenOctopusClient-Setup-[0-9]+\.[0-9]+\.[0-9]+-per-user\.exe$"
$ver = $tag.TrimStart("v")
$asset = "OpenOctopusClient-Setup-$ver-per-user.exe"
$base = if (-not [string]::IsNullOrWhiteSpace($DownloadBase)) {
    $DownloadBase.TrimEnd("/")
} else {
    "https://github.com/$Repo/releases/download/$tag"
}

$tempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("openoctopus-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

try {
    $installerPath = Join-Path $tempDir $asset
    $sumsPath = Join-Path $tempDir "SHA256SUMS"

    Write-Host "[openoctopus] Downloading $asset ($tag)..."
    Invoke-WebRequest -Uri "$base/$asset" -OutFile $installerPath -UseBasicParsing

    $verifySums = $false
    try {
        Invoke-WebRequest -Uri "$base/SHA256SUMS" -OutFile $sumsPath -UseBasicParsing
        $verifySums = $true
    } catch {
        Write-Warning "[openoctopus] SHA256SUMS not published for $tag; skipping checksum verification."
    }

    if ($verifySums) {
        $expectedLine = Get-Content $sumsPath | Where-Object { $_ -match "(?:^|\s)(?:\./)?$([regex]::Escape($asset))$" } | Select-Object -First 1
        if (-not $expectedLine) {
            throw "SHA256SUMS does not contain an entry for $asset."
        }
        $expectedHash = ($expectedLine.Trim() -split '\s+')[0].ToLowerInvariant()
        $actualHash = (Get-FileHash -Path $installerPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne $expectedHash) {
            throw "Checksum mismatch for $asset (expected $expectedHash, got $actualHash)."
        }
        Write-Host "[openoctopus] Checksum verified ($asset)"
    }

    foreach ($procName in @("openoctopus-client", "openoctopus-core")) {
        $running = Get-Process -Name $procName -ErrorAction SilentlyContinue
        if ($running) {
            Write-Host "[openoctopus] Stopping running $procName..."
            $running | Stop-Process -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 500
        }
    }

    Write-Host "[openoctopus] Installing OpenOctopus Client..."
    $installProc = Start-Process -FilePath $installerPath -ArgumentList "/S" -Wait -PassThru
    if ($installProc.ExitCode -ne 0) {
        throw "NSIS installer failed with exit code $($installProc.ExitCode)."
    }

    $installDir = Join-Path $env:LOCALAPPDATA "Programs\OpenOctopusClient"
    $coreExe = Join-Path $installDir "openoctopus-core.exe"
    $trayExe = Join-Path $installDir "openoctopus-client.exe"
    if (-not (Test-Path $coreExe)) {
        throw "Installed executable not found at $coreExe"
    }

    Write-Host "[openoctopus] Pairing Windows tray client with $Server..."
    $PairCode | & $coreExe pair --server-url $Server --code-stdin --enable-autostart
    if ($LASTEXITCODE -ne 0) {
        throw "Device pairing failed with exit code $LASTEXITCODE."
    }

    if (-not $NoStart) {
        if (-not (Test-Path $trayExe)) {
            throw "Installed tray executable not found at $trayExe"
        }
        Write-Host "[openoctopus] Launching OpenOctopus Client..."
        Start-Process -FilePath $trayExe
    }

    Write-Host "[openoctopus] Done! OpenOctopus Client is installed and paired."
} finally {
    Remove-Item -Path $tempDir -Recurse -Force -ErrorAction SilentlyContinue
}
