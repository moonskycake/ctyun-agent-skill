param([switch]$Check, [switch]$NoKey, [string]$Key = '')

$ErrorActionPreference = 'Stop'
$agent = Join-Path $PSScriptRoot 'agent.ps1'
$manifest = Join-Path $PSScriptRoot 'agent.sha256'
$actualHash = (Get-FileHash -LiteralPath $agent -Algorithm SHA256).Hash
$tokens = $null
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($agent, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) { throw ($errors -join [Environment]::NewLine) }
if ($Check) {
    $note = ''
    if (Test-Path -LiteralPath $manifest) {
        $expected = (Get-Content -Raw -LiteralPath $manifest).Trim()
        if ($expected -and $expected -ne $actualHash) {
            $note = " (manifest differs: $expected)"
        }
    }
    Write-Host "Agent check OK (SHA-256 $actualHash$note); no agent started."
    exit 0
}
if (-not [Environment]::Is64BitProcess -or
    [Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
    throw 'Use 64-bit Windows PowerShell 5.1 in STA mode via Start-Agent.cmd.'
}

$keyDir = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'ctyun-agent-skill'
$keyFile = Join-Path $keyDir 'key.dpapi'

$resolvedKey = ''
$saveDpapi = $false
if ($NoKey) {
    $resolvedKey = ''
} elseif ($Key) {
    if ($Key -cnotmatch '\A[0-9a-fA-F]{64}\z') {
        throw 'Key must be exactly 64 hex characters.'
    }
    $resolvedKey = $Key
} elseif ($env:PI_PSK) {
    if ($env:PI_PSK -cnotmatch '\A[0-9a-fA-F]{64}\z') {
        throw 'PI_PSK must be exactly 64 hex characters.'
    }
    $resolvedKey = $env:PI_PSK
} elseif (Test-Path -LiteralPath $keyFile) {
    $protectedKey = (Get-Content -Raw -LiteralPath $keyFile).Trim()
    $secureKey = ConvertTo-SecureString -String $protectedKey
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        $resolvedKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        $secureKey.Dispose()
    }
} else {
    $secureKey = Read-Host 'Enter 64-char hex key (or press Enter to run without PSK)' -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try {
        $resolvedKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    if ($resolvedKey) {
        if ($resolvedKey -cnotmatch '\A[0-9a-fA-F]{64}\z') {
            $secureKey.Dispose()
            throw 'Key must be exactly 64 hex characters (or empty for no-PSK mode).'
        }
        $null = [IO.Directory]::CreateDirectory($keyDir)
        $protectedKey = ConvertFrom-SecureString -SecureString $secureKey
        $bytes = [Text.Encoding]::ASCII.GetBytes($protectedKey)
        [IO.File]::WriteAllBytes($keyFile, $bytes)
        Write-Host 'Key saved for this Windows user using DPAPI.'
    } else {
        Write-Host 'Starting without PSK (nosig mode).'
    }
    $secureKey.Dispose()
}

$env:PI_PSK = $resolvedKey
try {
    $ErrorActionPreference = 'Continue'
    & $agent
} finally {
    Remove-Item Env:PI_PSK -ErrorAction SilentlyContinue
}
