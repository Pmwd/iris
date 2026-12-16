param(
  [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$EnvFile = Join-Path $PSScriptRoot ".env"
$Python = Join-Path $Root ".venv\Scripts\python.exe"

if (-not (Test-Path $EnvFile)) {
  Write-Error "Missing $EnvFile. Copy .env.example to .env and set IRIS_HARNESS_API_KEY first."
  exit 1
}
if (-not (Test-Path $Python)) {
  Write-Error "Missing Python virtualenv at $Python. Run start.bat once or create .venv and install backend[dev]."
  exit 1
}

Get-Content $EnvFile | ForEach-Object {
  $line = $_.Trim()
  if (-not $line -or $line.StartsWith("#")) { return }
  $index = $line.IndexOf("=")
  if ($index -lt 1) { return }
  $name = $line.Substring(0, $index).Trim()
  $value = $line.Substring($index + 1).Trim()
  if ($value.Length -ge 2) {
    $first = $value.Substring(0, 1)
    $last = $value.Substring($value.Length - 1, 1)
    if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
      $value = $value.Substring(1, $value.Length - 2)
    }
  }
  [Environment]::SetEnvironmentVariable($name, $value, "Process")
}

Write-Host "[Iris] Execution backend: $env:IRIS_EXECUTION_BACKEND"
Write-Host "[Iris] Harness model: $env:IRIS_HARNESS_MODEL"
Write-Host "[Iris] Starting http://127.0.0.1:$Port"

Push-Location $Root
try {
  & $Python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port $Port
} finally {
  Pop-Location
}
