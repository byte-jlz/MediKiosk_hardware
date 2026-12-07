# =====================================================================
# start_sim.ps1 - run the WHOLE kiosk on this laptop, like the Pi does,
# with fake sensors - and delete everything it made when you stop it.
#
#   cd C:\Users\User\Desktop\MediKiosk_hardware
#   powershell -ExecutionPolicy Bypass -File sim\start_sim.ps1
#
# Opens one window per program (same programs as start_kiosk.sh on the Pi):
#   Mosquitto, 1 Agent (SIMULATE=1), 2 Edge, 3 Sender, 4 Backup, 5 Website
#
# It can NOT affect the real kiosk on the Pi:
#   - kiosk ID K-SIM (the Pi is K-01): its own MQTT topics, its own EMQX login,
#     its own client ID - it never kicks the Pi off EMQX
#   - its own database + backup folder: C:\Users\User\medikiosk-sim
#   - its own Mosquitto on this laptop (localhost) - nothing goes to the Pi
#
# When you press Enter in THIS window, it stops every window it opened and
# runs sim\sim_cleanup.py: deletes C:\Users\User\medikiosk-sim and (if you
# give MONGO_URI) the K-SIM visits in MongoDB. The Pi's K-01 data is never touched.
#
# Options:  -Fast        fake readings take seconds instead of the real time
#           -KeepData    stop the windows but do NOT delete anything
#           -FakeCloud   also open sim\fake_cloud.py: a stand-in cloud with demo patients, so QR login
#                        (checked by the edge, from its own patient list) can be tried before the real
#                        backend has GET /api/kiosk/patients. Type 'list' in its window to see the codes.
#           -FromMongo   like -FakeCloud, but with the REAL patients, read-only from MongoDB, so the
#                        phone app's QR code works. Its window asks for the connection string (hidden,
#                        never saved). Nothing is ever written to MongoDB. Skip the EMQX question, so
#                        the simulated visits stay on this laptop.
#
# One-time: register kiosk K-SIM in the staff console; add an EMQX login K-SIM;
#           in medi-kiosk-frontend\.env set  VITE_KIOSK_ID=K-SIM
# =====================================================================
param([switch]$Fast, [switch]$KeepData, [switch]$FakeCloud, [switch]$FromMongo)
if ($FromMongo) { $FakeCloud = $true }

$ErrorActionPreference = "Stop"
$Kiosk  = "K-SIM"
$HW     = Split-Path -Parent $PSScriptRoot                     # ...\MediKiosk_hardware
# the kiosk website: the medi-kiosk-frontend folder NEXT TO MediKiosk_hardware (wherever the two are)
$FE     = Join-Path (Split-Path -Parent $HW) "medi-kiosk-frontend"
if (-not (Test-Path $FE)) { $FE = Join-Path $env:USERPROFILE "Desktop\medi-kiosk-frontend" }   # older layout
$SimDir = Join-Path $env:USERPROFILE "medikiosk-sim"
$Py     = Join-Path $HW "venv\Scripts\python.exe"
$MosquittoExe  = "C:\Program Files\mosquitto\mosquitto.exe"
$MosquittoConf = Join-Path $FE "mosquitto\medikiosk.conf"

function Say($msg) { Write-Host "[start_sim] $msg" }
function Stop-Sim($msg) { Write-Host "[start_sim] $msg" -ForegroundColor Red; exit 1 }

# ---------------- checks: refuse anything that could mix with the real kiosk
if ($env:OS -ne "Windows_NT") { Stop-Sim "this simulation is for the Windows laptop only - on the Pi use start_kiosk.sh" }
if (-not (Test-Path $Py)) { Stop-Sim "hardware venv not found: $Py" }
if (-not (Test-Path $FE)) { Stop-Sim "frontend folder not found: $FE" }
$envFile = Join-Path $FE ".env"
$feKiosk = $null
if (Test-Path $envFile) {
    $line = Select-String -Path $envFile -Pattern '^\s*VITE_KIOSK_ID\s*=\s*(\S+)' | Select-Object -First 1
    if ($line) { $feKiosk = $line.Matches[0].Groups[1].Value }
}
if ($feKiosk -ne $Kiosk) {
    Stop-Sim "medi-kiosk-frontend\.env must say VITE_KIOSK_ID=$Kiosk (it says '$feKiosk'). Fix it, then run this again."
}
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
           Where-Object { $_.CommandLine -match 'kiosk_agent\.py|edge_service\.py|sync_worker\.py|save_readings\.py' }
if ($running) { Stop-Sim "kiosk programs are already running on this laptop - close those windows first." }

New-Item -ItemType Directory -Force -Path $SimDir | Out-Null

# ---------------- settings every window inherits (only for this simulation)
$env:KIOSK_ID = $Kiosk
$env:SIMULATE = "1"
if ($Fast) { $env:SIM_FAST = "1" } else { Remove-Item Env:SIM_FAST -ErrorAction SilentlyContinue }
$env:LIVE = "0"                                                # no idle sensor feed needed
$env:BACKUP_DIR = Join-Path $SimDir "backup"
$env:MEDIKIOSK_SIM_DIR = $SimDir
$env:PYTHONUNBUFFERED = "1"

# EMQX login for the Sender (K-SIM). Leave the address empty to skip the Sender.
Say "EMQX Cloud for the Sender - press Enter to skip (visits then stay on the laptop)"
$brokerHost = Read-Host "  EMQX address (xxxx.emqxsl.com)"
$startSender = $false
if ($brokerHost) {
    $sec = Read-Host "  password of the EMQX login $Kiosk" -AsSecureString
    $env:MEDIKIOSK_BROKER_HOST = $brokerHost.Trim()
    $env:MEDIKIOSK_BROKER_PORT = "8883"
    $env:MEDIKIOSK_BROKER_TLS = "1"
    $env:MEDIKIOSK_BROKER_USERNAME = $Kiosk
    $env:MEDIKIOSK_BROKER_PASSWORD = [System.Net.NetworkCredential]::new("", $sec).Password
    $startSender = $true
}

# -FakeCloud: the patient list for QR login comes from sim\fake_cloud.py on this laptop. The Sender runs
# (it downloads that list); without an EMQX address its visit uploads go to the local Mosquitto, where
# nobody acks them, so the visits simply stay on the laptop - same as without the Sender.
if ($FakeCloud) {
    $env:MEDIKIOSK_API_URL = "http://127.0.0.1:8799"
    $env:MEDIKIOSK_KIOSK_KEY = "sim-kiosk-key"
    $startSender = $true
} else {
    Remove-Item Env:MEDIKIOSK_API_URL, Env:MEDIKIOSK_KIOSK_KEY -ErrorAction SilentlyContinue
}

# -FromMongo: ask for the connection string HERE (this prompt accepts paste; it is hidden and never saved).
# Only the Fake cloud window gets it, and it is removed from this window right after (see below), so
# no other window - and NOT sim_cleanup.py at the end - can use it.
$mongoUri = $null; $mongoDb = $null
if ($FromMongo) {
    Say "MongoDB for the REAL patients (read-only) - paste the connection string (mongodb+srv://...)"
    $secMongo = Read-Host "  MongoDB connection string (hidden)" -AsSecureString
    $mongoUri = [System.Net.NetworkCredential]::new("", $secMongo).Password.Trim()
    if (-not $mongoUri) { Stop-Sim "no connection string given - run again and paste it (right-click or Ctrl+V), then Enter" }
    $mongoDb = (Read-Host "  database name [db-test]").Trim()
    if (-not $mongoDb) { $mongoDb = "db-test" }
}

# ---------------- open the windows
$procs = @()
function Open-Window($title, $workDir, $command) {
    $full = "`$Host.UI.RawUI.WindowTitle = '$title'; Set-Location '$workDir'; Write-Host '=== $title ==='; $command"
    $p = Start-Process powershell -PassThru -ArgumentList @("-NoExit", "-ExecutionPolicy", "Bypass", "-Command", $full)
    $script:procs += $p
    Say "started $title"
}

$listening = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $_.LocalPort })
if ($listening -contains 1883) {
    if ($listening -contains 9001) { Say "Mosquitto is already running (1883 + 9001) - using it" }
    else { Stop-Sim "port 1883 is taken but 9001 (websockets) is not - run 'net stop mosquitto' in an ADMIN PowerShell, then try again" }
} else {
    if (-not (Test-Path $MosquittoExe)) { Stop-Sim "Mosquitto not found: $MosquittoExe" }
    Open-Window "Mosquitto (simulation)" $HW "& '$MosquittoExe' -c '$MosquittoConf' -v"
    Start-Sleep -Seconds 2
}

Open-Window "1 Agent (SIMULATED sensors, $Kiosk)" $HW "& '$Py' agent\kiosk_agent.py"
Start-Sleep -Seconds 3
if ($FromMongo) {
    $env:MONGO_URI = $mongoUri; $env:MONGO_DB = $mongoDb                  # only for the window opened next
    Open-Window "Fake cloud (REAL patients, read-only from MongoDB)" $HW "& '$Py' sim\fake_cloud.py --from-mongo"
    Remove-Item Env:MONGO_URI, Env:MONGO_DB -ErrorAction SilentlyContinue  # the other windows never get it
    $mongoUri = $null; $secMongo = $null
    Say "QR login works after the Fake cloud window says 'synced' (the first sync needs internet)"
    Start-Sleep -Seconds 1
} elseif ($FakeCloud) {
    Open-Window "Fake cloud (patients for QR login)" $HW "& '$Py' sim\fake_cloud.py"
    Start-Sleep -Seconds 1
}
Open-Window "2 Edge ($Kiosk)" $HW "& '$Py' edge\edge_service.py edge\edge_config.sim.json"
if ($startSender) {
    $to = @(); if ($brokerHost) { $to += "EMQX" }; if ($FakeCloud) { $to += "patients from fake cloud" }
    Open-Window "3 Sender ($Kiosk -> $($to -join ', '))" $HW "& '$Py' edge\sync_worker.py edge\edge_config.sim.json"
} else {
    Say "3 Sender NOT started (no EMQX address) - visits stay in $SimDir"
}
Open-Window "4 Backup ($Kiosk)" $HW "& '$Py' agent\save_readings.py"
if ($FakeCloud) {
    # the website's ONLINE QR login goes to the fake cloud too (not the real backend in .env)
    $env:VITE_API_BASE_URL = "http://127.0.0.1:8799"
    Open-Window "5 Website (online login -> fake cloud)" $FE "npm run dev"
    Remove-Item Env:VITE_API_BASE_URL -ErrorAction SilentlyContinue
} else {
    Open-Window "5 Website" $FE "npm run dev"
}

# the password is only needed by the Sender window, which already has it
Remove-Item Env:MEDIKIOSK_BROKER_PASSWORD -ErrorAction SilentlyContinue

Say ""
Say "SIMULATION RUNNING as kiosk $Kiosk - open http://localhost:5173/kiosk"
Say "Data goes to $SimDir (and to the staff dashboard as $Kiosk if the Sender runs)."
if ($FromMongo) { Say "QR login: use the phone app's QR code. Turn the internet off only AFTER the Fake cloud says 'synced'." }
elseif ($FakeCloud) { Say "QR login: type 'list' in the Fake cloud window to see each patient's code (ready within ~60 s)." }
Say ""
Read-Host "[start_sim] press Enter here to STOP the simulation" | Out-Null

# ---------------- stop every window this script opened (and their child programs)
$ErrorActionPreference = "Continue"                             # a window that is already closed is fine
foreach ($p in $procs) {
    if (-not $p.HasExited) { & taskkill /PID $p.Id /T /F 2>$null | Out-Null }
}
Say "all simulation windows stopped"
Start-Sleep -Seconds 2                                          # let Windows release the database file

if ($KeepData) {
    Say "-KeepData: nothing deleted (data is in $SimDir). Clean up later: & '$Py' sim\sim_cleanup.py"
    exit 0
}

# ---------------- delete what the simulation made
Say "Paste MONGO_URI to also delete the $Kiosk visits in MongoDB (Enter = only the laptop folder)"
$secUri = Read-Host "  MONGO_URI" -AsSecureString
$uri = [System.Net.NetworkCredential]::new("", $secUri).Password
if ($uri) {
    $env:MONGO_URI = $uri
    if (-not $env:MONGO_DB) { $env:MONGO_DB = Read-Host "  MONGO_DB (Enter = db-test)"; if (-not $env:MONGO_DB) { $env:MONGO_DB = "db-test" } }
    & $Py (Join-Path $HW "sim\sim_cleanup.py")
    Remove-Item Env:MONGO_URI -ErrorAction SilentlyContinue
} else {
    & $Py (Join-Path $HW "sim\sim_cleanup.py") --local-only
}
