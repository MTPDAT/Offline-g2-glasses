# Run from Windows PowerShell 5.1 or PowerShell 7. Requires the existing app/models.
[CmdletBinding()]
param(
    [ValidatePattern('^emulator-\d+$')][string]$Serial = 'emulator-5554',
    [ValidateRange(1, 20)][int]$Repetitions = 5,
    [ValidateRange(0, 10)][int]$WarmupRuns = 1,
    [ValidateRange(60, 86400)][int]$TimeoutSeconds = 1800,
    [string]$OutDir
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# In PS 7, handle native exit codes ourselves (especially failed instrumentation).
$PSNativeCommandUseErrorActionPreference = $false

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program failed with exit code $LASTEXITCODE ($($Arguments -join ' '))"
    }
}

function Read-Checked {
    param([string]$Program, [string[]]$Arguments)
    $lines = @(& $Program @Arguments)
    if ($LASTEXITCODE -ne 0) {
        throw "$Program failed with exit code $LASTEXITCODE ($($Arguments -join ' '))"
    }
    return (($lines -join "`n").Trim())
}

$repo = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path 'results' ('android_matrix_' + (Get-Date -Format 'yyyyMMdd_HHmmss'))
}
if (-not [IO.Path]::IsPathRooted($OutDir)) { $OutDir = Join-Path $repo $OutDir }
$out = [IO.Path]::GetFullPath($OutDir)
if (Test-Path -LiteralPath $out) { throw "Output already exists: $out. Choose a new -OutDir." }

$created = $false
Push-Location $repo
try {
    # Current process only; no global PATH or Git configuration changes.
    if (-not $env:JAVA_HOME) { $env:JAVA_HOME = 'C:\Program Files\Android\Android Studio\jbr' }
    if (-not $env:ANDROID_HOME) { $env:ANDROID_HOME = Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
    if (-not (Test-Path (Join-Path $env:JAVA_HOME 'bin\java.exe'))) { throw 'JAVA_HOME does not point to a Java installation.' }
    if (-not (Test-Path (Join-Path $env:ANDROID_HOME 'platform-tools\adb.exe'))) { throw 'ANDROID_HOME does not contain platform-tools\adb.exe.' }
    $env:Path = "$env:JAVA_HOME\bin;$env:ANDROID_HOME\platform-tools;$env:ANDROID_HOME\emulator;$env:Path"
    $adb = (Get-Command adb.exe -CommandType Application | Select-Object -First 1).Source
    $python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
    $git = (Get-Command git.exe -CommandType Application | Select-Object -First 1).Source

    $required = @(
        'scripts/score_metrics.py', 'scripts/latency_metrics.py',
        'scripts/split_benchmark_logs.py', 'scripts/aggregate_benchmarks.py',
        'scripts/plot_android_results.py',
        'scripts/tests/test_latency_metrics.py', 'scripts/tests/test_split_benchmark_logs.py',
        'scripts/tests/test_aggregate_benchmarks.py', 'test_audio/references.csv',
        'G2glasses/gradlew.bat', 'G2glasses/app/libs/sherpa-onnx-1.13.8.aar',
        'G2glasses/app/src/main/assets/model-pt',
        'G2glasses/app/src/androidTest/java/com/example/g2glasses/BenchmarkTest.kt'
    )
    foreach ($path in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $repo $path))) { throw "Missing prerequisite: $path" }
    }
    $refs = Join-Path $repo 'test_audio/references.csv'
    $wavDir = Join-Path $repo 'G2glasses/app/src/main/assets/test'
    $expectedNames = @(1..12 | ForEach-Object { 'tts_{0:00}.wav' -f $_ })
    $actualNames = @(Get-ChildItem -LiteralPath $wavDir -Filter '*.wav' -File | Sort-Object Name | ForEach-Object { $_.Name })
    if (($actualNames -join '|') -cne ($expectedNames -join '|')) { throw 'Expected exactly tts_01.wav through tts_12.wav. Run make_test_wavs.py first.' }
    $refRows = @(Import-Csv -LiteralPath $refs)
    if ($refRows.Count -ne 12 -or ((@($refRows.file | Sort-Object) -join '|') -cne ($expectedNames -join '|'))) { throw 'Reference CSV must match all 12 WAVs exactly.' }
    foreach ($r in $refRows) {
        if ([string]::IsNullOrWhiteSpace($r.reference_source) -or [string]::IsNullOrWhiteSpace($r.reference_english)) { throw "Missing reference text: $($r.file)" }
    }

    if ((Read-Checked -Program $adb -Arguments @('-s',$Serial,'get-state')) -ne 'device') { throw 'Emulator is not connected.' }
    if ((Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','getprop','sys.boot_completed')) -ne '1') { throw 'Emulator has not finished booting.' }
    $abi = Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','getprop','ro.product.cpu.abi')
    if ($abi -notin @('x86_64','arm64-v8a')) { throw "Unsupported ABI: $abi" }
    $deviceLabel = "emulator-$abi"
    $commit = Read-Checked -Program $git -Arguments @('rev-parse','HEAD')
    $branch = Read-Checked -Program $git -Arguments @('branch','--show-current')
    $gitStatus = Read-Checked -Program $git -Arguments @('status','--short')
    $sacrebleuVersion = Read-Checked -Program $python -Arguments @('-c','import sacrebleu; print(sacrebleu.__version__)')
    $matplotlibVersion = Read-Checked -Program $python -Arguments @('-c','import matplotlib; print(matplotlib.__version__)')

    New-Item -ItemType Directory -Path $out | Out-Null
    $created = $true
    $statusPath = Join-Path $out 'matrix_status.txt'
    Set-Content -LiteralPath $statusPath -Value 'RUNNING' -Encoding UTF8
    Write-Host "Results: $out"
    Write-Host 'Checking Python regression tests...'
    Invoke-Checked -Program $python -Arguments @('-m','unittest','discover','-s','scripts/tests','-v')

    # Build and install both APKs to avoid stale instrumentation classes or source/APK mismatch.
    Write-Host 'Building app, unit tests and instrumentation APK...'
    Push-Location (Join-Path $repo 'G2glasses')
    try {
        Invoke-Checked -Program '.\gradlew.bat' -Arguments @(':app:assembleDebug',':app:assembleDebugAndroidTest',':app:testDebugUnitTest')
    } finally { Pop-Location }
    $appApk = Join-Path $repo 'G2glasses/app/build/outputs/apk/debug/app-debug.apk'
    $testApk = Join-Path $repo 'G2glasses/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk'
    foreach ($apk in @($appApk,$testApk)) {
        if (-not (Test-Path -LiteralPath $apk -PathType Leaf)) { throw "Missing APK: $apk" }
    }

    # Verify actual packaged WAVs equal source WAVs and record the APK asset hashes.
    # Use Python for native byte handling, compatible with Windows PowerShell 5.1.
    $assetCode = "import sys,zipfile,pathlib,hashlib,json; z=zipfile.ZipFile(sys.argv[1]); root=pathlib.Path(sys.argv[2]); names=[f'tts_{i:02d}.wav' for i in range(1,13)]; actual=sorted(n for n in z.namelist() if n.startswith('assets/test/') and n.lower().endswith('.wav')); expected=['assets/test/'+n for n in names]; actual==expected or sys.exit('Unexpected WAV assets in APK'); hashes={n:hashlib.sha256(z.read('assets/test/'+n)).hexdigest() for n in names}; all(hashlib.sha256((root/n).read_bytes()).hexdigest()==h for n,h in hashes.items()) or sys.exit('APK WAV differs from source WAV'); pathlib.Path(sys.argv[3]).write_text(json.dumps(hashes,indent=2),encoding='utf-8'); z.close()"
    Invoke-Checked -Program $python -Arguments @('-c',$assetCode,$appApk,$wavDir,(Join-Path $out 'audio_checksums.json'))
    Write-Host 'Installing freshly built APKs (preserving app data)...'
    foreach ($apk in @($appApk,$testApk)) {
        $install = Read-Checked -Program $adb -Arguments @('-s',$Serial,'install','-r','-t',$apk)
        Write-Host $install
        if ($install -notmatch '(?m)^\s*Success\s*$') { throw "APK installation not confirmed: $apk" }
    }
    $runner = 'com.example.g2glasses.test/androidx.test.runner.AndroidJUnitRunner'
    $instrumentations = Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','pm','list','instrumentation')
    if (-not $instrumentations.Contains($runner)) { throw "Instrumentation runner not installed: $runner" }
    $modelDir = '/sdcard/Android/data/com.example.g2glasses/files/parakeet-pt'
    $modelFiles = @('encoder.int8.onnx','decoder.int8.onnx','joiner.int8.onnx','tokens.txt','silero_vad.onnx')
    $remoteFiles = @($modelFiles | ForEach-Object { "$modelDir/$_" })
    $modelListing = Read-Checked -Program $adb -Arguments (@('-s',$Serial,'shell','ls','-l') + $remoteFiles)

    $metadata = [ordered]@{
        recorded_at = (Get-Date -Format o)
        git_commit = $commit
        git_branch = $branch
        git_status_before_run = $gitStatus
        serial = $Serial
        abi = $abi
        device_label = $deviceLabel
        android_api = (Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','getprop','ro.build.version.sdk'))
        android_release = (Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','getprop','ro.build.version.release'))
        android_fingerprint = (Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','getprop','ro.build.fingerprint'))
        guest_cpu_cores = (Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','nproc'))
        guest_meminfo = (Read-Checked -Program $adb -Arguments @('-s',$Serial,'shell','cat','/proc/meminfo'))
        host_processor = $env:PROCESSOR_IDENTIFIER
        host_logical_processors = [Environment]::ProcessorCount
        host_os = [Environment]::OSVersion.VersionString
        powershell_version = $PSVersionTable.PSVersion.ToString()
        adb_version = (Read-Checked -Program $adb -Arguments @('version'))
        python_version = (Read-Checked -Program $python -Arguments @('--version'))
        sacrebleu_version = $sacrebleuVersion
        matplotlib_version = $matplotlibVersion
        engine_order = @('vosk','parakeet')
        warmups_per_engine = $WarmupRuns
        repetitions_per_engine = $Repetitions
        expected_clips_per_batch = 12
        source_language = 'pt'
        target_language = 'en'
        audio_mode = 'unpaced WAV, debug instrumentation'
        app_apk_sha256 = (Get-FileHash -LiteralPath $appApk -Algorithm SHA256).Hash
        test_apk_sha256 = (Get-FileHash -LiteralPath $testApk -Algorithm SHA256).Hash
        references_sha256 = (Get-FileHash -LiteralPath $refs -Algorithm SHA256).Hash
        audio_checksums_file = 'audio_checksums.json'
        parakeet_file_listing = $modelListing
    }
    $metadata | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $out 'environment.json') -Encoding UTF8
    # Record exact current script/source hashes even if the worktree is dirty.
    $hashPaths = @('scripts/run_android_matrix.ps1') + @($required | Where-Object { $_ -like '*.py' -or $_ -like '*.kt' -or $_ -like '*.csv' }) + @(
        'G2glasses/app/src/main/java/com/example/g2glasses/pipeline/TranslationPipeline.kt',
        'G2glasses/app/src/main/java/com/example/g2glasses/pipeline/Metrics.kt'
    )
    $hashPaths | ForEach-Object {
        [pscustomobject]@{ path = $_; sha256 = (Get-FileHash -LiteralPath (Join-Path $repo $_) -Algorithm SHA256).Hash }
    } | Export-Csv -LiteralPath (Join-Path $out 'source_checksums.csv') -NoTypeInformation -Encoding UTF8

    # Raw byte capture: do not pipe adb's UTF-8 metrics through PowerShell 5.1.
    $runCode = "import subprocess,sys; f=open(sys.argv[1],'wb'); result=subprocess.run(sys.argv[3:],stdout=f,stderr=subprocess.STDOUT,timeout=int(sys.argv[2])); f.close(); sys.exit(result.returncode)"
    $logCode = "import subprocess,sys; f=open(sys.argv[3],'wb'); subprocess.run([sys.argv[1],'-s',sys.argv[2],'logcat','-d','-s','Metrics:V'],stdout=f,check=True,timeout=60); f.close()"
    foreach ($engine in @('vosk','parakeet')) {
        Write-Host "`n=== ${engine}: $WarmupRuns warm-up(s), $Repetitions measured batch(es) ==="
        $raw = Join-Path $out "metrics_$engine.txt"
        $runnerLog = Join-Path $out "instrumentation_$engine.txt"
        $batches = Join-Path $out "${engine}_batches"
        $scored = Join-Path $out "${engine}_scored"
        Invoke-Checked -Program $adb -Arguments @('-s',$Serial,'shell','am','force-stop','com.example.g2glasses')
        # Clears emulator Logcat only; use a dedicated test emulator.
        Invoke-Checked -Program $adb -Arguments @('-s',$Serial,'logcat','-c')
        $instrumentArgs = @('-s',$Serial,'shell','am','instrument','-w','-e','class','com.example.g2glasses.BenchmarkTest#runBenchmark','-e','benchmarkEngine',$engine,'-e','benchmarkWarmups',"$WarmupRuns",'-e','benchmarkRepetitions',"$Repetitions",$runner)
        & $python -c $runCode $runnerLog "$TimeoutSeconds" $adb @instrumentArgs
        $instrumentExit = $LASTEXITCODE
        # Save logs even if instrumentation reported a failure.
        Invoke-Checked -Program $python -Arguments @('-c',$logCode,$adb,$Serial,$raw)
        $runnerText = Get-Content -LiteralPath $runnerLog -Raw -Encoding UTF8
        Write-Host $runnerText
        if ($instrumentExit -ne 0 -or $runnerText -notmatch '(?m)^\s*OK \(1 test\)\s*$' -or $runnerText -match 'FAILURES!!!|INSTRUMENTATION_FAILED|INSTRUMENTATION_ABORTED') {
            & $adb -s $Serial shell am force-stop com.example.g2glasses
            throw "Instrumentation failed for $engine. Inspect $runnerLog and $raw."
        }
        Invoke-Checked -Program $python -Arguments @('scripts/split_benchmark_logs.py',$raw,'--engine',$engine,'--warmups',"$WarmupRuns",'--repetitions',"$Repetitions",'--out',$batches)
        $measured = Join-Path $batches 'measured'
        $logs = @(Get-ChildItem -LiteralPath $measured -File -Filter '*.txt')
        if ($logs.Count -ne $Repetitions) { throw "Wrong measured batch count for $engine" }
        for ($i = 1; $i -le $Repetitions; $i++) {
            $runName = 'run{0:00}' -f $i
            $log = Join-Path $measured "$runName.txt"
            if (-not (Test-Path -LiteralPath $log -PathType Leaf)) { throw "Missing measured log: $log" }
            Invoke-Checked -Program $python -Arguments @('scripts/score_metrics.py',$log,'--refs',$refs,'--out',(Join-Path $scored $runName),'--device',$deviceLabel)
        }
    }
    Write-Host "`n=== Aggregate both models ==="
    $aggregateDir = Join-Path $out 'aggregated'
    Invoke-Checked -Program $python -Arguments @('scripts/aggregate_benchmarks.py',$out,'--warmups',"$WarmupRuns",'--repetitions',"$Repetitions",'--out',$aggregateDir)
    foreach ($name in @('clip_trials.csv','caption_trials.csv','run_summary.csv','model_summary.csv','startup_summary.csv','batch_times.csv')) {
        if (-not (Test-Path -LiteralPath (Join-Path $aggregateDir $name) -PathType Leaf)) { throw "Missing aggregated report: $name" }
    }
    $clipRows = @(Import-Csv -LiteralPath (Join-Path $aggregateDir 'clip_trials.csv'))
    if ($clipRows.Count -ne (2 * 12 * $Repetitions)) { throw 'Unexpected measured trial count in aggregate.' }
    Write-Host "`n=== Generate benchmark graphs ==="
    $graphDir = Join-Path $out 'graphs'
    Invoke-Checked -Program $python -Arguments @('scripts/plot_android_results.py',$aggregateDir,'--out',$graphDir)
    $graphs = @(Get-ChildItem -LiteralPath $graphDir -Filter '*.png' -File)
    if ($graphs.Count -ne 10) { throw "Expected 10 benchmark graphs, found $($graphs.Count)" }
    Write-Host "Graphs: $graphDir"
    Set-Content -LiteralPath $statusPath -Value 'COMPLETE' -Encoding UTF8
    Write-Host "`nBENCHMARK MATRIX COMPLETE: $($clipRows.Count) measured clip trials"
    Write-Host "Reports: $aggregateDir"
} catch {
    if ($created) {
        Set-Content -LiteralPath (Join-Path $out 'matrix_status.txt') -Value ("FAILED: " + $_.Exception.Message) -Encoding UTF8
        Write-Warning "Partial results preserved in $out. Use a fresh output directory on retry."
    }
    throw
} finally {
    Pop-Location
}
