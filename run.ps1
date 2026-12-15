param(
    [ValidateSet('off-campus', 'on-campus')]
    [string] $Network = 'off-campus',
    [switch] $Admin
)

$ErrorActionPreference = 'Stop'
$previousBaseUrl = $env:SILLA_QWEN_BASE_URL
$previousApiKey = $env:SILLA_QWEN_API_KEY
$previousAdminHash = $env:SILLA_ADMIN_HASH
$previousLocalChat = $env:SILLA_LOCAL_CHAT
if (-not $previousBaseUrl) { throw 'Set SILLA_QWEN_BASE_URL before starting the app.' }
Push-Location -LiteralPath $PSScriptRoot
try {
    if ($Admin) {
        $hashFile = Join-Path $env:LOCALAPPDATA 'SillaRAG/admin.sha256'
        if (-not $env:SILLA_ADMIN_HASH -and (Test-Path -LiteralPath $hashFile)) {
            $env:SILLA_ADMIN_HASH = (Get-Content -LiteralPath $hashFile -Raw).Trim()
        }
        uv run --locked streamlit run admin_ui.py --server.address localhost --server.port 8502 --browser.gatherUsageStats false
        if ($LASTEXITCODE -ne 0) { throw "Streamlit exited with code $LASTEXITCODE." }
        return
    }
    $keyFile = Join-Path $env:LOCALAPPDATA 'SillaRAG/qwen-key.dpapi'
    if (-not $env:SILLA_QWEN_API_KEY -and (Test-Path -LiteralPath $keyFile -PathType Leaf)) {
        try {
            Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1')
            $savedKey = ConvertTo-SecureString -String ([System.IO.File]::ReadAllText($keyFile).Trim())
            $env:SILLA_QWEN_API_KEY = [PSCredential]::new('silla-qwen', $savedKey).GetNetworkCredential().Password
        } catch {
            Write-Warning "Saved school API key could not be loaded ($($_.Exception.GetType().Name))."
        }
    }
    if (-not $env:SILLA_QWEN_API_KEY) {
        $keyInput = Read-Host 'School Qwen API key (Enter for search only)' -AsSecureString
        if ($keyInput.Length -gt 0) {
            $env:SILLA_QWEN_API_KEY = [PSCredential]::new('silla-qwen', $keyInput).GetNetworkCredential().Password
        }
    }
    $env:SILLA_LOCAL_CHAT = '1'
    uv run --locked python desk_server.py --port 8503
    if ($LASTEXITCODE -ne 0) {
        throw "Silla RAG exited with code $LASTEXITCODE."
    }
} finally {
    Pop-Location
    $env:SILLA_QWEN_BASE_URL = $previousBaseUrl
    $env:SILLA_QWEN_API_KEY = $previousApiKey
    $env:SILLA_ADMIN_HASH = $previousAdminHash
    $env:SILLA_LOCAL_CHAT = $previousLocalChat
}
