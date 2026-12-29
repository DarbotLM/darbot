[CmdletBinding()]
param(
    [string]$OutputRoot,
    [string]$VoiceRoot = $env:GENAID_VOICES_DIR,
    [string]$VibeModelDir = $env:GEN_AUDIO_VIBEVOICE_7B_MODEL,
    [string]$PersonaModelDir = $env:GEN_AUDIO_PERSONAPLEX_MODEL,
    [ValidateSet("both", "vibevoice", "personaplex")]
    [string]$Engine = "both",
    [ValidateSet("auto", "cuda", "cpu")]
    [string]$Backend = "auto",
    [int]$VibeCpuThreads = 0,
    [double]$VibeCpuMemoryGiB = 0,
    [double]$VibeGpuMemoryGiB = 0,
    [int]$VibeDeviceIndex = -1,
    [ValidateSet("auto", "cpu_compute", "streaming_offload")]
    [string]$VibeStrategy = "auto",
    [switch]$Restart,
    [switch]$Preload,
    [switch]$SkipDlmSpeech,
    [switch]$PersistEnvironment
)

$ErrorActionPreference = "Stop"
$mediaRoot = $env:GENAI_MEDIA_ROOT
if (!$mediaRoot) { $mediaRoot = [Environment]::GetEnvironmentVariable('GENAI_MEDIA_ROOT','User') }
if (!$VibeModelDir) { $VibeModelDir = [Environment]::GetEnvironmentVariable('GEN_AUDIO_VIBEVOICE_7B_MODEL','User') }
if (!$PersonaModelDir) { $PersonaModelDir = [Environment]::GetEnvironmentVariable('GEN_AUDIO_PERSONAPLEX_MODEL','User') }
if (!$OutputRoot) {
    if (!$mediaRoot -or ![IO.Path]::IsPathFullyQualified($mediaRoot)) {
        throw 'Set GENAI_MEDIA_ROOT to an absolute media directory or supply -OutputRoot.'
    }
    $OutputRoot = Join-Path $mediaRoot 'audio\gen-audio'
}
if (!$VoiceRoot) {
    $VoiceRoot = if ($mediaRoot) { Join-Path $mediaRoot 'audio\voice-library' } else { Join-Path $OutputRoot 'voice-library' }
}
if ($Engine -ne 'personaplex' -and !$VibeModelDir) { throw 'Set GEN_AUDIO_VIBEVOICE_7B_MODEL or supply -VibeModelDir.' }
if ($Engine -ne 'vibevoice' -and !$PersonaModelDir) { throw 'Set GEN_AUDIO_PERSONAPLEX_MODEL or supply -PersonaModelDir.' }
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RuntimeRoot = Join-Path $RepoRoot "artifacts\runtime\7b"
New-Item -ItemType Directory -Path $RuntimeRoot -Force | Out-Null

function Start-ResidentWorker {
    param(
        [string]$Name,
        [string]$Python,
        [string[]]$Arguments,
        [int]$Port,
        [hashtable]$Environment = @{}
    )
    $taskName = "GenAudio-$Name-7B"
    if ($Restart) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask `
            -TaskName $taskName `
            -Confirm:$false `
            -ErrorAction SilentlyContinue
        $listenerIds = @(
            Get-NetTCPConnection `
                -LocalPort $Port `
                -State Listen `
                -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty OwningProcess -Unique
        )
        foreach ($listenerId in $listenerIds) {
            Stop-Process -Id $listenerId -Force -ErrorAction SilentlyContinue
        }
        if ($listenerIds) {
            Start-Sleep -Seconds 2
        }
    }
    try {
        $existing = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/status" -TimeoutSec 2
        $listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($existing -and $listener) {
            return Get-Process -Id $listener.OwningProcess
        }
    } catch {
    }
    $stdout = Join-Path $RuntimeRoot "$Name.stdout.log"
    $stderr = Join-Path $RuntimeRoot "$Name.stderr.log"
    $env:PYTHONPATH = Join-Path $RepoRoot "src"
    $argumentsJson = ConvertTo-Json -InputObject @($Arguments) -Depth 4 -Compress
    $argumentsBase64 = [Convert]::ToBase64String(
        [Text.Encoding]::UTF8.GetBytes($argumentsJson)
    )
    $environmentBase64 = [Convert]::ToBase64String(
        [Text.Encoding]::UTF8.GetBytes(
            ($Environment | ConvertTo-Json -Depth 4 -Compress)
        )
    )
    $hostScript = Join-Path $PSScriptRoot "run-resident-worker.ps1"
    $commandLine = (
        'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass ' +
        '-File "' + $hostScript + '" ' +
        '-Python "' + $Python + '" ' +
        '-ArgumentsBase64 "' + $argumentsBase64 + '" ' +
        '-EnvironmentBase64 "' + $environmentBase64 + '" ' +
        '-Stdout "' + $stdout + '" ' +
        '-Stderr "' + $stderr + '"'
    )
    $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction `
        -Execute "powershell.exe" `
        -Argument ($commandLine -replace '^powershell\.exe\s+', '') `
        -WorkingDirectory $RepoRoot
    $principal = New-ScheduledTaskPrincipal `
        -UserId $currentUser `
        -LogonType S4U `
        -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval ([TimeSpan]::FromMinutes(1))
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Register-ScheduledTask `
        -TaskName $taskName `
        -Action $action `
        -Principal $principal `
        -Settings $settings | Out-Null
    Start-ScheduledTask -TaskName $taskName
    $process = $null
    $deadline = (Get-Date).AddMinutes(5)
    do {
        Start-Sleep -Milliseconds 500
        $task = Get-ScheduledTask -TaskName $taskName
        if ($task.State -eq "Ready") {
            $info = Get-ScheduledTaskInfo -TaskName $taskName
            if ($info.LastTaskResult -ne 267009) {
                throw "$Name task exited $($info.LastTaskResult); inspect $stderr"
            }
        }
        try {
            $status = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/status" -TimeoutSec 2
            if ($null -ne $status) {
                $listener = Get-NetTCPConnection -LocalPort $Port -State Listen |
                    Select-Object -First 1
                $process = Get-Process -Id $listener.OwningProcess
                $process.Id | Set-Content -LiteralPath (Join-Path $RuntimeRoot "$Name.pid") -Encoding ascii
                return $process
            }
        } catch {
        }
    } while ((Get-Date) -lt $deadline)
    throw "$Name did not publish port $Port"
}

function Load-Resident {
    param([int]$Port, [string]$Name)
    $result = Invoke-RestMethod `
        -Method Post `
        -Uri "http://127.0.0.1:$Port/v1/load" `
        -ContentType "application/json" `
        -Body "{}" `
        -TimeoutSec 1800
    if ($result.loaded -ne $true) {
        throw "$Name did not load: $($result | ConvertTo-Json -Compress)"
    }
}

$VibePython = Join-Path $RepoRoot ".venv-vibevoice-hybrid\Scripts\python.exe"
$PersonaPython = Join-Path $RepoRoot ".venv-personaplex-hybrid\Scripts\python.exe"
$DlmPython = Join-Path $RepoRoot ".venv-dlm-speech\Scripts\dlm-speech.exe"
if ($Engine -in @("both", "vibevoice")) {
    if (
        -not (Test-Path -LiteralPath $VibePython) -or
        -not (Test-Path -LiteralPath (
            Join-Path $RepoRoot ".venv-vibevoice-hybrid\pyvenv.cfg"
        ))
    ) {
        throw "VibeVoice runtime is incomplete; rerun deployment without -SkipRuntimeInstall"
    }
}
$HasCuda = $null -ne (Get-CimInstance Win32_VideoController | Where-Object Name -match "NVIDIA")
if ($Backend -eq "auto") {
    $Backend = if ($HasCuda) { "cuda" } else { "cpu" }
}
if ($Restart) {
    $restartTargets = @()
    if ($Engine -in @("both", "vibevoice")) {
        $restartTargets += @{
            Task = "GenAudio-vibevoice-7B"
            Port = 8996
        }
    }
    if ($Engine -in @("both", "personaplex")) {
        $restartTargets += @{
            Task = "GenAudio-personaplex-7B"
            Port = 8997
        }
    }
    foreach ($target in $restartTargets) {
        Stop-ScheduledTask `
            -TaskName $target.Task `
            -ErrorAction SilentlyContinue
        Unregister-ScheduledTask `
            -TaskName $target.Task `
            -Confirm:$false `
            -ErrorAction SilentlyContinue
        $listenerIds = @(
            Get-NetTCPConnection `
                -LocalPort $target.Port `
                -State Listen `
                -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty OwningProcess -Unique
        )
        foreach ($listenerId in $listenerIds) {
            Stop-Process -Id $listenerId -Force -ErrorAction SilentlyContinue
        }
    }
    if ($restartTargets) {
        Start-Sleep -Seconds 2
    }
}
$cpuRows = @(Get-CimInstance Win32_Processor)
$logicalThreads = [int](($cpuRows | Measure-Object NumberOfLogicalProcessors -Sum).Sum)
$physicalCores = [int](($cpuRows | Measure-Object NumberOfCores -Sum).Sum)
$totalMemoryGiB = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1gb
if ($VibeCpuThreads -eq 0) {
    $VibeCpuThreads = if ($physicalCores -ge 18) {
        [Math]::Min(24, $logicalThreads)
    } else {
        [Math]::Min(32, [Math]::Max(1, $physicalCores))
    }
}
if ($VibeCpuMemoryGiB -eq 0) {
    $VibeCpuMemoryGiB = [Math]::Min(56, [Math]::Floor($totalMemoryGiB * 0.88))
}
if ($VibeCpuThreads -lt 1 -or $VibeCpuThreads -gt $logicalThreads) {
    throw "VibeCpuThreads must be between 1 and $logicalThreads"
}
if ($VibeCpuMemoryGiB -lt 26 -or $VibeCpuMemoryGiB -gt 60) {
    throw "VibeCpuMemoryGiB must be between 26 and 60"
}
if ($VibeStrategy -eq "auto") {
    $VibeStrategy = "cpu_compute"
}
$vibeGpuFreeMiB = 0
if ($Backend -eq "cuda") {
    if (-not (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue)) {
        throw "CUDA backend selected but nvidia-smi.exe is unavailable"
    }
    $gpuRows = @(
        & nvidia-smi.exe `
            --query-gpu=index,memory.free `
            --format=csv,noheader,nounits 2>$null |
            ForEach-Object {
                $parts = $_ -split ",\s*"
                if ($parts.Count -eq 2) {
                    [pscustomobject]@{
                        Index = [int]$parts[0]
                        FreeMiB = [int]$parts[1]
                    }
                }
            }
    )
    if ($VibeDeviceIndex -lt 0) {
        $selectedGpu = $gpuRows | Sort-Object FreeMiB -Descending | Select-Object -First 1
        if (-not $selectedGpu) {
            throw "CUDA backend selected but no NVIDIA device reported free memory"
        }
        $VibeDeviceIndex = $selectedGpu.Index
        $vibeGpuFreeMiB = $selectedGpu.FreeMiB
    } else {
        $selectedGpu = $gpuRows | Where-Object Index -eq $VibeDeviceIndex
        if (-not $selectedGpu) {
            throw "Requested CUDA device $VibeDeviceIndex does not exist"
        }
        $vibeGpuFreeMiB = $selectedGpu.FreeMiB
    }
    if ($VibeGpuMemoryGiB -eq 0) {
        $safeGiB = [Math]::Floor((($vibeGpuFreeMiB / 1024) - 1.5) * 4) / 4
        $VibeGpuMemoryGiB = [Math]::Max(0.5, [Math]::Min(7.0, $safeGiB))
    }
} else {
    $VibeDeviceIndex = 0
    if ($VibeGpuMemoryGiB -eq 0) {
        $VibeGpuMemoryGiB = 4.5
    }
}
if ($VibeGpuMemoryGiB -lt 0.5 -or $VibeGpuMemoryGiB -gt 7.25) {
    throw "VibeGpuMemoryGiB must be between 0.5 and 7.25"
}

$vibeEnvironment = @{
    GEN_AUDIO_VIBEVOICE_CPU_THREADS = [string]$VibeCpuThreads
    GEN_AUDIO_VIBEVOICE_HYBRID_STRATEGY = $VibeStrategy
    GEN_AUDIO_TORCH_INTEROP_THREADS = "1"
    OMP_NUM_THREADS = [string]$VibeCpuThreads
    MKL_NUM_THREADS = [string]$VibeCpuThreads
    OMP_DYNAMIC = "FALSE"
    MKL_DYNAMIC = "FALSE"
    OMP_PROC_BIND = "close"
    OMP_PLACES = "cores"
    KMP_BLOCKTIME = "0"
    KMP_AFFINITY = "granularity=fine,compact,1,0"
    PYTORCH_CUDA_ALLOC_CONF = "max_split_size_mb:128"
}
$personaEnvironment = @{
    GEN_AUDIO_PERSONAPLEX_CACHE_DIR = Join-Path $OutputRoot ".cache\personaplex-voices"
    GEN_AUDIO_PERSONAPLEX_CPU_THREADS = "24"
    GEN_AUDIO_PERSONAPLEX_GPU_LAYERS = "4"
}

$vibe = $null
if ($Engine -in @("both", "vibevoice")) {
    $vibe = Start-ResidentWorker -Name "vibevoice" -Python $VibePython -Port 8996 -Arguments @(
        "-s", "-P", "-B", "-m", "gen_audio.model_workers.service",
        "--engine", "vibevoice",
        "--model-dir", $VibeModelDir,
        "--tokenizer", (Join-Path $VibeModelDir "tokenizer"),
        "--output-root", $OutputRoot,
        "--voice-root", $VoiceRoot,
        "--port", "8996",
        "--device-index", [string]$VibeDeviceIndex,
        "--backend", $Backend,
        "--gpu-memory-gib", [string]$VibeGpuMemoryGiB,
        "--cpu-memory-gib", [string]$VibeCpuMemoryGiB
    ) -Environment $vibeEnvironment
    if ($Preload) {
        Load-Resident -Port 8996 -Name "vibevoice"
    }
}

$persona = $null
if ($Engine -in @("both", "personaplex")) {
    $persona = Start-ResidentWorker -Name "personaplex" -Python $PersonaPython -Port 8997 -Arguments @(
        "-s", "-P", "-B", "-m", "gen_audio.model_workers.service",
        "--engine", "personaplex",
        "--model-dir", $PersonaModelDir,
        "--tokenizer", (Join-Path $PersonaModelDir "tokenizer_spm_32k_3.model"),
        "--output-root", $OutputRoot,
        "--voice-root", $VoiceRoot,
        "--port", "8997",
        "--device-index", "0",
        "--backend", $Backend,
        "--gpu-memory-gib", "5.25",
        "--cpu-memory-gib", "48"
    ) -Environment $personaEnvironment
    if ($Preload) {
        Load-Resident -Port 8997 -Name "personaplex"
    }
}

$dlm = $null
if (-not $SkipDlmSpeech -and $persona) {
    $env:DLM_SPEECH_PERSONAPLEX_DEVICE_PROFILE = "gpu"
    $env:DLM_SPEECH_PERSONAPLEX_GPU_ENABLED = "1"
    $env:DLM_SPEECH_PERSONAPLEX_GPU_URL = "ws://127.0.0.1:8997/api/chat"
    $env:DLM_SPEECH_VIBEVOICE_ENABLED = "0"
    $dlm = Start-Process `
        -FilePath $DlmPython `
        -WorkingDirectory $RepoRoot `
        -RedirectStandardOutput (Join-Path $RuntimeRoot "dlm-speech.stdout.log") `
        -RedirectStandardError (Join-Path $RuntimeRoot "dlm-speech.stderr.log") `
        -PassThru
    $dlm.Id | Set-Content -LiteralPath (Join-Path $RuntimeRoot "dlm-speech.pid") -Encoding ascii
}

if ($PersistEnvironment) {
    $settings = [ordered]@{
        GEN_AUDIO_VIBEVOICE_WORKER_URL = "http://127.0.0.1:8996"
        GEN_AUDIO_PERSONAPLEX_WORKER_URL = "http://127.0.0.1:8997"
        GEN_AUDIO_DLM_SPEECH_URL = "http://127.0.0.1:8999"
        GEN_AUDIO_ARTIFACT_DIR = $OutputRoot
        GENAID_VOICES_DIR = $VoiceRoot
        GEN_AUDIO_VIBEVOICE_SIZE = "7B"
        GEN_AUDIO_VIBEVOICE_7B_MODEL = $VibeModelDir
        GEN_AUDIO_PERSONAPLEX_MODEL_DIR = $PersonaModelDir
    }
    foreach ($entry in $settings.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, "User")
        Set-Item -Path "Env:$($entry.Key)" -Value $entry.Value
    }
}

[ordered]@{
    vibevoice = if ($vibe) { $vibe.Id } else { $null }
    personaplex = if ($persona) { $persona.Id } else { $null }
    dlm_speech = if ($dlm) { $dlm.Id } else { $null }
    vibevoice_url = "http://127.0.0.1:8996"
    personaplex_url = "http://127.0.0.1:8997"
    dlm_speech_url = "http://127.0.0.1:8999"
    output_root = $OutputRoot
    voice_root = $VoiceRoot
    vibe_profile = [ordered]@{
        backend = $Backend
        device_index = $VibeDeviceIndex
        cpu_threads = $VibeCpuThreads
        cpu_memory_gib = $VibeCpuMemoryGiB
        gpu_memory_gib = $VibeGpuMemoryGiB
        hybrid_strategy = $VibeStrategy
    }
} | ConvertTo-Json
