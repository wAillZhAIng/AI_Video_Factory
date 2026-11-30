$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$Python = if ($env:STUDIO_PYTHON) { $env:STUDIO_PYTHON } else { "python" }
& $Python -c "import sys; assert sys.version_info >= (3, 12), '需要 Python 3.12 或更高版本'"
if ($LASTEXITCODE -ne 0) { throw "未找到 Python 3.12+，请先安装 Python 3.12 或设置 STUDIO_PYTHON。" }

foreach ($tool in @("node", "npm", "ffmpeg", "ffprobe")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Write-Warning "未在 PATH 中检测到 $tool，请确保已安装并加入环境变量。"
    }
}

foreach ($component in @("factory/backend", "collector", "cutout", "background_engine")) {
    $venvPython = Join-Path $component ".venv\Scripts\python.exe"
    if (-not (Test-Path $venvPython)) {
        Write-Host "创建虚拟环境：$component\.venv"
        & $Python -m venv (Join-Path $component ".venv")
    }
    $req = Join-Path $component "requirements.txt"
    if (Test-Path $req) {
        Write-Host "安装依赖：$req"
        & $venvPython -m pip install --upgrade pip
        & $venvPython -m pip install -r $req
    }
}

Push-Location "factory/frontend"
try {
    Write-Host "安装前端依赖 (npm ci)..."
    npm ci
} finally {
    Pop-Location
}

foreach ($component in @("collector", "background_engine")) {
    $cfg = Join-Path $component "config.yaml"
    $example = Join-Path $component "config.example.yaml"
    if (-not (Test-Path $cfg) -and (Test-Path $example)) {
        Copy-Item $example $cfg
    }
}

foreach ($dir in @(".", "collector", "background_engine", "factory/backend", "factory/frontend")) {
    $envFile = Join-Path $dir ".env"
    $envExample = Join-Path $dir ".env.example"
    if (-not (Test-Path $envFile) -and (Test-Path $envExample)) {
        Copy-Item $envExample $envFile
    }
}

$markerDir = Join-Path $HOME ".config\videoautomation-studio"
New-Item -ItemType Directory -Force -Path $markerDir | Out-Null
Set-Content -Path (Join-Path $markerDir "root") -Value $PSScriptRoot -Encoding UTF8

Write-Host ""
Write-Host "本地依赖安装与模板初始化完成！"
Write-Host "请按 README.md 填写 .env 与 config.yaml 中的 API Key / 影刀 / ChatGPT 对话链接后，双击 start-windows.bat 或运行 python studio.py start。"
