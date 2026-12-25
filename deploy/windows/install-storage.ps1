#Requires -RunAsAdministrator
#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$Join,
    [string]$Msi,
    [ValidateRange(1024,65535)][int]$ListenPort = 51887,
    [ValidatePattern('^[A-Za-z0-9_-]{1,64}$')][string]$Share,
    [string]$Path,
    [string]$CredentialFile,
    [switch]$Sync
)

$ErrorActionPreference = 'Stop'
$Root = Join-Path $env:ProgramData 'KernelLab\Storage'
$Wg = Join-Path $env:ProgramFiles 'WireGuard\wg.exe'
$Tunnel = Join-Path $env:ProgramFiles 'WireGuard\wireguard.exe'
$Service = 'WireGuardTunnel$klwg'
$Config = Join-Path $Root 'klwg.conf'
$Task = 'KernelLab-WireGuard-Peers'
$Control = '10.85.35.1'

function Invoke-WireGuard {
    & $Wg @args
    if ($LASTEXITCODE -ne 0) { throw 'WireGuard operation failed' }
}

function Read-Peers([string]$Field) {
    $result = @{}
    foreach ($row in (Invoke-WireGuard show klwg $Field)) {
        $key, $value = $row -split "`t", 2
        $result[$key] = $value
    }
    return $result
}

function Sync-Peers {
    $settings = Get-Content (Join-Path $Root 'node.json') -Raw | ConvertFrom-Json
    $self = Invoke-WireGuard show klwg public-key
    $current = Read-Peers 'allowed-ips'
    $endpoints = Read-Peers 'endpoints'
    $localIPv6 = @(Get-NetIPAddress -AddressFamily IPv6 | Select-Object -ExpandProperty IPAddress)
    $last = Read-Peers 'latest-handshakes'
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $server = $settings.server
    if ($current[$server] -ne "$Control/32") { throw 'Unexpected klwg control route' }
    if ($now - [long]$last[$server] -gt 150) {
        Invoke-WireGuard set klwg peer $server endpoint "$($settings.domain):51885"
    }

    # The directory is reachable only over the authenticated /32 control peer.
    $request = [Net.HttpWebRequest]::Create("http://${Control}:51886/peers")
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = 8000
    $request.ReadWriteTimeout = 8000
    $response = $request.GetResponse()
    try {
        if ($response.StatusCode -ne 200 -or $response.ContentLength -gt 65536) { throw 'Invalid directory' }
        $reader = [IO.StreamReader]::new($response.GetResponseStream())
        $body = $reader.ReadToEnd()
        if ($response.ContentLength -ne $body.Length) { throw 'Incomplete directory' }
    } finally { $response.Dispose() }

    $seen = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    $changes = @()
    foreach ($row in ($body.Trim() -split "`n")) {
        $key, $ip, $endpoint, $extra = $row -split "`t"
        if ($key -cnotmatch '^[A-Za-z0-9+/]{43}=$' -or $key -ceq $server -or $extra -or
            $ip -notmatch '^10\.85\.35\.([1-9][0-9]{0,2})$' -or
            [int]$Matches[1] -notin 2..254 -or $seen.ContainsValue($ip) -or
            ($endpoint -ne '-' -and $endpoint -notmatch '^(\[[0-9a-f:.]+\]|[0-9.]+):[0-9]{1,5}$')) { throw 'Invalid WireGuard peer' }
        $seen.Add($key, $ip)
        if ($key -ceq $self -or $endpoint -eq '-') { continue }
        if ($endpoint -match '^\[([0-9a-f:]+)\]:([0-9]+)$' -and $localIPv6 -contains $Matches[1]) {
            $endpoint = '127.0.0.1:' + $Matches[2]
        }
        if ($current[$key] -ne "$ip/32") {
            $changes += @('peer', $key, 'allowed-ips', "$ip/32", 'endpoint', $endpoint, 'persistent-keepalive', '25')
        } elseif ($endpoints[$key] -ne $endpoint) {
            $changes += @('peer', $key, 'endpoint', $endpoint)
        }
    }
    if ($seen[$self] -ne $settings.ip) { throw 'Missing local peer in directory' }
    foreach ($key in $current.Keys) {
        if ($key -cne $server -and !$seen.ContainsKey($key)) { $changes += @('peer', $key, 'remove') }
    }
    if ($changes.Count) { Invoke-WireGuard set klwg @changes }
}

if ($Sync) { Sync-Peers; return }

function Install-Tools {
    if ((Test-Path $Wg) -and (Test-Path $Tunnel)) { return }
    if (!$Msi) {
        $Msi = Join-Path $Root 'wireguard-amd64-1.1.1.msi'
        Invoke-WebRequest "https://download.wireguard.com/windows-client/wireguard-amd64-1.1.1.msi" -OutFile $Msi -UseBasicParsing
    }
    $Msi = (Resolve-Path -LiteralPath $Msi).ProviderPath
    $sig = Get-AuthenticodeSignature -FilePath $Msi
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch '^CN=WireGuard LLC,') {
        throw 'Expected an Authenticode-verified WireGuard LLC installer'
    }
    $proc = Start-Process msiexec.exe -Wait -PassThru -ArgumentList "/i `"$Msi`" /qn /norestart DO_NOT_LAUNCH=1"
    if ($proc.ExitCode -ne 0 -or !(Test-Path $Wg)) { throw "WireGuard MSI exit $($proc.ExitCode)" }
}

function Install-Tunnel {
    if ($Join) {
        $code = (Get-Content -LiteralPath $Join -Raw).Trim()
        if ($code -cnotmatch '^KLS1-([A-Za-z0-9+/]+=*)$') { throw 'Use a storage-only invitation' }
        $decoded = [Text.Encoding]::ASCII.GetString([Convert]::FromBase64String($Matches[1]))
        $ip, $server, $private, $domain, $extra = $decoded.Trim() -split "`n"
        if ($extra -or $ip -notmatch '^10\.85\.35\.([1-9][0-9]{0,2})$' -or [int]$Matches[1] -notin 2..254 -or
            $server -notmatch '^[A-Za-z0-9+/]{43}=$' -or $private -notmatch '^[A-Za-z0-9+/]{43}=$' -or
            $domain -notmatch '^[a-zA-Z0-9.-]{1,253}$') { throw 'Invalid invitation' }
        $text = @"
[Interface]
PrivateKey = $private
Address = $ip/24
ListenPort = $ListenPort

[Peer]
PublicKey = $server
AllowedIPs = $Control/32
Endpoint = ${domain}:51885
PersistentKeepalive = 25
"@
        if (Test-Path $Config) {
            if ((Get-Content $Config -Raw).Trim() -cne $text.Trim()) { throw 'Different klwg installation' }
        } elseif (Get-Service -Name $Service -ErrorAction SilentlyContinue) {
            throw 'Refusing to replace unmanaged klwg'
        } else {
            [IO.File]::WriteAllText($Config, $text, [Text.Encoding]::ASCII)
        }
        @{ ip=$ip; server=$server; domain=$domain; port=$ListenPort } | ConvertTo-Json | Set-Content (Join-Path $Root 'node.json') -Encoding ASCII
    }
    if (!(Test-Path $Config)) { throw 'Supply -Join with a storage-only invitation' }
    if (!(Get-Service -Name $Service -ErrorAction SilentlyContinue)) {
        $proc = Start-Process -FilePath $Tunnel -Wait -PassThru -ArgumentList "/installtunnelservice `"$Config`""
        if ($proc.ExitCode -ne 0) { throw 'Could not install klwg tunnel' }
    }
    Start-Service -Name $Service
    $node = Get-Content (Join-Path $Root 'node.json') -Raw | ConvertFrom-Json
    if (!(Get-NetFirewallRule -Name 'KernelLab-WireGuard' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'KernelLab-WireGuard' -DisplayName 'Kernel Lab WireGuard' -Direction Inbound -Action Allow -Protocol UDP -LocalPort $node.port | Out-Null
    }
    $dest = Join-Path $Root 'install-storage.ps1'
    if ($PSCommandPath -ne $dest) { Copy-Item -LiteralPath $PSCommandPath -Destination $dest -Force }
    $action = New-ScheduledTaskAction -Execute "$PSHOME\powershell.exe" -Argument "-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File `"$dest`" -Sync"
    $startup = New-ScheduledTaskTrigger -AtStartup
    $repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $Task -Action $action -Trigger @($startup, $repeat) -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
    for ($i=0; $i -lt 10; $i++) {
        try { Sync-Peers; Write-Output "WireGuard connected at $($node.ip)"; return }
        catch { if ($i -eq 9) { throw }; Start-Sleep -Seconds 2 }
    }
}

function Publish-Share {
    if (!(Test-Path -LiteralPath $Path -PathType Container)) { throw 'Supply an existing directory' }
    $folder = Get-Item -LiteralPath $Path
    if (!$folder.Parent -or ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Use a dedicated directory' }
    $node = Get-Content (Join-Path $Root 'node.json') -Raw | ConvertFrom-Json
    $credentials = (Get-Content -Raw -LiteralPath $CredentialFile) | ConvertFrom-StringData
    $user = $credentials.username
    if ($user -notmatch '^[a-z][a-z0-9_-]{1,19}$' -or $credentials.password.Length -lt 30) { throw 'Use dedicated share credentials' }
    $owner = "Kernel Lab reader for $Share"
    $qualified = "$env:COMPUTERNAME\$user"
    $existing = Get-SmbShare -Name $Share -ErrorAction SilentlyContinue
    $account = Get-LocalUser -Name $user -ErrorAction SilentlyContinue
    if ($account -and $account.Description -ne $owner) { throw 'Account name in use' }
    if ($existing) {
        $rules = @(Get-SmbShareAccess -Name $Share)
        if (!$account -or $existing.Path -ne $folder.FullName -or !$existing.EncryptData -or
            $rules.Count -ne 1 -or $rules[0].AccessRight -ne 'Read' -or $rules[0].AccountName -ne $qualified) {
            throw 'Refusing to replace existing share or ACLs'
        }
    } else {
        if (!$account) {
            $secret = ConvertTo-SecureString $credentials.password -AsPlainText -Force
            New-LocalUser -Name $user -Password $secret -Description $owner -UserMayNotChangePassword -PasswordNeverExpires | Out-Null
        }
        New-SmbShare -Name $Share -Path $folder.FullName -ReadAccess $qualified -EncryptData $true -CachingMode None -FolderEnumerationMode AccessBased | Out-Null
    }
    if (!(Get-NetFirewallRule -Name 'KernelLab-SMB' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'KernelLab-SMB' -DisplayName 'Kernel Lab SMB on WireGuard' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 445 -LocalAddress $node.ip -InterfaceAlias klwg -RemoteAddress 10.85.35.0/24 | Out-Null
    }
    Write-Output "Read-only share //$($node.ip)/$Share"
}

if (!(Test-Path $Root)) { New-Item $Root -Type Directory -Force | Out-Null }
if ((Get-Item $Root).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Invalid settings directory' }
& icacls.exe $Root /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Failed to secure settings directory' }
Install-Tools
Install-Tunnel
if ($Share) { Publish-Share }
