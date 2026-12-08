param(
    [string]$OldFolder,
    [switch]$Plan
)

$ErrorActionPreference = 'Stop'
$taskName = 'LAN Uniqualizer Server'
$settings = Join-Path $env:LOCALAPPDATA 'LAN Uniqualizer Server'
$destination = Join-Path $settings 'app'
$cache = Join-Path $env:LOCALAPPDATA 'LAN Uniqualizer Updates\server'
$stage = $null

function Test-InDirectory([string]$Path, [string]$Directory) {
    $root = $Directory.TrimEnd('\') + '\'
    return $Path.Equals($Directory, [StringComparison]::OrdinalIgnoreCase) -or
           $Path.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)
}

function Resolve-PlainDirectory([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected an ordinary directory: $Path"
    }
    return [IO.Path]::GetFullPath($item.FullName)
}

function Remove-ServerDirectory([string]$Path, [switch]$Managed) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $full = Resolve-PlainDirectory $Path
    if ($Managed) {
        if ($full -notin @($destination, $cache)) { throw "Unexpected managed path: $full" }
    } elseif (-not (Test-Path -LiteralPath (Join-Path $full 'server\server.py') -PathType Leaf) -or
              -not (Test-Path -LiteralPath (Join-Path $full 'start.ps1') -PathType Leaf)) {
        throw "This is not a recognizable LAN Uniqualizer installation: $full"
    }
    if (Test-InDirectory $PSScriptRoot $full) {
        throw "Extract the new ZIP into a different folder before reinstalling: $full"
    }
    $dirs = [Collections.Generic.Queue[string]]::new()
    $dirs.Enqueue($full)
    while ($dirs.Count) {
        foreach ($entry in Get-ChildItem -LiteralPath ($dirs.Dequeue()) -Force) {
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Skipped a folder containing a link or redirected file: $($entry.FullName)"
            }
            if ($entry.PSIsContainer) { $dirs.Enqueue($entry.FullName) }
        }
    }
    Remove-Item -LiteralPath $full -Recurse -Force
}

function Get-ServerListeners {
    Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
}

function Get-ServerCommand([string]$Name, [string]$CommandLine) {
    if ($Name -notmatch '^python(?:w|[0-9.]*)\.exe$') { return }
    $entry = [regex]::Match($CommandLine,
        '(?i)(?:^|\s)(?:"(?<file>[^"]+[\\/]server[\\/]server\.py)"|(?<file>[^"\s]+[\\/]server[\\/]server\.py))(?=\s|$)')
    if (-not $entry.Success) { return }
    $roots = @()
    $data = [regex]::Match($CommandLine,
        '(?i)(?:^|\s)--data(?:=|\s+)(?:"(?<path>[^"]+)"|(?<path>[^"\s]+))(?=\s|$)')
    if ($data.Success -and $data.Groups['path'].Value -match '^[A-Za-z]:[\\/].*[\\/]server[\\/]data[\\/]?$') {
        $roots += Split-Path -Parent (Split-Path -Parent ($data.Groups['path'].Value.TrimEnd('\', '/')))
    }
    $file = $entry.Groups['file'].Value
    if ($file -match '^[A-Za-z]:[\\/]') {
        $roots += Split-Path -Parent (Split-Path -Parent $file)
    }
    return [pscustomobject]@{ Roots = $roots; Line = $CommandLine.Replace('/', '\') }
}

try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $Plan -and -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Right-click reinstall-server.bat and select Run as administrator.'
    }

    $task = $null
    if (-not ($Plan -and $OldFolder)) {
        $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
    }
    $desktop = [Environment]::GetFolderPath('DesktopDirectory')
    $candidates = @($OldFolder)
    if ($task) { $candidates += @($task.Actions | Select-Object -ExpandProperty WorkingDirectory) }
    if ($desktop) { $candidates += (Join-Path $desktop 'lan-uniqualizer-codex-initial-release') }
    if (-not ($Plan -and $OldFolder)) {
        foreach ($listenerId in @(Get-ServerListeners)) {
            $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $listenerId"
            if ($owner) {
                $command = Get-ServerCommand $owner.Name ([string]$owner.CommandLine)
                if ($command) { $candidates += $command.Roots }
            }
        }
    }
    $legacy = foreach ($path in ($candidates | Where-Object { $_ } | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $full = Resolve-PlainDirectory $path
        if ($full -eq $destination -or (Test-InDirectory $full $cache)) { continue }
        if ($full -eq $PSScriptRoot -and $path -ne $OldFolder) { continue }
        if (Test-InDirectory $PSScriptRoot $full) {
            throw "Extract the new ZIP into a different folder before reinstalling: $full"
        }
        if ((Test-Path -LiteralPath (Join-Path $full 'server\server.py') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $full 'start.ps1') -PathType Leaf)) {
            $full
        } elseif ($path -eq $OldFolder) {
            throw "OldFolder is not a recognizable LAN Uniqualizer installation: $full"
        }
    }
    $legacy = @($legacy | Select-Object -Unique)
    $roots = @($legacy) + @($destination, $cache)
    Write-Host "Clean server location: $destination"
    foreach ($path in $legacy) { Write-Host "Old server to remove: $path" }
    if ($Plan) { exit 0 }

    New-Item -ItemType Directory -Path $settings -Force | Out-Null
    $null = Resolve-PlainDirectory $settings
    $stage = Join-Path $settings ('stage-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path (Join-Path $stage 'server') -Force | Out-Null
    foreach ($file in @('VERSION', 'updater.py', 'start.ps1', 'start-server.bat',
                        'install-server-startup.bat', 'README.md', 'server\server.py', 'server\uniqualizer-4.py')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination (Join-Path $stage $file)
    }
    $shell = Join-Path $PSHOME 'powershell.exe'
    & $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $stage 'start.ps1') -Mode Server -CheckOnly
    if ($LASTEXITCODE -ne 0) { throw 'Dependency check failed; the old installation has not been stopped or removed.' }

    if ($task) {
        $wasActive = $task.State -in @('Running', 'Queued')
        Disable-ScheduledTask -InputObject $task | Out-Null
        if ($wasActive) { Stop-ScheduledTask -InputObject $task }
    }
    foreach ($listenerId in @(Get-ServerListeners)) {
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $listenerId"
        if (-not $owner) { continue }
        $command = Get-ServerCommand $owner.Name ([string]$owner.CommandLine)
        $matchesRoot = $command -and ($roots | Where-Object {
            $command.Line.IndexOf($_.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -ge 0
        })
        if (-not $matchesRoot) {
            throw "Port 8765 is used by an unrecognized process (PID $listenerId). No files were removed."
        }
        Stop-Process -Id $listenerId -ErrorAction Stop
    }
    for ($attempt = 0; $attempt -lt 20 -and @(Get-ServerListeners).Count; $attempt++) {
        Start-Sleep -Milliseconds 250
    }
    if (@(Get-ServerListeners).Count) { throw 'Port 8765 did not become available. No files were removed.' }
    if ($task) { Unregister-ScheduledTask -InputObject $task -Confirm:$false }

    Remove-ServerDirectory $destination -Managed
    Remove-ServerDirectory $cache -Managed
    foreach ($path in $legacy) {
        try {
            Remove-ServerDirectory $path
        } catch {
            Write-Warning "Could not fully remove $path. Close any window using that folder: $($_.Exception.Message)"
        }
    }
    Move-Item -LiteralPath $stage -Destination $destination
    $stage = $null
    & $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $destination 'start.ps1') -Mode Server -InstallStartup
    exit $LASTEXITCODE
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
} finally {
    if ($stage -and (Test-Path -LiteralPath $stage -PathType Container)) {
        try {
            $fullStage = Resolve-PlainDirectory $stage
            if ((Split-Path -Parent $fullStage) -eq $settings -and (Split-Path -Leaf $fullStage) -match '^stage-[0-9a-f]{32}$') {
                Remove-Item -LiteralPath $fullStage -Recurse -Force
            }
        } catch {
            Write-Warning "Could not clean staging folder: $($_.Exception.Message)"
        }
    }
}
