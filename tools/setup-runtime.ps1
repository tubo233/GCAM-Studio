param(
    [string]$Python = 'python',
    [string]$Rscript = 'Rscript',
    [string]$ProxyUri,
    [switch]$SkipNode,
    [switch]$SkipR
)
$ErrorActionPreference = 'Stop'
$studioRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $studioRoot

function Invoke-Download([string]$Target, [string]$Program, [string[]]$Arguments) {
    $proxyArgs = @()
    if ($ProxyUri) { $proxyArgs = @('--proxy', $ProxyUri) }
    & $venvPython -X utf8 -m tools.download_proxy @proxyArgs $Target $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Download/install failed: $Program" }
}

& $Python -m venv runtime/venv
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or newer is required.' }
$venvPython = Join-Path $studioRoot 'runtime/venv/Scripts/python.exe'
$pipIndex = if ($env:PIP_INDEX_URL) { $env:PIP_INDEX_URL } else { 'https://pypi.org/simple/' }
Invoke-Download $pipIndex $venvPython @('-m','pip','install','--retries','0','--timeout','20','-r','backend/requirements-dev.txt')
if (-not $SkipNode) { Invoke-Download 'https://registry.npmjs.org/' 'npm.cmd' @('ci','--include=dev','--bin-links=true','--fetch-retries=0','--fetch-timeout=20000') }
if (-not $SkipR) {
    $rCode = 'dir.create("runtime/r-lib",recursive=TRUE,showWarnings=FALSE); install.packages(c("assertthat","dplyr","tidyr","readr","data.table","stringr","pkgload","xml2"),lib="runtime/r-lib",repos="https://cloud.r-project.org",type="binary")'
    Invoke-Download 'https://cloud.r-project.org/' $Rscript @('--vanilla','-e',$rCode)
}
Write-Host 'Runtime ready. Add runtime/venv/Scripts to PATH before npm run build.'
