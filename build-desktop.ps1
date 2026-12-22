param([switch]$CheckUI, [switch]$Installer)
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    & $python tools/package_worker.py
    if ($LASTEXITCODE) { throw "SDK packaging failed" }
    & $python -m unittest discover -s tests
    if ($LASTEXITCODE) { throw "Python tests failed" }
    go test -count=1 -tags bundled ./...
    if ($LASTEXITCODE) { throw "Desktop tests failed" }
    go vet -tags bundled ./...
    if ($LASTEXITCODE) { throw "Go vet failed" }
    if ($CheckUI) {
        wails build -tags "bundled,uicheck" -skipbindings -o LMConfigUITest.exe
        if ($LASTEXITCODE) { throw "UI test build failed" }
        $start = Get-Date
        $test = Start-Process -FilePath .\build\bin\LMConfigUITest.exe -WindowStyle Hidden -PassThru
        if (-not $test.WaitForExit(90000) -or $test.ExitCode) { throw "UI test failed to exit" }
        $result = Get-Item build/bin/ui-check.txt
        $message = Get-Content -Raw $result.FullName
        if ($result.LastWriteTime -lt $start -or $message -ne 'PASS') { throw "UI check failed. $message" }
    }
    wails build -tags bundled -skipbindings
    if ($LASTEXITCODE) { throw "Desktop build failed" }
    Get-Item build/bin/LMStudioConfig.exe
    if ($Installer) {
        $version = (Get-Content -Raw wails.json | ConvertFrom-Json).info.productVersion
        & $python tools/notices.py dist/NOTICES.txt
        if ($LASTEXITCODE) { throw "Collecting licenses failed" }
        $iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
        if (-not $iscc) { throw "Install Inno Setup 6" }
        & $iscc /Q "/DVersion=$version" packaging\installer.iss
        if ($LASTEXITCODE) { throw "Installer build failed" }
        Get-Item "dist/LMStudioConfig-Setup-$version-windows-x64.exe"
    }
} finally {
    Pop-Location
}
