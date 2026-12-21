param([Parameter(ValueFromRemainingArguments = $true)][string[]]$ResearchArgs)
$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $PSScriptRoot
$bindingPath = Join-Path $projectDir '.sia-research.json'
$binding = Get-Content -LiteralPath $bindingPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($binding.schema -ne 1 -or $binding.protocol -ne 'cairn-v1') {
    throw '研究接入协议未登记。'
}
if (-not $ResearchArgs -or $ResearchArgs.Count -eq 0) { $ResearchArgs = @('info') }
if ($ResearchArgs[0] -in @('submit', 'new-request')) {
    if ($ResearchArgs.Count -eq 1 -and $ResearchArgs[0] -eq 'new-request') {
        $ResearchArgs += (Join-Path $projectDir '.sia/requests/new-research.md')
    }
    if ($ResearchArgs.Count -gt 1) {
        $requestPath = $ResearchArgs[1]
        if (-not [System.IO.Path]::IsPathRooted($requestPath)) {
            $requestPath = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $requestPath))
        }
        if ($requestPath -notmatch '^([A-Za-z]):[\\/]') {
            throw '请使用本机盘符路径保存需求文件。'
        }
        $ResearchArgs[1] = '/mnt/' + $Matches[1].ToLowerInvariant() + '/' + $requestPath.Substring(3).Replace([char]92, [char]47)
    }
}
& wsl.exe -d $binding.wsl_distribution -u $binding.wsl_user --cd $binding.source_root -- python3 scripts/sia_research.py @ResearchArgs
exit $LASTEXITCODE
