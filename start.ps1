param(
    [Parameter(Mandatory)]
    [ValidateSet('Client', 'Server')]
    [string]$Mode,
    [switch]$CheckOnly,
    [switch]$InstallStartup,
    [switch]$RunAtStartup,
    [switch]$StartupWorker,
    [string]$InstallationRoot,
    [string]$SettingsDirectory = (Join-Path $env:LOCALAPPDATA 'LAN Uniqualizer Server')
)

$ErrorActionPreference = 'Stop'
if (-not $InstallationRoot) { $InstallationRoot = $PSScriptRoot }

function Update-Path {
    $env:Path = @(
        $env:Path
        [Environment]::GetEnvironmentVariable('Path', 'Machine')
        [Environment]::GetEnvironmentVariable('Path', 'User')
        (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links')
        (Join-Path $env:ProgramFiles 'WinGet\Links')
    ) -join ';'
}

function Find-Python {
    $ErrorActionPreference = 'Continue'
    $probe = 'import sys; assert sys.version_info >= (3, 12); print(sys.executable)'
    if ($Mode -eq 'Client') {
        $probe = 'import tkinter, _tkinter; ' + $probe
    }
    foreach ($command in @(Get-Command python.exe, py.exe -All -ErrorAction SilentlyContinue)) {
        if ($command.Name -eq 'python.exe' -and $command.Source -like '*\Microsoft\WindowsApps\python.exe') {
            continue
        }
        try {
            $executable = & $command.Source -c $probe 2>$null
        } catch {
            continue
        }
        if ($LASTEXITCODE -eq 0 -and $executable -and (Test-Path -LiteralPath $executable -PathType Leaf)) {
            return $executable
        }
    }
    foreach ($root in @(
        'HKCU:\Software\Python\PythonCore',
        'HKLM:\Software\Python\PythonCore',
        'HKLM:\Software\WOW6432Node\Python\PythonCore'
    )) {
        foreach ($entry in Get-ChildItem -LiteralPath $root -ErrorAction SilentlyContinue) {
            $install = Get-Item -LiteralPath ($entry.PSPath + '\InstallPath') -ErrorAction SilentlyContinue
            if ($install) {
                $directory = $install.GetValue('')
                if ($directory) {
                    $candidate = Join-Path $directory 'python.exe'
                    if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                        $executable = & $candidate -c $probe 2>$null
                        if ($LASTEXITCODE -eq 0) { return $executable }
                    }
                }
            }
        }
    }
}

function Install-Dependency([string]$Package) {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        throw 'WinGet is unavailable. Install Microsoft App Installer or install the dependency manually.'
    }
    Write-Host "Installing $Package..."
    & winget.exe install --id $Package --exact --source winget --silent --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) {
        throw "WinGet failed to install $Package (exit $LASTEXITCODE)."
    }
    Update-Path
}

function Test-FFmpeg {
    return [bool]((Get-Command ffmpeg.exe -ErrorAction SilentlyContinue) -and
                  (Get-Command ffprobe.exe -ErrorAction SilentlyContinue))
}

function Start-ServerDispatcher {
    $baseVersion = [version](Get-Content -LiteralPath (Join-Path $InstallationRoot 'VERSION') -Raw).Trim()
    $versions = Join-Path $env:LOCALAPPDATA 'LAN Uniqualizer Updates\server'
    while ($true) {
        $selected = Join-Path $InstallationRoot 'start.ps1'
        $selectedVersion = $baseVersion
        foreach ($folder in Get-ChildItem -LiteralPath $versions -Directory -ErrorAction SilentlyContinue) {
            $candidate = [version]'0.0.0'
            if ([version]::TryParse($folder.Name, [ref]$candidate) -and $candidate -gt $selectedVersion -and
                (Test-Path -LiteralPath (Join-Path $folder.FullName 'start.ps1') -PathType Leaf)) {
                $selected = Join-Path $folder.FullName 'start.ps1'
                $selectedVersion = $candidate
            }
        }
        & (Join-Path $PSHOME 'powershell.exe') -NoProfile -NonInteractive -ExecutionPolicy Bypass `
            -File $selected -Mode Server -RunAtStartup -StartupWorker -InstallationRoot $InstallationRoot `
            -SettingsDirectory $SettingsDirectory | Out-Host
        if ($LASTEXITCODE -ne 75) { return $LASTEXITCODE }
    }
}

function Install-ServerStartup([string]$TokenFile) {
    $taskName = 'LAN Uniqualizer Server'
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Right-click install-server-startup.bat and select Run as administrator.'
    }
    $secret = Read-Host 'Enter the fixed client access key (blank keeps the existing key)' -AsSecureString
    $buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
    try {
        $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer)
    }
    if ($token -and $token -notmatch '^[a-zA-Z0-9_-]{8,128}$') {
        throw 'Use 8-128 letters, digits, underscores or hyphens for the key.'
    }
    if (-not $token -and -not (Test-Path -LiteralPath $TokenFile -PathType Leaf)) {
        throw 'Enter a key to configure server startup.'
    }
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
    if ($task -and $task.State -eq 'Running') {
        Stop-ScheduledTask -InputObject $task
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            if (-not (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)) {
                break
            }
            Start-Sleep -Milliseconds 250
        }
    }
    if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
        throw 'Port 8765 is in use. Close the existing server window and rerun the installer.'
    }
    if ($token) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $TokenFile) -Force | Out-Null
        [IO.File]::WriteAllText($TokenFile, $token, [Text.Encoding]::ASCII)
    }
    $env:UNIQUALIZER_TOKEN = (Get-Content -LiteralPath $TokenFile -Raw).Trim()

    $action = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') `
        -Argument ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -Mode Server -RunAtStartup -SettingsDirectory "{1}"' -f $PSCommandPath, $SettingsDirectory) `
        -WorkingDirectory $PSScriptRoot
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $account = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType S4U -RunLevel Limited
    $options = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $action -Trigger $trigger `
        -Principal $account -Settings $options -Force | Out-Null
    $ruleName = 'LAN-Uniqualizer-Server-8765'
    if (-not (Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name $ruleName -DisplayName $taskName -Direction Inbound -Action Allow `
            -Protocol TCP -LocalPort 8765 -Profile Private -RemoteAddress LocalSubnet | Out-Null
    }
    Start-ScheduledTask -TaskName $taskName -TaskPath '\'
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        try {
            $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/v1/health' -TimeoutSec 2 `
                -Headers @{ Authorization = ('Bearer ' + $env:UNIQUALIZER_TOKEN) }
            if ($health.version -eq 1) {
                if ($health.update_checked -or $attempt -eq 19 -or -not $health.updates_enabled) {
                    Write-Host 'The server is running and will start automatically when Windows boots.'
                    if ($health.update_checked -and -not $health.update_error) {
                        Write-Host "GitHub update check passed. Server version: $($health.server_version)."
                    } else {
                        Write-Warning "GitHub update check has not succeeded yet. $($health.update_error)"
                    }
                    return
                }
                Start-Sleep -Seconds 1
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    throw 'Startup is registered, but the server did not respond. Check the task and server-startup.log.'
}

try {
    if ($RunAtStartup -and -not $StartupWorker) {
        exit (Start-ServerDispatcher)
    }
    Update-Path
    $python = Find-Python
    if (-not $python) {
        if ($RunAtStartup) { throw 'Python is unavailable. Rerun the startup installer.' }
        Install-Dependency 'Python.Python.3.13'
        $python = Find-Python
        if (-not $python) {
            throw 'Python 3.12+ was not found after installation. The client also requires Tkinter.'
        }
    }
    Write-Host "Python: $python"

    if ($Mode -eq 'Client') {
        if ($CheckOnly) { exit 0 }
        $pythonWindowed = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
        $clientArguments = '"{0}" client' -f (Join-Path $PSScriptRoot 'updater.py')
        if (Test-Path -LiteralPath $pythonWindowed -PathType Leaf) {
            Start-Process -FilePath $pythonWindowed -ArgumentList $clientArguments
        } else {
            Start-Process -FilePath $python -ArgumentList $clientArguments -WindowStyle Hidden
        }
        exit 0
    }

    if (-not (Test-FFmpeg)) {
        if ($RunAtStartup) { throw 'FFmpeg is unavailable. Rerun the startup installer.' }
        Install-Dependency 'Gyan.FFmpeg'
        if (-not (Test-FFmpeg)) {
            throw 'FFmpeg or ffprobe was not found after installation. Check PATH.'
        }
    }
    $launcher = Join-Path $PSScriptRoot 'updater.py'
    if ($CheckOnly) {
        & $python $launcher server --check-encoder
        exit $LASTEXITCODE
    }

    $settings = $SettingsDirectory
    $tokenFile = Join-Path $settings 'token.txt'
    $serverData = Join-Path $InstallationRoot 'server\data'
    if ($InstallStartup) {
        Install-ServerStartup $tokenFile
        exit 0
    }
    if ($RunAtStartup) {
        $env:UNIQUALIZER_TOKEN = (Get-Content -LiteralPath $tokenFile -Raw).Trim()
        $env:LAN_UNIQUALIZER_SCHEDULED_RESTART = '1'
        & $python -u $launcher server --host 0.0.0.0 --data $serverData `
            --startup-log (Join-Path $settings 'server-startup.log')
        exit $LASTEXITCODE
    }
    if (-not $env:UNIQUALIZER_TOKEN) {
        if (-not (Test-Path -LiteralPath $tokenFile -PathType Leaf)) {
            New-Item -ItemType Directory -Path $settings -Force | Out-Null
            $token = & $python -c 'import secrets; print(secrets.token_urlsafe(32))'
            if ($LASTEXITCODE -ne 0 -or -not $token) { throw 'Could not generate the access key.' }
            try {
                $file = [IO.File]::Open($tokenFile, [IO.FileMode]::CreateNew)
                try {
                    $bytes = [Text.Encoding]::ASCII.GetBytes($token)
                    $file.Write($bytes, 0, $bytes.Length)
                } finally {
                    $file.Dispose()
                }
            } catch [IO.IOException] {
                if (-not (Test-Path -LiteralPath $tokenFile -PathType Leaf)) { throw }
            }
        }
        $env:UNIQUALIZER_TOKEN = (Get-Content -LiteralPath $tokenFile -Raw).Trim()
    }
    Write-Host "Client access key: $env:UNIQUALIZER_TOKEN"
    Write-Host 'Use http://<server-LAN-IP>:8765 on each client.'
    & $python $launcher server --host 0.0.0.0 --data $serverData
    exit $LASTEXITCODE
} catch {
    if ($RunAtStartup) {
        $_.Exception.Message | Set-Content -LiteralPath (Join-Path $SettingsDirectory 'server-startup.log') -Encoding UTF8
    }
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
