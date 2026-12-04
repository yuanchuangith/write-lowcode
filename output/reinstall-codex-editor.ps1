$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath 'C:\Users\yuanchuan\Desktop\git\low_code\write').Path
$marketRoot = (Resolve-Path -LiteralPath 'C:\Users\yuanchuan\Desktop\git\bianpanMcpAndSkill').Path
$pluginTarget = [IO.Path]::GetFullPath((Join-Path $marketRoot 'plugins\gxp-lowcode-editor'))
$expectedTarget = 'C:\Users\yuanchuan\Desktop\git\bianpanMcpAndSkill\plugins\gxp-lowcode-editor'
if ($pluginTarget -ne $expectedTarget) { throw 'Unexpected plugin installation target' }
if ((Get-Item -LiteralPath $pluginTarget).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Plugin target must not be a link'
}

$sourceManifest = Get-Content -LiteralPath (Join-Path $projectRoot '.codex-plugin\plugin.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($sourceManifest.name -ne 'gxp-lowcode-editor' -or $sourceManifest.version -ne '0.1.84+codex.local-20261204-action-only') {
    throw 'Unexpected action-only plugin identity or version'
}
if ($sourceManifest.skills -ne './skills/gxp-lowcode-edit/') { throw 'Only the action editing skill may be packaged' }
$mcpConfig = Get-Content -LiteralPath (Join-Path $projectRoot '.mcp.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if (@($mcpConfig.mcpServers.PSObject.Properties.Name) -join ',' -ne 'gxp-lowcode-editor') {
    throw 'Only the action editor MCP may be packaged'
}

$backupRoot = Join-Path $projectRoot ('output\installation-backups\gxp-lowcode-editor-action-only-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $backupRoot -Force | Out-Null
$marketplaceBackup = Join-Path $backupRoot 'marketplace-plugin'
$null = New-Item -ItemType Directory -Path $marketplaceBackup -Force
& robocopy.exe $pluginTarget $marketplaceBackup /E /COPY:DAT /DCOPY:DAT /R:0 /W:0 /XJ /NFL /NDL /NJH /NJS
if ($LASTEXITCODE -ge 8) { throw 'Could not back up the complete previous marketplace plugin.' }

$excluded = @(
    'skills\gxp-form-config-edit',
    'mcp\form_server.py',
    'mcp\gxp_form_editor',
    'scripts\form_approval_app.py',
    'scripts\form_connection_app.py',
    'scripts\start_form_mcp.cmd',
    'scripts\start_form_mcp.ps1'
)
$entries = @('.codex-plugin', '.mcp.json', 'skills', 'mcp', 'scripts', 'assets', 'requirements.txt', 'runtime-manifest.json')
$copied = 0
foreach ($entry in $entries) {
    $sourceEntry = Join-Path $projectRoot $entry
    $sourceItem = Get-Item -LiteralPath $sourceEntry
    if ($sourceItem.PSIsContainer) {
        $files = @(Get-ChildItem -LiteralPath $sourceEntry -File -Recurse -Force |
            Where-Object { $_.FullName -notmatch '__pycache__' -and $_.Extension -ne '.pyc' })
    }
    else { $files = @($sourceItem) }

    foreach ($file in $files) {
        $relative = $file.FullName.Substring($projectRoot.Length).TrimStart('\', '/')
        $relativeNative = $relative.Replace('/', '\')
        if ($excluded | Where-Object { $relativeNative.Equals($_, [StringComparison]::OrdinalIgnoreCase) -or
                    $relativeNative.StartsWith($_ + '\', [StringComparison]::OrdinalIgnoreCase) }) { continue }
        $destination = [IO.Path]::GetFullPath((Join-Path $pluginTarget $relative))
        if (-not $destination.StartsWith($pluginTarget + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Source file escapes plugin target'
        }
        New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
        Copy-Item -LiteralPath $file.FullName -Destination $destination -Force
        $copied++
    }
}

# Back up the previous package above, then remove only the known form-only paths.
foreach ($relative in $excluded) {
    $path = [IO.Path]::GetFullPath((Join-Path $pluginTarget $relative))
    if (-not $path.StartsWith($pluginTarget + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Form exclusion path escapes plugin target'
    }
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
}

$packageEntries = @('.codex-plugin', '.mcp.json', 'skills', 'mcp', 'scripts', 'assets',
    'requirements.txt', 'runtime-manifest.json')
foreach ($item in Get-ChildItem -LiteralPath $pluginTarget -Force) {
    if ($packageEntries -contains $item.Name) { continue }
    $path = [IO.Path]::GetFullPath($item.FullName)
    if (-not $path.StartsWith($pluginTarget + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Non-package path escapes plugin target'
    }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw ('Refusing to remove linked marketplace content: ' + $item.Name)
    }
    Remove-Item -LiteralPath $path -Recurse -Force
}

$pythonPath = Join-Path $env:LOCALAPPDATA 'GxpLowcodeEditor\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Existing GXP Python environment was not found; no environment was installed.' }
& $pythonPath (Join-Path $pluginTarget 'scripts\build_runtime_manifest.py')
if ($LASTEXITCODE -ne 0) { throw 'Could not rebuild the action-only runtime manifest.' }
$env:PYTHONPATH = Join-Path $pluginTarget 'mcp'
& $pythonPath -c "from pathlib import Path; from gxp_editor.runtime_package import assert_runtime_resources; print(assert_runtime_resources(Path(r'$pluginTarget')))"
if ($LASTEXITCODE -ne 0) { throw 'The action-only marketplace package failed runtime manifest validation.' }

$manifestCheck = Get-Content -LiteralPath (Join-Path $pluginTarget 'runtime-manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifestCheck.plugin_version -ne $sourceManifest.version -or
    @($manifestCheck.files | Where-Object { $_.path -match 'gxp_form_editor|form_server|start_form_mcp|form_approval_app|form_connection_app' }).Count -gt 0) {
    throw 'The action-only runtime manifest still contains form editor files.'
}
if ((Test-Path -LiteralPath (Join-Path $pluginTarget 'skills\gxp-form-config-edit')) -or
    (Test-Path -LiteralPath (Join-Path $pluginTarget 'mcp\gxp_form_editor')) -or
    (Test-Path -LiteralPath (Join-Path $pluginTarget 'mcp\form_server.py'))) {
    throw 'Form skill or MCP implementation remains in the Codex package.'
}

Write-Output ('Synchronized action-only package files: ' + $copied)
Write-Output ('Backup: ' + $backupRoot)
$installResult = & (Join-Path $env:APPDATA 'npm\codex.cmd') plugin add 'gxp-lowcode-editor@bianpan-local' --json
if ($LASTEXITCODE -ne 0) { throw 'Codex plugin installation failed.' }
$installJson = $installResult | Out-String
$installJson | Set-Content -LiteralPath (Join-Path $backupRoot 'install-result.json') -Encoding UTF8
Write-Output $installJson

$plugins = & (Join-Path $env:APPDATA 'npm\codex.cmd') plugin list --json | ConvertFrom-Json
$installed = $plugins.installed | Where-Object { $_.pluginId -eq 'gxp-lowcode-editor@bianpan-local' }
if (-not $installed -or $installed.version -ne $sourceManifest.version -or -not $installed.enabled) {
    throw 'Codex does not report the new action-only package as installed and enabled.'
}
$cache = Join-Path $env:USERPROFILE ('.codex\plugins\cache\bianpan-local\gxp-lowcode-editor\' + $sourceManifest.version)
if (-not (Test-Path -LiteralPath $cache)) { throw 'The expected action-only Codex cache was not created.' }
if ((Test-Path -LiteralPath (Join-Path $cache 'skills\gxp-form-config-edit')) -or
    (Test-Path -LiteralPath (Join-Path $cache 'mcp\gxp_form_editor')) -or
    (Test-Path -LiteralPath (Join-Path $cache 'mcp\form_server.py'))) {
    throw 'Codex cache contains the excluded form editor.'
}

$handshake = & $pythonPath (Join-Path $projectRoot 'output\check-installed-editor-handshake.py') $cache
if ($LASTEXITCODE -ne 0) { throw 'Installed action editor MCP handshake failed.' }
Write-Output ($handshake -join "`n")
