param([string]$Repo = "C:\Users\mumuj\Documents\lambda", [int]$Build = 1)
$python = Join-Path $Repo ".venv\Scripts\python.exe"
$exe = Join-Path $Repo ".tmpcheck\nested_probe_$Build.exe"
Push-Location $Repo
& $python lambda.py tests/programs/nth_prime_parallel.lambda -o $exe 2>$null | Out-Null
Pop-Location
$sw = [System.Diagnostics.Stopwatch]::StartNew()
& $exe 2>$null | Out-Null
$sw.Stop()
Write-Host ("nested_first={0:N3}s" -f $sw.Elapsed.TotalSeconds)
$sw = [System.Diagnostics.Stopwatch]::StartNew()
& $exe 2>$null | Out-Null
$sw.Stop()
Write-Host ("nested_second={0:N3}s" -f $sw.Elapsed.TotalSeconds)
