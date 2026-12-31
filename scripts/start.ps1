# Starts the whole app: database (if installed by the README steps), API, two workers and the interface.
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1
# Press Ctrl+C to stop what this script started. The database keeps running.
param(
    [string]$Python = $(if ($env:DOCETL_PYTHON) { $env:DOCETL_PYTHON } else { "$env:LOCALAPPDATA\docetl\venv\Scripts\python.exe" }),
    [int]$Workers = 2
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot
$logs = Join-Path $root "data\logs"
New-Item -ItemType Directory -Force $logs | Out-Null

function Test-Port([int]$Port) {
    foreach ($pair in @("127.0.0.1", [Net.Sockets.AddressFamily]::InterNetwork), @("::1", [Net.Sockets.AddressFamily]::InterNetworkV6)) {
        $tcp = New-Object Net.Sockets.TcpClient $pair[1]
        try {
            $tcp.Connect($pair[0], $Port)
            return $true
        } catch {
        } finally {
            $tcp.Dispose()
        }
    }
    return $false
}

if (-not (Test-Path $Python)) { throw "Python environment not found at $Python. Follow the README setup, or set DOCETL_PYTHON." }
if (-not (Test-Path "$root\.env")) { throw "Copy .env.example to .env and fill it in first." }
if (-not (Test-Path "$root\frontend\node_modules")) { throw "Run 'npm ci' in the frontend folder first." }
foreach ($port in 8000, 5173) { if (Test-Port $port) { throw "Port $port is already in use. Is the app already running?" } }

if (-not (Test-Port 5432)) {
    $db = "$env:LOCALAPPDATA\Programs\PostgreSQL\16\start.cmd"
    if (-not (Test-Path $db)) { throw "PostgreSQL is not running on port 5432. Start it and try again." }
    Write-Host "Starting PostgreSQL..."
    Start-Process $db -WindowStyle Hidden
    for ($i = 0; $i -lt 30 -and -not (Test-Port 5432); $i++) { Start-Sleep 1 }
    if (-not (Test-Port 5432)) { throw "PostgreSQL did not start." }
}

$started = @()
function Start-Part([string]$Name, [string]$File, [string[]]$Arguments, [string]$Folder) {
    Start-Process $File -ArgumentList $Arguments -WorkingDirectory "$root\$Folder" -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput "$logs\$Name.out.log" -RedirectStandardError "$logs\$Name.log"
}
try {
    $api = Start-Part "api" $Python @("-m", "uvicorn", "app.main:create_app", "--factory", "--port", "8000", "--timeout-graceful-shutdown", "2") "backend"
    $started += $api
    # The API applies database migrations, so the workers wait for it.
    for ($i = 0; $i -lt 60 -and -not (Test-Port 8000); $i++) {
        if ($api.HasExited) { throw "The API stopped. See $logs\api.log" }
        Start-Sleep 1
    }
    for ($n = 1; $n -le $Workers; $n++) { $started += Start-Part "worker$n" $Python @("-m", "app.ingest.worker") "backend" }
    $started += Start-Part "ui" "node" @("node_modules\vite\bin\vite.js", "--port", "5173", "--strictPort") "frontend"
    Write-Host "Open http://localhost:5173    (logs: $logs)"
    Write-Host "Press Ctrl+C to stop."
    while ($true) {
        Start-Sleep 2
        foreach ($p in $started) { if ($p.HasExited) { throw "One part stopped (process $($p.Id)). See the logs in $logs" } }
    }
}
finally {
    foreach ($p in $started) { if (-not $p.HasExited) { & taskkill /PID $p.Id /T /F | Out-Null } }
}
