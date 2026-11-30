[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$RunId,
    [string]$RepoRoot,
    [string]$NativeExe,
    [int]$MonitorIntervalSeconds = 25,
    [int]$WorkerRequestTimeoutSeconds = 3500,
    [int]$HttpTimeoutSeconds = 4200
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
if (-not $RepoRoot) {
    $RepoRoot = Join-Path $PSScriptRoot ".."
}
$RepoRoot = (Resolve-Path $RepoRoot).Path
if (-not $NativeExe) {
    $NativeExe = Join-Path $RepoRoot "artifacts\native\GenAudio.Native-runtime\GenAudio.Native.exe"
}
if (-not (Test-Path -LiteralPath $NativeExe)) {
    throw "Native benchmark tool is missing: $NativeExe"
}

$OutputRoot = Join-Path $RepoRoot "outputs"
$VoiceRoot = Join-Path $RepoRoot "voice-library"
$RunDirectory = Join-Path $OutputRoot "generated\cluster-benchmarks\20261124\$RunId"
$MonitorFile = Join-Path $RunDirectory "monitor.jsonl"
$StopFile = Join-Path $RunDirectory "monitor.stop"
$ReceiptsFile = Join-Path $RunDirectory "segment-receipts.json"
$BenchmarkFile = Join-Path $RunDirectory "$($env:COMPUTERNAME.ToLowerInvariant())-benchmark.json"
$FinalWav = Join-Path $RunDirectory "$($env:COMPUTERNAME.ToLowerInvariant())-3minute-vibevoice.wav"
New-Item -ItemType Directory -Path $RunDirectory -Force | Out-Null
Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue

$workerStatus = Invoke-RestMethod `
    -Uri "http://127.0.0.1:8996/v1/status" `
    -TimeoutSec 10
if ($workerStatus.loaded -ne $true -or $workerStatus.engine -ne "vibevoice") {
    throw "VibeVoice is not resident and ready on $env:COMPUTERNAME"
}
$listener = Get-NetTCPConnection `
    -LocalPort 8996 `
    -State Listen `
    -ErrorAction Stop |
    Select-Object -First 1
$workerPid = [int]$listener.OwningProcess
$voiceReference = Get-ChildItem `
    -LiteralPath $VoiceRoot `
    -Recurse `
    -File `
    -Filter "en-Carter_man.wav" `
    -ErrorAction Stop |
    Select-Object -First 1 -ExpandProperty FullName
if (-not $voiceReference) {
    throw "Missing VibeVoice reference WAV below $VoiceRoot"
}

$cpuName = (Get-CimInstance Win32_Processor).Name -join " "
$affinityMask = if ($cpuName -match "12900K") {
    "FFFF"
} else {
    $null
}
$resourcePolicy = [ordered]@{
    priority = "AboveNormal"
    affinity_mask_hex = $affinityMask
    rationale = if ($affinityMask) {
        "Intel 12900K performance-core logical processors 0-15"
    } else {
        "Windows scheduler chooses among the host's homogeneous Xeon logical processors"
    }
}

$scripts = @(
    "Speaker 1: Optimizing Windows speech inference starts at the hardware boundary. The model keeps language computation in host memory while audio codecs and diffusion stay on the selected GPU. Narrow CPU thread affinity avoids scheduler migration, preserves caches, and reduces contention.",
    "Speaker 1: Low-level intrinsics matter only when data reaches them cleanly. Aligned audio buffers, BF16 matrix operations, and contiguous tensors let AVX-512 or AVX2 execute full lanes. One interop thread prevents hidden oversubscription while OpenMP workers handle model math.",
    "Speaker 1: Hybrid placement protects latency and stability together. GPU memory holds the speech codecs and prediction head, while system RAM holds the seven-billion-parameter language model. This prevents model eviction and leaves enough graphics memory for repeated decode chunks.",
    "Speaker 1: On Windows, process priority and affinity are explicit resource contracts. The native manager raises only the VibeVoice worker, pins it to performance cores on heterogeneous Intel hardware, and leaves unrelated services alone. Telemetry confirms that policy every twenty-five seconds.",
    "Speaker 1: The allocator follows measured memory pressure instead of a fixed guess. A bounded split size avoids fragmentation without unsupported CUDA options. Before generation, the scheduler clears stale Gen-Audio tasks and frees exact listener PIDs, never broad process names.",
    "Speaker 1: Speech generation is token-limited, so a long clip is assembled from bounded segments. Each segment finishes inside the worker deadline, publishes atomically, and creates a manifest with duration, hash, runtime settings, and real-time factor. Invalid output is never promoted.",
    "Speaker 1: Native monitoring samples process CPU, working set, handles, threads, host memory, GPU utilization, temperature, and power draw. Windows Performance data is read through PInvoke, while NVIDIA telemetry is bounded and refreshed only at the heartbeat interval.",
    "Speaker 1: For CPU-only systems, the safest acceleration is better locality rather than larger requests. Sixteen physical workers match the 12900K resources, data remains contiguous, and the native scheduler avoids performance-core drift caused by long-running background jobs.",
    "Speaker 1: On Xeon hardware, twenty-four homogeneous threads provided the best measured short-run result. Above-normal process priority helps the resident language model complete each token on time without a hard reservation or starvation of the operating system.",
    "Speaker 1: The benchmark closes the loop between model and host. Every audio segment reports exact sample counts, every heartbeat records machine pressure, and every final WAV is checked as mono 24 kilohertz PCM sixteen before it is accepted as benchmark evidence.",
    "Speaker 1: Low-level optimization is not one magic switch. It is disciplined placement, explicit resource ownership, safe Windows process control, bounded memory, minimal I/O, and measured generation. The strongest design is the one that remains fast, repeatable, and observable.",
    "Speaker 1: This final measured passage verifies sustained inference. Audio is generated on the resident model, decoded in small chunks, written to a local output root, and then concatenated natively. No container, cross-host tensor shard, or hidden remote fallback participates.",
    "Speaker 1: Three-minute optimization benchmark complete."
)

$monitorJob = Start-Job -ScriptBlock {
    param($Exe, $TargetPid, $Output, $StopFile, $Interval, $Affinity)
    $arguments = @(
        "monitor",
        "--pid", [string]$TargetPid,
        "--output", $Output,
        "--stop-file", $StopFile,
        "--interval-seconds", [string]$Interval,
        "--priority", "AboveNormal"
    )
    if ($Affinity) {
        $arguments += @("--affinity-mask-hex", $Affinity)
    }
    & $Exe @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "native monitor exited $LASTEXITCODE"
    }
} -ArgumentList @(
    $NativeExe,
    $workerPid,
    $MonitorFile,
    $StopFile,
    $MonitorIntervalSeconds,
    $affinityMask
)

$receipts = @()
$startedAt = [DateTimeOffset]::UtcNow
$generationStarted = [Diagnostics.Stopwatch]::StartNew()
$generationJob = $null
try {
    for ($index = 0; $index -lt $scripts.Count; $index++) {
        $segmentNumber = $index + 1
        $durationSeconds = if ($index -lt 12) { 15.0 } else { 0.8 }
        $maxNewTokens = [Math]::Floor($durationSeconds * 24000 / 3200)
        $relativeOutput =
            "generated/cluster-benchmarks/20261124/$RunId/segment-{0:D2}.wav" `
            -f $segmentNumber
        $absoluteOutput = Join-Path $OutputRoot (
            $relativeOutput.Replace("/", "\")
        )
        $body = [ordered]@{
            scriptText = $scripts[$index]
            voiceRefs = @($voiceReference)
            output = $relativeOutput.Replace("/", "\")
            maxNewTokens = $maxNewTokens
            maxSeconds = $durationSeconds
            timeoutSeconds = $WorkerRequestTimeoutSeconds
            cfgScale = 1.2
            inferenceSteps = 5
            seed = 20261124 + $segmentNumber
        }
        $bodyJson = $body | ConvertTo-Json -Compress -Depth 8
        $generationJob = Start-Job -ScriptBlock {
            param($BodyJson, $TimeoutSeconds)
            $ProgressPreference = "SilentlyContinue"
            Invoke-RestMethod `
                -Method Post `
                -Uri "http://127.0.0.1:8996/v1/generate" `
                -ContentType "application/json" `
                -Body $BodyJson `
                -TimeoutSec $TimeoutSeconds
        } -ArgumentList @($bodyJson, $HttpTimeoutSeconds)

        $segmentWatch = [Diagnostics.Stopwatch]::StartNew()
        while ($generationJob.State -eq "Running") {
            $telemetry = @(Receive-Job `
                -Job $monitorJob `
                -ErrorAction SilentlyContinue)
            foreach ($sample in $telemetry) {
                [ordered]@{
                    event = "vibe_telemetry"
                    host = $env:COMPUTERNAME
                    run_id = $RunId
                    segment = $segmentNumber
                    segments = $scripts.Count
                    segment_elapsed_s = [Math]::Round(
                        $segmentWatch.Elapsed.TotalSeconds,
                        3
                    )
                    sample = $sample
                } | ConvertTo-Json -Compress -Depth 4 |
                    Write-Output
            }
            if ($monitorJob.State -eq "Failed") {
                Receive-Job -Job $monitorJob -ErrorAction Continue | Out-Null
                throw "Native resource monitor failed"
            }
            Start-Sleep -Seconds $MonitorIntervalSeconds
        }
        $segmentWatch.Stop()
        if ($generationJob.State -ne "Completed") {
            $failure = Receive-Job -Job $generationJob -ErrorAction Continue
            throw "Segment $segmentNumber failed: $($failure | Out-String)"
        }
        $receipt = Receive-Job -Job $generationJob
        Remove-Job -Job $generationJob -Force
        $generationJob = $null
        if ($receipt.ok -ne $true -or $receipt.synthesizedSpeech -ne $true) {
            throw "Segment $segmentNumber did not synthesize speech"
        }
        $manifestPath = [IO.Path]::ChangeExtension($absoluteOutput, ".synth.json")
        $manifest = Get-Content `
            -LiteralPath $manifestPath `
            -Raw `
            -Encoding UTF8 |
            ConvertFrom-Json
        $row = [ordered]@{
            segment = $segmentNumber
            requested_seconds = $durationSeconds
            requested_tokens = $maxNewTokens
            elapsed_s = [Math]::Round($segmentWatch.Elapsed.TotalSeconds, 3)
            output = $absoluteOutput
            manifest = $manifestPath
            duration_s = $manifest.duration_s
            generation_s = $manifest.provenance.timing.generation_seconds
            rtf = $manifest.provenance.timing.real_time_factor
            sha256 = $manifest.sha256
        }
        $receipts += [pscustomobject]$row
        [ordered]@{
            event = "vibe_segment_complete"
            host = $env:COMPUTERNAME
            run_id = $RunId
            segment = $segmentNumber
            segments = $scripts.Count
            duration_s = $row.duration_s
            generation_s = $row.generation_s
            wall_s = $row.elapsed_s
            rtf = $row.rtf
            sha256 = $row.sha256
        } | ConvertTo-Json -Compress -Depth 4 | Write-Output
    }
} finally {
    if ($generationJob) {
        if ($generationJob.State -eq "Running") {
            Stop-Job -Job $generationJob
        }
        Remove-Job -Job $generationJob -Force
    }
    [IO.File]::WriteAllText(
        $StopFile,
        ([DateTimeOffset]::UtcNow.ToString("O") + [Environment]::NewLine)
    )
    if ($monitorJob) {
        Wait-Job -Job $monitorJob -Timeout 40 | Out-Null
        Receive-Job -Job $monitorJob -ErrorAction Continue |
            ForEach-Object { Write-Output $_ }
        Remove-Job -Job $monitorJob -Force
    }
}

$generationStarted.Stop()
if ($receipts.Count -ne $scripts.Count) {
    throw "Benchmark produced $($receipts.Count) of $($scripts.Count) segments"
}
$receipts | ConvertTo-Json -Depth 8 |
    Set-Content -LiteralPath $ReceiptsFile -Encoding UTF8
$inputFiles = $receipts.output -join ";"
$concatJson = & $NativeExe `
    concat `
    --inputs $inputFiles `
    --output $FinalWav `
    --target-seconds 180
if ($LASTEXITCODE -ne 0) {
    throw "Native WAV concatenation failed: $concatJson"
}
$concat = $concatJson | Out-String | ConvertFrom-Json
$segmentGenerationSeconds = ($receipts.generation_s | Measure-Object -Sum).Sum
$segmentAudioSeconds = ($receipts.duration_s | Measure-Object -Sum).Sum
$benchmark = [ordered]@{
    schema_version = "1.0"
    ok = $true
    run_id = $RunId
    engine = "vibevoice"
    host = $env:COMPUTERNAME
    started_at_utc = $startedAt.ToString("O")
    completed_at_utc = [DateTimeOffset]::UtcNow.ToString("O")
    final_wav = $FinalWav
    final_duration_s = $concat.duration_s
    final_sha256 = $concat.sha256
    segment_count = $receipts.Count
    segment_audio_s = $segmentAudioSeconds
    segment_generation_s = $segmentGenerationSeconds
    end_to_end_wall_s = [Math]::Round(
        $generationStarted.Elapsed.TotalSeconds,
        3
    )
    aggregate_rtf = [Math]::Round(
        $segmentGenerationSeconds / $concat.duration_s,
        6
    )
    resource_policy = $resourcePolicy
    monitor_file = $MonitorFile
    receipts_file = $ReceiptsFile
    worker_status = $workerStatus
    receipts = $receipts
}
$benchmark | ConvertTo-Json -Depth 20 |
    Set-Content -LiteralPath $BenchmarkFile -Encoding UTF8
[ordered]@{
    event = "vibe_benchmark_complete"
    host = $env:COMPUTERNAME
    run_id = $RunId
    benchmark = $BenchmarkFile
    wav = $FinalWav
    duration_s = $concat.duration_s
    wall_s = $benchmark.end_to_end_wall_s
    aggregate_rtf = $benchmark.aggregate_rtf
    sha256 = $concat.sha256
} | ConvertTo-Json -Compress -Depth 8 | Write-Output
