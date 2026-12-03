[CmdletBinding()]
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [string]$Config,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    [Console]::Error.WriteLine("Invoice Manager is not installed. From the project root, run:")
    [Console]::Error.WriteLine('  py -3 -m venv .venv')
    [Console]::Error.WriteLine('  .\.venv\Scripts\python.exe -m pip install -e .')
    exit 1
}

$launchArgs = @('-m', 'invoice_manager.launcher', '--port', $Port)
if ($PSBoundParameters.ContainsKey('Config')) {
    if ([string]::IsNullOrWhiteSpace($Config)) {
        [Console]::Error.WriteLine('-Config must name an explicit settings file.')
        exit 1
    }
    $launchArgs += '--config', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Config)
}
if ($NoBrowser) {
    $launchArgs += '--no-browser'
}

# Keep the server in this console so Ctrl+C can shut it down gracefully.
& $python @launchArgs
exit $LASTEXITCODE
