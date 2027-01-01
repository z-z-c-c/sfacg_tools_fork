param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('cpu', 'nvidia')]
    [string]$Mode
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility')
$root = Split-Path -Parent $PSScriptRoot
$setup = Join-Path $root '.windows-env'
$environment = Join-Path $setup $Mode
$pythonVersion = '3.12.16'
$uvWheel = 'packages/8e/4f/041b59d2a38807a3e31ef41064cf3e45d2752fe0409d89040d52778049ae/uv-0.13.7-py3-none-win_amd64.whl'
$uvWheelHash = '2835e2ab397d0db86323b9975dce75ecd76aa9cfa0d6a2aea84734aae7f8c9b3'
$packageMirror = 'https://pypi.tuna.tsinghua.edu.cn'
$pythonMirror = 'https://mirrors.ustc.edu.cn/github-release/astral-sh/python-build-standalone/'
$uv = Join-Path $setup 'uv-0.13.7.exe'
$pythonInstall = Join-Path $setup 'python'
$basePython = Join-Path $pythonInstall "cpython-$pythonVersion-windows-x86_64-none\python.exe"
$python = Join-Path $environment 'Scripts\python.exe'
$ready = Join-Path $environment '.ready'
$nvidiaPackages = Join-Path $PSScriptRoot 'windows-nvidia.txt'

function Invoke-ReleaseUv {
    & $uv --no-config @args
    if ($LASTEXITCODE -ne 0) {
        throw "uv $($args[0]) failed with exit code $LASTEXITCODE."
    }
}

function Install-ReleaseUv {
    if (Test-Path -LiteralPath $uv -PathType Leaf) { return }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $download = Join-Path $setup 'uv-0.13.7.download'
    $executable = Join-Path $setup 'uv-0.13.7.pending'
    try {
        foreach ($source in @($packageMirror, 'https://files.pythonhosted.org')) {
            try {
                Write-Host "Downloading uv from $source ..."
                [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                Invoke-WebRequest -UseBasicParsing -Uri "$source/$uvWheel" -OutFile $download -TimeoutSec 120
                if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $uvWheelHash) {
                    throw 'The uv download did not match its SHA-256 checksum.'
                }
                $wheel = [IO.Compression.ZipFile]::OpenRead($download)
                try {
                    $entry = $wheel.Entries | Where-Object { $_.Name -eq 'uv.exe' } | Select-Object -First 1
                    if (-not $entry) { throw 'uv.exe is missing from the wheel.' }
                    [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $executable, $true)
                } finally {
                    $wheel.Dispose()
                }
                Move-Item -LiteralPath $executable -Destination $uv
                return
            } catch {
                Write-Warning $_.Exception.Message
            }
        }
        throw 'Unable to download uv. Check your connection and run the same script again.'
    } finally {
        Remove-Item -LiteralPath $download, $executable -Force -ErrorAction SilentlyContinue
    }
}

Set-Location -LiteralPath $root
if ([Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'This release requires x64 Windows.'
}

New-Item -ItemType Directory -Path $setup -Force | Out-Null
$lock = [IO.File]::Open((Join-Path $setup 'install.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
try {
    $version = @($root, (Get-FileHash -LiteralPath $PSCommandPath).Hash, (Get-FileHash -LiteralPath 'uv.lock').Hash)
    if ($Mode -eq 'nvidia') { $version += (Get-FileHash -LiteralPath $nvidiaPackages).Hash }
    $version = $version -join '|'
    if ((Test-Path -LiteralPath $basePython -PathType Leaf) -and (Test-Path -LiteralPath $python -PathType Leaf) -and
        (Test-Path -LiteralPath $ready -PathType Leaf) -and
        ((Get-Content -LiteralPath $ready -Raw).Trim() -eq $version)) { exit 0 }

    Install-ReleaseUv
    $env:UV_CACHE_DIR = Join-Path $setup 'cache'
    $env:UV_PYTHON_INSTALL_DIR = $pythonInstall
    $env:UV_HTTP_TIMEOUT = '120'
    if (-not (Test-Path -LiteralPath $basePython -PathType Leaf)) {
        Write-Host "Downloading Python $pythonVersion ..."
        try {
            Invoke-ReleaseUv python install $pythonVersion --no-bin --no-registry --mirror $pythonMirror
        } catch {
            Write-Warning 'Python mirror unavailable. Trying Astral.'
            Invoke-ReleaseUv python install $pythonVersion --no-bin --no-registry --mirror 'https://releases.astral.sh/github/python-build-standalone/releases/download'
        }
    }
    if (-not (Test-Path -LiteralPath $basePython -PathType Leaf)) { throw 'The private Python installation is missing.' }

    $requirements = Join-Path $setup "$Mode-requirements.txt"
    $export = @('export', '--locked', '--no-dev', '--extra', 'ocr', '--no-emit-project', '--output-file', $requirements)
    if ($Mode -eq 'nvidia') { $export += @('--no-emit-package', 'onnxruntime') }
    Invoke-ReleaseUv @export --python $basePython --no-python-downloads | Out-Null
    if ($Mode -eq 'nvidia') {
        Add-Content -LiteralPath $requirements -Value (Get-Content -LiteralPath $nvidiaPackages)
    }

    Write-Host "Installing $Mode runtime ..."
    Invoke-ReleaseUv venv --no-project --clear --python $basePython --no-python-downloads $environment
    $sync = @('pip', 'sync', '--require-hashes', '--only-binary', ':all:', '--python', $python, '--no-python-downloads', $requirements)
    try {
        Invoke-ReleaseUv @sync --default-index "$packageMirror/simple/"
    } catch {
        Write-Warning 'Package mirror failed. Trying PyPI.'
        Invoke-ReleaseUv @sync --default-index 'https://pypi.org/simple/'
    }
    & $python -I -B -X utf8 -c "import sys; sys.path.insert(0, '.'); import sfacglib.web; import onnxruntime; import rapidocr"
    if ($LASTEXITCODE -ne 0) { throw 'The downloaded runtime failed its import check.' }
    Set-Content -LiteralPath $ready -Value $version -Encoding UTF8
} finally {
    $lock.Dispose()
}
