# muse-cli installer for Windows: the CLI (from PyPI, via uv), the agent skill,
# and Bun for the full-screen app. Installs whatever is missing and checks each
# step. In PowerShell:
#   irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex
# From cmd.exe:
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex"
# Install without opening the app:
#   $env:MUSE_CLI_NO_LAUNCH = '1'; irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex
#
# Keep this file ASCII: Windows PowerShell 5.1 reads scripts without a BOM as
# the legacy code page.

# The script block keeps variables and helpers out of the caller's session.
# Failures throw instead of calling exit, which would close the window under iex.
& {
    # 'Stop' would turn native stderr (uv progress) into errors on PowerShell 5.1,
    # so native exit codes are checked by hand instead.
    $ErrorActionPreference = 'Continue'
    $RepoUrl = if ($env:MUSE_CLI_REPO) { $env:MUSE_CLI_REPO } else { 'https://github.com/nikships/muse-cli.git' }
    $RawUrl = if ($env:MUSE_CLI_RAW) { $env:MUSE_CLI_RAW } else { 'https://raw.githubusercontent.com/nikships/muse-cli/main' }
    $SkillRoot = if ($env:MUSE_CLI_SKILLS) { $env:MUSE_CLI_SKILLS } else { Join-Path $HOME '.agents\skills' }
    $BinName = 'muse-cli'  # 'muse' clashes with Muse Code, don't use it
    # Keep in sync with MIN_BUN in src/muse_cli/tui.py.
    $MinBun = [version]'1.3.14'
    $Shell = (Get-Process -Id $PID).Path

    function Fail($msg) { throw "install failed: $msg" }

    function Add-SessionPath($dir) {
        if ($dir -and (Test-Path $dir) -and (($env:Path -split ';') -notcontains $dir)) {
            $env:Path = "$dir;$env:Path"
        }
    }

    # The uv and Bun installers run in a child shell: they may call exit.
    function Invoke-Installer($url) {
        & $Shell -NoProfile -ExecutionPolicy Bypass -Command "irm $url | iex" | Out-Host
        return ($LASTEXITCODE -eq 0)
    }

    function Find-Bun {
        $cmd = Get-Command bun -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { return $cmd.Source }
        $home_bun = Join-Path $HOME '.bun\bin\bun.exe'
        if (Test-Path $home_bun) { return $home_bun }
        return $null
    }

    function Get-BunVersion($bun) {
        # Select-Object -First would stop the pipeline before $LASTEXITCODE is set.
        $out = & $bun --version 2>$null
        if ($LASTEXITCODE -eq 0 -and "$(@($out)[0])" -match '^\s*(\d+\.\d+\.\d+)') { return [version]$Matches[1] }
        return $null
    }

    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch {}

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host 'installing uv'
        if (-not (Invoke-Installer 'https://astral.sh/uv/install.ps1')) { Fail 'uv install failed' }
        Add-SessionPath $env:UV_INSTALL_DIR
        Add-SessionPath (Join-Path $HOME '.local\bin')
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Fail 'uv not found after install' }
    Write-Host "uv: $(& uv --version)"

    Write-Host "installing $BinName with uv"
    # Voice calls need compiled audio packages, which not every machine has a build of.
    & uv tool install --upgrade 'muse-cli[voice]'
    if ($LASTEXITCODE -ne 0) {
        Write-Host "could not install voice call support, installing $BinName without it"
        & uv tool install --upgrade muse-cli
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Host "PyPI install failed, installing from $RepoUrl"
        & uv tool install --upgrade "git+$RepoUrl"
        if ($LASTEXITCODE -ne 0) { Fail 'uv tool install failed' }
    }

    $BinDir = & uv tool dir --bin 2>$null | Select-Object -First 1
    if (-not $BinDir) { $BinDir = Join-Path $HOME '.local\bin' }
    if (Test-Path $BinDir) { $BinDir = (Resolve-Path $BinDir).Path }
    $Muse = Join-Path $BinDir "$BinName.exe"
    if (-not (Test-Path $Muse)) { Fail "$Muse not found after install" }
    $version = & $Muse --version
    if ($LASTEXITCODE -ne 0) { Fail "$Muse does not run" }
    Write-Host "${BinName}: $version"
    Add-SessionPath $BinDir
    # Puts the tool directory on the user PATH for new terminals; a no-op when
    # it is already there.
    & uv tool update-shell *> $null

    # The package bundles the skill that matches this version; download it only
    # when that copy is missing.
    & $Muse update --skill 2>$null
    if ($LASTEXITCODE -ne 0) {
        $dir = Join-Path $SkillRoot 'muse-cli'
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        try {
            Invoke-WebRequest -UseBasicParsing "$RawUrl/skills/muse-cli/SKILL.md" -OutFile (Join-Path $dir 'SKILL.md')
        } catch {
            Fail "skill download failed: $_"
        }
    }
    Write-Host "skill: $(Join-Path $SkillRoot 'muse-cli')"

    $bunReady = $false
    if ($env:MUSE_CLI_NO_BUN -eq '1') {
        Write-Host "bun: skipped (MUSE_CLI_NO_BUN=1); $BinName opens the plain chat"
    } else {
        $bun = Find-Bun
        if ($bun -and -not ((Get-BunVersion $bun) -ge $MinBun)) {
            Write-Host "upgrading Bun to $MinBun or later for the full-screen app"
            & $bun upgrade *> $null
        } elseif (-not $bun) {
            Write-Host 'installing Bun for the full-screen app'
            Invoke-Installer 'https://bun.sh/install.ps1' | Out-Null
            Add-SessionPath (Join-Path $HOME '.bun\bin')
            $bun = Find-Bun
        }
        $bunVersion = if ($bun) { Get-BunVersion $bun } else { $null }
        if ($bunVersion -and $bunVersion -ge $MinBun) {
            $bunReady = $true
            Write-Host "bun: $bunVersion ($bun)"
        } elseif ($bun) {
            Write-Host "bun: $bunVersion is older than $MinBun; $BinName opens the plain chat until you run 'bun upgrade'."
        } else {
            Write-Host "bun: install failed; $BinName opens the plain chat. Retry with:"
            Write-Host '     powershell -c "irm bun.sh/install.ps1 | iex"'
        }
    }

    $terminal = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected
    if ($terminal -and -not $env:CI -and $env:MUSE_CLI_NO_LAUNCH -ne '1') {
        Write-Host "Opening $BinName..."
        # Without a usable Bun, 'tui' would offer to install it again.
        if ($env:MUSE_CLI_UI -eq 'plain' -or -not $bunReady) { & $Muse chat } else { & $Muse tui }
        return
    }

    $cookies = Join-Path $HOME '.config\muse-cli\cookies.txt'
    Write-Host ''
    Write-Host "$BinName is installed. Open a new terminal if '$BinName' is not found yet."
    Write-Host 'Log in once before any other command.'
    Write-Host ''
    Write-Host 'Easiest: log in at https://muse.ai/ in Firefox, then run'
    Write-Host "  $BinName auth export; $BinName status"
    Write-Host ''
    Write-Host 'Chrome and Edge on Windows lock their cookies, so muse-cli reads a running'
    Write-Host 'Google Chrome through agent-browser (needs Node.js LTS from https://nodejs.org):'
    Write-Host '  1. npm i -g agent-browser'
    Write-Host '  2. In Chrome, open chrome://inspect/#remote-debugging and turn on'
    Write-Host '     "Allow remote debugging for this browser instance" (Chrome 144 or newer).'
    Write-Host '  3. Open https://muse.ai/ in that window, log in, and leave the tab in front.'
    Write-Host "  4. $BinName auth export --browser agent-browser"
    Write-Host "  5. $BinName status"
    Write-Host ''
    Write-Host 'Or copy cookies by hand: DevTools (F12) > Application > Cookies > https://muse.ai,'
    Write-Host "then save one line to $cookies (hatch_sess is required):"
    Write-Host '  hatch_sess=VALUE; other_name=other_value'
    Write-Host ''
    Write-Host 'Full write-up: https://github.com/nikships/muse-cli#log-in-once'
    Write-Host "Upgrade later with: $BinName update"
}
