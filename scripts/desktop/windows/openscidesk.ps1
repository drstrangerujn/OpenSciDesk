#Requires -Version 5.1
<#
  OpenSciDesk launcher for Windows (WSL2 + App Window Mode).
  STRICTLY ASCII-ONLY (PowerShell 5.1 reads un-BOM'd .ps1 as ANSI).
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $Arguments
)

$ErrorActionPreference = 'Stop'
$env:WSL_UTF8 = '1'

$Here = $PSScriptRoot
$BindHost = if ($env:OPENSCIDESK_HOST) { $env:OPENSCIDESK_HOST } elseif ($env:OPENAI4S_HOST) { $env:OPENAI4S_HOST } else { '127.0.0.1' }
$ClientHost = switch ($BindHost) {
    '0.0.0.0' { '127.0.0.1'; break }
    '::' { '::1'; break }
    default { $BindHost }
}
$AppHost = $ClientHost
$AppPort = if ($env:OPENSCIDESK_PORT) { $env:OPENSCIDESK_PORT } elseif ($env:OPENAI4S_PORT) { $env:OPENAI4S_PORT } else { '8760' }
$WslProxy = if ($env:OPENSCIDESK_WSL_PROXY) { $env:OPENSCIDESK_WSL_PROXY } else { $env:OPENAI4S_WSL_PROXY }
$WslDataDir = if ($env:OPENSCIDESK_WSL_DATA_DIR) { $env:OPENSCIDESK_WSL_DATA_DIR } else { $env:OPENAI4S_WSL_DATA_DIR }
$WslDistroOverride = if ($env:OPENSCIDESK_WSL_DISTRO) { $env:OPENSCIDESK_WSL_DISTRO } else { $env:OPENAI4S_WSL_DISTRO }
$FakeIpDnsRaw = if ($env:OPENSCIDESK_WSL_FAKE_IP_DNS) { $env:OPENSCIDESK_WSL_FAKE_IP_DNS } else { $env:OPENAI4S_WSL_FAKE_IP_DNS }
$FakeIpDnsMode = if ($FakeIpDnsRaw) { $FakeIpDnsRaw.Trim().ToLowerInvariant() } else { 'auto' }
$WslLogPath = if ($WslDataDir) { "$WslDataDir/logs/app.out" } else { '~/.openscidesk/logs/app.out' }
$PypiIndex = if ($env:OPENSCIDESK_WSL_PYPI_INDEX) { $env:OPENSCIDESK_WSL_PYPI_INDEX } elseif ($env:OPENAI4S_WSL_PYPI_INDEX) { $env:OPENAI4S_WSL_PYPI_INDEX } else { 'https://pypi.tuna.tsinghua.edu.cn/simple' }
$CondaMirror = if ($env:OPENSCIDESK_WSL_CONDA_MIRROR) { $env:OPENSCIDESK_WSL_CONDA_MIRROR } elseif ($env:OPENAI4S_WSL_CONDA_MIRROR) { $env:OPENAI4S_WSL_CONDA_MIRROR } else { 'https://mirrors.tuna.tsinghua.edu.cn/anaconda' }
$PypiIndexOff = $PypiIndex -eq 'off'
$CondaMirrorOff = $CondaMirror -eq 'off'
if ($PypiIndex -eq 'off') { $PypiIndex = '' }
if ($CondaMirror -eq 'off') { $CondaMirror = '' }
$BrowserMode = if ($env:OPENSCIDESK_BROWSER_MODE) { $env:OPENSCIDESK_BROWSER_MODE.Trim().ToLowerInvariant() } else { 'app' }

function Get-AppBaseUrl([string] $HostValue, [string] $PortValue) {
    $address = $null
    $urlHost = $HostValue
    if ([Net.IPAddress]::TryParse($HostValue, [ref] $address) -and
        $address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6) {
        $urlHost = "[$HostValue]"
    }
    return "http://${urlHost}:${PortValue}/"
}

$Url = Get-AppBaseUrl $ClientHost $AppPort

function Write-Section([string] $Text) {
    Write-Host ''
    Write-Host $Text -ForegroundColor Cyan
}

function Find-AppBrowserExecutable {
    $candidates = @(
        "$env:ProgramFiles(x86)\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
        "$env:LocalAppData\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "$env:ProgramFiles(x86)\Google\Chrome\Application\chrome.exe",
        "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
    )
    foreach ($path in $candidates) {
        if ($path -and (Test-Path -LiteralPath $path)) { return $path }
    }
    return $null
}

function Ensure-DesktopShortcut {
    if ($env:OPENSCIDESK_NO_SHORTCUT -or $env:OPENAI4S_NONINTERACTIVE) { return }
    try {
        $desktop = [Environment]::GetFolderPath('Desktop')
        if (-not $desktop -or -not (Test-Path -LiteralPath $desktop)) { return }
        $shortcutPath = Join-Path $desktop 'OpenSciDesk.lnk'
        if (Test-Path -LiteralPath $shortcutPath) { return }
        $cmdPath = Join-Path $Here 'OpenSciDesk.cmd'
        $icoPath = Join-Path $Here 'OpenSciDesk.ico'
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($shortcutPath)
        $shortcut.TargetPath = $cmdPath
        $shortcut.WorkingDirectory = $Here
        $shortcut.Description = 'OpenSciDesk Scientific Research Workbench'
        if (Test-Path -LiteralPath $icoPath) {
            $shortcut.IconLocation = "$icoPath,0"
        }
        $shortcut.Save()
        Write-Host "  created Desktop shortcut: $shortcutPath" -ForegroundColor DarkGray
    } catch { }
}

function Open-AppUrl([string] $appUrl) {
    if ($env:OPENSCIDESK_NO_OPEN -or $env:OPENAI4S_NO_OPEN) {
        Write-Host '  browser open suppressed.' -ForegroundColor DarkGray
        Write-Host "  $appUrl" -ForegroundColor DarkGray
        return
    }
    if ($BrowserMode -ne 'tab') {
        $exe = Find-AppBrowserExecutable
        if ($exe) {
            try {
                Start-Process -FilePath $exe -ArgumentList "--app=$appUrl"
                return
            } catch { }
        }
    }
    try {
        Start-Process $appUrl
    } catch {
        Write-Host '  the default browser could not be opened. Open this URL:' -ForegroundColor Yellow
        Write-Host "  $appUrl" -ForegroundColor Yellow
    }
}

function Get-WslLogCommand([string] $Distro) {
    return "wsl -d `"$Distro`" -- tail -40 $WslLogPath"
}

function Set-UrlHost([string] $TargetUrl, [string] $NewHost) {
    try {
        $builder = New-Object System.UriBuilder $TargetUrl
        if ($builder.Host -ne $NewHost) { $builder.Host = $NewHost }
        return $builder.Uri.AbsoluteUri
    } catch {
        return $TargetUrl
    }
}

function Stop-WithGuidance([string] $Problem, [string[]] $Steps) {
    Write-Host ''
    Write-Host "OpenSciDesk cannot start: $Problem" -ForegroundColor Red
    if ($Steps) {
        Write-Host ''
        foreach ($step in $Steps) { Write-Host "  $step" }
    }
    if (-not $env:OPENAI4S_NONINTERACTIVE) {
        Write-Host ''
        Write-Host 'Press Enter to close.' -ForegroundColor DarkGray
        try { [void](Read-Host) } catch { }
    }
    exit 1
}

function Enter-Utf8NativeOutput {
    try {
        $previous = [Console]::OutputEncoding
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        return $previous
    } catch {
        return $null
    }
}

function Exit-Utf8NativeOutput($Previous) {
    if ($null -eq $Previous) { return }
    try { [Console]::OutputEncoding = $Previous } catch { }
}

function Invoke-WslCaptureNative([string[]] $WslArgs) {
    $previousPreference = $ErrorActionPreference
    $previousEncoding = $null
    $output = @()
    $code = 1
    try {
        $ErrorActionPreference = 'Continue'
        $previousEncoding = Enter-Utf8NativeOutput
        $output = @(& wsl.exe @WslArgs 2>&1)
        $code = $LASTEXITCODE
    } finally {
        Exit-Utf8NativeOutput $previousEncoding
        $ErrorActionPreference = $previousPreference
    }
    return [pscustomobject]@{
        ExitCode = $code
        Output   = $output
    }
}

function Get-PackageFacts {
    $versionFile = Join-Path $Here 'VERSION'
    if (-not (Test-Path $versionFile)) {
        Stop-WithGuidance 'this package is incomplete (no VERSION file).' @(
            'Re-download the release archive and unzip it again.'
        )
    }
    $version = (Get-Content $versionFile -Raw).Trim()

    $payload = Get-ChildItem -Path (Join-Path $Here 'payload') -Filter '*.tar.gz' -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $payload) {
        Stop-WithGuidance 'this package carries no Linux payload.' @(
            'Re-download the release archive and unzip the whole folder.'
        )
    }
    $digestFile = "$($payload.FullName).sha256"
    if (-not (Test-Path $digestFile)) {
        Stop-WithGuidance 'the payload has no checksum file beside it.' @(
            'Re-download the release archive and unzip it again.'
        )
    }
    $digest = ((Get-Content $digestFile -Raw).Trim() -split '\s+')[0]

    [pscustomobject]@{
        Version     = $version
        PayloadPath = $payload.FullName
        PayloadName = $payload.Name
        Digest      = $digest
        BundleDir   = $payload.Name -replace '\.tar\.gz$', ''
    }
}

function Get-WslDistros {
    if (-not (Get-Command 'wsl.exe' -ErrorAction SilentlyContinue)) {
        Stop-WithGuidance 'WSL is not installed on this machine.' @(
            'OpenSciDesk runs on Linux; on Windows it runs securely inside WSL2.',
            '',
            'Open PowerShell as Administrator and run:',
            '    wsl --install -d Ubuntu-24.04',
            '',
            'Reboot when it asks, finish the Ubuntu username/password prompt,',
            'then double-click OpenSciDesk.cmd again.'
        )
    }

    $listing = Invoke-WslCaptureNative -WslArgs @('--list', '--verbose')
    $raw = $listing.Output
    if ($listing.ExitCode -ne 0) {
        Stop-WithGuidance 'WSL is present but has no installed distribution.' @(
            'Open PowerShell as Administrator and run:',
            '    wsl --install -d Ubuntu-24.04',
            '',
            'Finish the username/password prompt, then double-click OpenSciDesk.cmd again.'
        )
    }

    $distros = @()
    foreach ($line in @($raw)) {
        $text = ([string]$line) -replace "`0", ''
        $text = $text.Trim()
        if (-not $text) { continue }
        $isDefault = $text.StartsWith('*')
        $text = $text.TrimStart('*').Trim()
        $paddedColumns = $true
        $fields = $text -split '\s{2,}'
        if ($fields.Count -lt 3) {
            $paddedColumns = $false
            $fields = $text -split '\s+'
        }
        if ($fields.Count -lt 3) { continue }
        $wslVersion = 0
        if (-not [int]::TryParse($fields[-1], [ref] $wslVersion)) { continue }
        $state = $fields[-2]
        $name = if ($paddedColumns) {
            @($fields[0..($fields.Count - 3)]) -join ' '
        } else {
            $fields[0]
        }
        $distros += [pscustomobject]@{
            Name      = $name
            State     = $state
            Version   = $wslVersion
            IsDefault = $isDefault
        }
    }
    return $distros
}

function Select-Distro {
    $distros = Get-WslDistros
    $distros = @($distros | Where-Object {
        $_.Name -notmatch '^(docker-desktop|rancher-desktop|podman-machine)(-|$)'
    })
    if (-not $distros -or $distros.Count -eq 0) {
        Stop-WithGuidance 'no user-owned WSL distribution is available.' @(
            'Open PowerShell as Administrator and run:',
            '    wsl --install -d Ubuntu-24.04'
        )
    }

    if ($WslDistroOverride) {
        $named = $distros | Where-Object { $_.Name -eq $WslDistroOverride } | Select-Object -First 1
        if (-not $named) {
            Stop-WithGuidance "WSL distro '$WslDistroOverride' is not installed." @(
                'Installed distributions:',
                ($distros | ForEach-Object { "    $($_.Name)  (WSL $($_.Version))" })
            )
        }
        if ($named.Version -ne 2) {
            Stop-WithGuidance "'$($named.Name)' is a WSL 1 distribution." @(
                'Convert it to WSL 2:',
                "    wsl --set-version `"$($named.Name)`" 2"
            )
        }
        return $named.Name
    }

    $two = @($distros | Where-Object { $_.Version -eq 2 })
    if ($two.Count -eq 0) {
        $names = ($distros | ForEach-Object { $_.Name }) -join ', '
        Stop-WithGuidance "every installed distribution ($names) is WSL 1." @(
            'Convert one to WSL 2:',
            "    wsl --set-version `"$($distros[0].Name)`" 2"
        )
    }
    $withData = @($two | Where-Object { Test-DistroHasInstall $_.Name })
    $pool = if ($withData.Count -gt 0) { $withData } else { $two }
    $selected = $pool | Where-Object { $_.Name -eq 'Ubuntu-24.04' } | Select-Object -First 1
    if (-not $selected) {
        $selected = $pool | Where-Object { $_.IsDefault } | Select-Object -First 1
    }
    if (-not $selected) { $selected = $pool[0] }
    if ($withData.Count -gt 0) {
        Write-Host "  using WSL distribution $($selected.Name) (existing OpenSciDesk data found)." -ForegroundColor DarkGray
    }
    return $selected.Name
}

function Test-DistroHasInstall([string] $Name) {
    $probeScript = if ($WslDataDir) {
        "test -d `"$WslDataDir/app`""
    } else {
        'test -d "$HOME/.openscidesk/app"'
    }
    $probe = Invoke-WslCaptureNative -WslArgs @(
        '-d', $Name, '--exec', 'sh', '-c', $probeScript
    )
    return $probe.ExitCode -eq 0
}

function Test-LocalhostForwardingDisabled {
    $configPath = Join-Path $env:USERPROFILE '.wslconfig'
    if (-not (Test-Path -LiteralPath $configPath)) { return $false }

    $section = ''
    $disabled = $false
    $mirrored = $false
    foreach ($rawLine in Get-Content -LiteralPath $configPath) {
        $line = ([string] $rawLine).Trim()
        if ($line -match '^\[([^]]+)\]$') {
            $section = $Matches[1].Trim().ToLowerInvariant()
            continue
        }
        if ($section -ne 'wsl2' -or -not $line -or $line.StartsWith('#')) {
            continue
        }
        if ($line -match '^localhostForwarding\s*=\s*([^#;]+)') {
            $value = $Matches[1].Trim().ToLowerInvariant()
            $disabled = $value -in @('false', '0', 'no', 'off')
        }
        if ($line -match '^networkingMode\s*=\s*([^#;]+)') {
            $mirrored = $Matches[1].Trim().ToLowerInvariant() -eq 'mirrored'
        }
    }
    return $disabled -and -not $mirrored
}

function Get-WslIpv4([string] $Distro) {
    $primary = Invoke-WslCaptureNative -WslArgs @(
        '-d', $Distro, '--exec', 'ip', '-4', '-o', 'addr', 'show',
        'dev', 'eth0', 'scope', 'global'
    )
    if ($primary.ExitCode -eq 0) {
        foreach ($item in @($primary.Output)) {
            $clean = (([string] $item) -replace "`0", '').Trim()
            $tokens = @($clean -split '\s+')
            for ($index = 0; $index -lt ($tokens.Count - 1); $index++) {
                if ($tokens[$index] -ne 'inet') { continue }
                $candidate = @($tokens[$index + 1] -split '/', 2)[0]
                $address = $null
                if ([Net.IPAddress]::TryParse($candidate, [ref] $address) -and
                    $address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork -and
                    -not [Net.IPAddress]::IsLoopback($address)) {
                    return $address.IPAddressToString
                }
            }
        }
    }

    $route = Invoke-WslCaptureNative -WslArgs @(
        '-d', $Distro, '--exec', 'ip', '-4', 'route', 'get', '192.0.2.1'
    )
    if ($route.ExitCode -eq 0) {
        foreach ($item in @($route.Output)) {
            $clean = (([string] $item) -replace "`0", '').Trim()
            $tokens = @($clean -split '\s+')
            for ($index = 0; $index -lt ($tokens.Count - 1); $index++) {
                if ($tokens[$index] -ne 'src') { continue }
                $address = $null
                if ([Net.IPAddress]::TryParse($tokens[$index + 1], [ref] $address) -and
                    $address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork -and
                    -not [Net.IPAddress]::IsLoopback($address)) {
                    return $address.IPAddressToString
                }
            }
        }
    }

    $result = Invoke-WslCaptureNative -WslArgs @(
        '-d', $Distro, '--exec', 'hostname', '-I'
    )
    if ($result.ExitCode -ne 0) { return $null }
    foreach ($item in @($result.Output)) {
        $clean = (([string] $item) -replace "`0", '').Trim()
        foreach ($token in $clean -split '\s+') {
            $address = $null
            if ([Net.IPAddress]::TryParse($token, [ref] $address) -and
                $address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork -and
                -not [Net.IPAddress]::IsLoopback($address)) {
                return $address.IPAddressToString
            }
        }
    }
    return $null
}

function ConvertTo-WslPath([string] $Distro, [string] $WindowsPath) {
    $result = Invoke-WslCaptureNative -WslArgs @(
        '-d', $Distro, '--exec', 'wslpath', '-a', $WindowsPath
    )
    $translated = $result.Output
    if ($result.ExitCode -ne 0) {
        Stop-WithGuidance "WSL could not reach this folder: $WindowsPath" @(
            'Unzip the package onto a local drive (for example C:\OpenSciDesk).',
            'A network share or OneDrive placeholder folder may not be visible to WSL.'
        )
    }
    $paths = @(
        @($translated) | ForEach-Object {
            (([string] $_) -replace "`0", '').Trim()
        } | Where-Object { $_.StartsWith('/') }
    )
    if (-not $paths) {
        Stop-WithGuidance "WSL returned no Linux path for: $WindowsPath" @(
            'Unzip the package onto a local drive and try again.'
        )
    }
    return [string]$paths[0]
}

function Assert-HttpUrl([string] $Name, [string] $Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return }
    $parsed = $null
    if (-not [Uri]::TryCreate($Value, [UriKind]::Absolute, [ref] $parsed) -or
        $parsed.Scheme -notin @('http', 'https') -or
        -not [string]::IsNullOrEmpty($parsed.UserInfo)) {
        Stop-WithGuidance "$Name is not an absolute HTTP(S) URL." @(
            'Use a credential-free value such as http://127.0.0.1:7897.'
        )
    }
}

function Assert-WslDataDir([string] $Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return }
    $parts = $Value -split '/'
    if (-not $Value.StartsWith('/') -or $Value -eq '/' -or $parts -contains '..' -or
        $Value -match '\s' -or
        $Value.IndexOfAny([char[]] @('"', "'", '`', '$', '\')) -ge 0) {
        Stop-WithGuidance 'OPENSCIDESK_WSL_DATA_DIR must be an absolute Linux path without spaces or quotes.' @(
            'Example: /home/me/.openscidesk'
        )
    }
}

function Get-WslBootstrapArgs([string] $Distro, [string] $BootstrapLinux, [string[]] $BootstrapArgs, [string] $User = '') {
    $wslArgs = @('-d', $Distro)
    if ($User) { $wslArgs += @('-u', $User) }
    $wslArgs += @('--exec', 'env')
    $wslArgs += "OPENAI4S_HOST=$BindHost"
    $wslArgs += "OPENAI4S_PORT=$AppPort"
    if ($WslDataDir) {
        $wslArgs += "OPENAI4S_DATA_DIR=$WslDataDir"
        $wslArgs += "OPENSCIDESK_DATA_DIR=$WslDataDir"
    }
    $wslArgs += "OPENAI4S_FAKE_IP_DNS_MODE=$FakeIpDnsMode"
    if ($PypiIndexOff) {
        $wslArgs += 'OPENAI4S_PYPI_INDEX_URL=off'
        $wslArgs += 'PIP_INDEX_URL='
        $wslArgs += 'UV_DEFAULT_INDEX='
    } elseif ($PypiIndex) {
        $wslArgs += "OPENAI4S_PYPI_INDEX_URL=$PypiIndex"
        $wslArgs += "PIP_INDEX_URL=$PypiIndex"
        $wslArgs += "UV_DEFAULT_INDEX=$PypiIndex"
    }
    if ($CondaMirrorOff) {
        $wslArgs += 'OPENAI4S_CONDA_MIRROR=off'
    } elseif ($CondaMirror) {
        $wslArgs += "OPENAI4S_CONDA_MIRROR=$CondaMirror"
    }
    $proxyBypass = "127.0.0.1,localhost,$AppHost"
    if ($BindHost -ne $AppHost) { $proxyBypass += ",$BindHost" }
    $wslArgs += "NO_PROXY=$proxyBypass"
    $wslArgs += "no_proxy=$proxyBypass"
    if ($WslProxy) {
        $wslArgs += "HTTP_PROXY=$WslProxy"
        $wslArgs += "HTTPS_PROXY=$WslProxy"
        $wslArgs += "http_proxy=$WslProxy"
        $wslArgs += "https_proxy=$WslProxy"
    }
    $wslArgs += @('sh', $BootstrapLinux)
    $wslArgs += $BootstrapArgs
    return $wslArgs
}

function Invoke-Bootstrap([string] $Distro, [string] $BootstrapLinux, [string[]] $BootstrapArgs, [string] $User = '') {
    $wslArgs = Get-WslBootstrapArgs $Distro $BootstrapLinux $BootstrapArgs $User
    $previousPreference = $ErrorActionPreference
    $previousEncoding = $null
    $code = 1
    try {
        $ErrorActionPreference = 'Continue'
        $previousEncoding = Enter-Utf8NativeOutput
        & wsl.exe @wslArgs 2>&1 | ForEach-Object { Write-Host ([string] $_) }
        $code = $LASTEXITCODE
    } finally {
        Exit-Utf8NativeOutput $previousEncoding
        $ErrorActionPreference = $previousPreference
    }
    return $code
}

function Invoke-BootstrapCapture([string] $Distro, [string] $BootstrapLinux, [string[]] $BootstrapArgs) {
    $wslArgs = Get-WslBootstrapArgs $Distro $BootstrapLinux $BootstrapArgs
    $result = Invoke-WslCaptureNative -WslArgs $wslArgs
    $lines = @($result.Output | ForEach-Object { (([string] $_) -replace "`0", '').Trim() })
    return [pscustomobject]@{
        ExitCode = $result.ExitCode
        Lines    = $lines
    }
}

function Invoke-AppCli([string] $Distro, [string] $BootstrapLinux, [string] $BundleDir, [string[]] $CliArgs) {
    $command = @('cli', $BundleDir) + $CliArgs
    if ($BindHost -eq $ClientHost) {
        return (Invoke-Bootstrap $Distro $BootstrapLinux $command)
    }
    $result = Invoke-BootstrapCapture $Distro $BootstrapLinux $command
    $loopback = "http://(localhost|127\.0\.0\.1):$AppPort"
    foreach ($line in $result.Lines) {
        Write-Host ([regex]::Replace($line, $loopback, "http://${ClientHost}:$AppPort"))
    }
    return $result.ExitCode
}

function ConvertTo-NativeArgument([string] $Value) {
    if ($Value -and $Value -notmatch '[\s"]') { return $Value }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    return '"' + [regex]::Replace($escaped, '(\\+)$', '$1$1') + '"'
}

function Start-Bootstrap([string] $Distro, [string] $BootstrapLinux, [string[]] $BootstrapArgs) {
    $nativeArgs = Get-WslBootstrapArgs $Distro $BootstrapLinux $BootstrapArgs
    $commandLine = ($nativeArgs | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' '
    return Start-Process -FilePath 'wsl.exe' -ArgumentList $commandLine -WindowStyle Hidden -PassThru
}

function Get-AppUrl([string] $Distro, [string] $BootstrapLinux, [string] $BundleDir) {
    $result = Invoke-BootstrapCapture $Distro $BootstrapLinux @('cli', $BundleDir, 'url')
    if ($result.ExitCode -ne 0) {
        Stop-WithGuidance 'the secure browser URL could not be read.' @(
            'Run OpenSciDesk.cmd url to inspect the error.'
        )
    }
    $candidate = $result.Lines | Where-Object {
        $_ -match '^https?://'
    } | Select-Object -Last 1
    $parsed = $null
    if (-not $candidate -or
        -not [Uri]::TryCreate($candidate, [UriKind]::Absolute, [ref] $parsed)) {
        Stop-WithGuidance 'OpenSciDesk did not return a tokenized browser URL.' @(
            'Read the daemon log inside WSL:',
            "    $(Get-WslLogCommand $Distro)"
        )
    }
    return $parsed.AbsoluteUri
}

function Test-OpenSciDeskServing([string] $Distro, [string] $BootstrapLinux, [string] $BundleDir) {
    $result = Invoke-BootstrapCapture $Distro $BootstrapLinux @('cli', $BundleDir, 'status')
    return $result.ExitCode -eq 0
}

function Assert-AppPage([string] $AppUrl) {
    $previousProxy = [System.Net.WebRequest]::DefaultWebProxy
    try {
        [System.Net.WebRequest]::DefaultWebProxy = $null
        $page = Invoke-WebRequest -UseBasicParsing -Uri $AppUrl -TimeoutSec 10
        if ($page.StatusCode -eq 200 -and $page.Content -match '<title>(OpenSciDesk|OpenAI4S)') { return }
    } catch { } finally {
        [System.Net.WebRequest]::DefaultWebProxy = $previousProxy
    }
    Stop-WithGuidance 'the daemon is reachable but the OpenSciDesk page could not be loaded.' @(
        'Run OpenSciDesk.cmd doctor, or OpenSciDesk.cmd stop and retry.'
    )
}

function Show-RunningBuild([string] $Distro, [string] $BootstrapLinux, [string] $BundleDir, [string] $Expected) {
    $result = Invoke-BootstrapCapture $Distro $BootstrapLinux @('cli', $BundleDir, 'status', '--json')
    $document = $result.Lines | Where-Object { $_ -like '{*}' } | Select-Object -Last 1
    $running = $null
    if ($document) { try { $running = $document | ConvertFrom-Json } catch { } }
    if (-not $running -or $running.bundle_id -ne $Expected) {
        $version = if ($running.version) { $running.version } else { 'unknown' }
        Write-Host "  update installed; existing session is running version $version." -ForegroundColor Yellow
        Write-Host '  Finish your work, run OpenSciDesk.cmd stop, then reopen to use the new build.' -ForegroundColor Yellow
    }
}

function Test-Serving {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($ClientHost, [int] $AppPort, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne(400, $false)) { return $false }
        $client.EndConnect($async)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Test-SandboxIndependentCli([string[]] $CliArgs) {
    if (-not $CliArgs -or $CliArgs.Count -eq 0) { return $false }
    return ([string] $CliArgs[0]) -in @(
        'status', 'url', 'stop', 'doctor', 'diagnostics', '--help', '-h'
    )
}

Assert-HttpUrl 'OPENSCIDESK_WSL_PROXY' $WslProxy
if (-not $PypiIndexOff) {
    Assert-HttpUrl 'OPENSCIDESK_WSL_PYPI_INDEX' $PypiIndex
}
if (-not $CondaMirrorOff) {
    Assert-HttpUrl 'OPENSCIDESK_WSL_CONDA_MIRROR' $CondaMirror
}
Assert-WslDataDir $WslDataDir
if ($FakeIpDnsMode -notin @('auto', 'on', 'off')) {
    Stop-WithGuidance 'WSL Fake-IP DNS mode must be auto, on, or off.' @(
        "Current value: $FakeIpDnsMode"
    )
}
$parsedPort = 0
if (-not [int]::TryParse($AppPort, [ref] $parsedPort) -or
    $parsedPort -lt 1 -or $parsedPort -gt 65535) {
    Stop-WithGuidance 'OPENSCIDESK_PORT must be between 1 and 65535.' @(
        "Current value: $AppPort"
    )
}
if ($BindHost.Contains(':')) {
    Stop-WithGuidance 'OPENSCIDESK_HOST must be an IPv4 address or IPv4-capable hostname.' @(
        'Use 127.0.0.1, 0.0.0.0, or the WSL IPv4 address instead.'
    )
}

$distro = Select-Distro
if ((Test-LocalhostForwardingDisabled) -and
    ((-not $env:OPENSCIDESK_HOST -and -not $env:OPENAI4S_HOST) -or $BindHost -eq '0.0.0.0')) {
    $fallbackHost = Get-WslIpv4 $distro
    if (-not $fallbackHost) {
        Stop-WithGuidance 'localhost forwarding is disabled and the WSL NAT address was not found.' @(
            'Remove localhostForwarding=false from %USERPROFILE%\.wslconfig,',
            'run wsl --shutdown, then start OpenSciDesk again.'
        )
    }
    if ($BindHost -ne '0.0.0.0') { $BindHost = $fallbackHost }
    $ClientHost = $fallbackHost
    $AppHost = $ClientHost
    $Url = Get-AppBaseUrl $ClientHost $AppPort
    Write-Host "  localhostForwarding=false detected; using WSL NAT address $ClientHost." -ForegroundColor Yellow
}

$packageLinux = ConvertTo-WslPath $distro $Here
$bootstrap = "$packageLinux/wsl/bootstrap.sh"

if (Test-SandboxIndependentCli $Arguments) {
    $code = Invoke-AppCli $distro $bootstrap 'current' $Arguments
    if ($code -ne 11) { exit $code }
}

$facts = Get-PackageFacts
$payloadLinux = "$packageLinux/payload/$($facts.PayloadName)"

if (-not (Test-SandboxIndependentCli $Arguments)) {
    $arch = if ($facts.BundleDir -match '-aarch64$') { 'aarch64' } else { 'x86_64' }
    $code = Invoke-Bootstrap $distro $bootstrap @('preflight', $arch)
    if ($code -eq 10 -and -not $env:OPENAI4S_NONINTERACTIVE) {
        $answer = Read-Host "Install bubblewrap isolation in $distro now? [y/N]"
        if ($answer -match '^(y|yes)$') {
            $prepared = Invoke-Bootstrap $distro $bootstrap @('prepare') 'root'
            if ($prepared -eq 0) {
                $code = Invoke-Bootstrap $distro $bootstrap @('preflight', $arch)
            }
        }
    }
    if ($code -ne 0) {
        Stop-WithGuidance 'this WSL distribution cannot provide an isolated kernel.' @(
            'Use WSL2 with Ubuntu 24.04 or newer:',
            '    wsl --install -d Ubuntu-24.04',
            '',
            'Then install bubblewrap inside Ubuntu:',
            '    sudo apt update && sudo apt install -y bubblewrap'
        )
    }
}

if ($Arguments -and $Arguments.Count -gt 0) {
    $code = Invoke-Bootstrap $distro $bootstrap (@('install', $payloadLinux, $facts.Digest, $facts.BundleDir))
    if ($code -ne 0) { exit $code }
    exit (Invoke-AppCli $distro $bootstrap $facts.BundleDir $Arguments)
}

Write-Section "OpenSciDesk $($facts.Version) -- starting in WSL2 ($distro)"

Write-Host '  [1/3] installing the verified Linux bundle (first run only, ~1 GB unpacked)...'
$code = Invoke-Bootstrap $distro $bootstrap (@('install', $payloadLinux, $facts.Digest, $facts.BundleDir))
if ($code -ne 0) {
    Stop-WithGuidance 'the Linux bundle could not be installed into WSL.' @(
        'The message above says why. The usual causes are a full disk or an unreadable network/OneDrive folder.'
    )
}

Ensure-DesktopShortcut

if (Test-Serving) {
    if (Test-OpenSciDeskServing $distro $bootstrap $facts.BundleDir) {
        Show-RunningBuild $distro $bootstrap $facts.BundleDir $facts.Digest
        $appUrl = Set-UrlHost (Get-AppUrl $distro $bootstrap $facts.BundleDir) $ClientHost
        Assert-AppPage $appUrl
        Write-Host "OpenSciDesk is already serving at $Url -- opening window." -ForegroundColor Green
        Open-AppUrl $appUrl
        exit 0
    }
    Stop-WithGuidance "port $AppPort is already in use by another program." @(
        'Choose another port and run again, for example:',
        '    set OPENSCIDESK_PORT=8080',
        '    OpenSciDesk.cmd'
    )
}

Write-Host '  [2/3] starting OpenSciDesk daemon...'
try {
    $server = Start-Bootstrap $distro $bootstrap (@('serve', $facts.BundleDir, $BindHost, $AppPort))
} catch {
    Stop-WithGuidance 'the daemon did not start.' @(
        'Read the log from inside WSL:',
        "    $(Get-WslLogCommand $Distro)"
    )
}

Write-Host '  [3/3] waiting for OpenSciDesk...'
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    if (Test-Serving) {
        if (Test-OpenSciDeskServing $distro $bootstrap $facts.BundleDir) {
            $appUrl = Set-UrlHost (Get-AppUrl $distro $bootstrap $facts.BundleDir) $ClientHost
            Assert-AppPage $appUrl
            Write-Host ''
            Write-Host "  ready: $Url" -ForegroundColor Green
            Open-AppUrl $appUrl
            exit 0
        }
    }
    if ($server.HasExited) {
        Stop-WithGuidance 'the daemon exited before it started serving.' @(
            'Read the log from inside WSL:',
            "    $(Get-WslLogCommand $Distro)"
        )
    }
    Start-Sleep -Milliseconds 500
}

Stop-WithGuidance "the daemon started but $Url never answered within 60s." @(
    'Read the log from inside WSL:',
    "    $(Get-WslLogCommand $Distro)"
)
