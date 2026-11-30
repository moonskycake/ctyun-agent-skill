param([switch]$Check)

$ErrorActionPreference = 'Stop'
$agent = Join-Path $PSScriptRoot 'agent.ps1'
$manifest = Join-Path $PSScriptRoot 'agent.sha256'
$hash = (Get-Content -Raw -LiteralPath $manifest).Trim()
if ($hash -cnotmatch '\A[0-9a-fA-F]{64}\z') { throw 'Invalid agent.sha256.' }
if ((Get-FileHash -LiteralPath $agent -Algorithm SHA256).Hash -ne $hash) {
    throw 'Agent hash mismatch. Recopy the complete cloud-agent directory without editing agent.ps1.'
}
$tokens = $null
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($agent, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) { throw ($errors -join [Environment]::NewLine) }
if ($Check) {
    Write-Host "Agent check OK (SHA-256 $hash); no agent started."
    exit 0
}
if (-not [Environment]::Is64BitProcess -or
    [Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
    throw 'Use 64-bit Windows PowerShell 5.1 in STA mode via Start-Agent.cmd.'
}

$keyDir = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'ctyun-agent-skill'
$keyFile = Join-Path $keyDir 'key.dpapi'
$firstStart = -not (Test-Path -LiteralPath $keyFile)
if ($firstStart) {
    $secureKey = Read-Host 'Enter the same 64-character hex key configured on the host' -AsSecureString
} else {
    $protectedKey = (Get-Content -Raw -LiteralPath $keyFile).Trim()
    $secureKey = ConvertTo-SecureString -String $protectedKey
}
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
try {
    $key = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
}
try {
    if (-not $key -or $key -cnotmatch '\A[0-9a-fA-F]{64}\z') {
        throw 'Key must be exactly 64 hex characters.'
    }
    if ($firstStart) {
        $null = [IO.Directory]::CreateDirectory($keyDir)
        $protectedKey = ConvertFrom-SecureString -SecureString $secureKey
        $stream = [IO.File]::Open($keyFile, [IO.FileMode]::CreateNew)
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes($protectedKey)
            $stream.Write($bytes, 0, $bytes.Length)
        } finally {
            $stream.Dispose()
        }
        Write-Host 'Key saved for this Windows user using DPAPI.'
    }
    $env:PI_PSK = $key
} finally {
    $key = $null
    $secureKey.Dispose()
}
try {
    # Keep the upstream agent's exception handling intact inside its own scope.
    $ErrorActionPreference = 'Continue'
    & $agent
} finally {
    Remove-Item Env:PI_PSK -ErrorAction SilentlyContinue
}
