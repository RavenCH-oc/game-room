<#
.SYNOPSIS
    從某一個 commit 打包出 game-room 的正式環境 image（linux/amd64），存成 tar 檔。

.DESCRIPTION
    對應 docs/deploy-v1.md 第 7 節。在 Windows 11 + Docker Desktop 執行，
    Windows PowerShell 5.1 和 PowerShell 7 都可以。

    - 打包用的是那個 commit 的乾淨檔案（git worktree），不是你正在改的工作目錄。
    - 會連網的只有 Docker Hub（下載 Node image）和 npm（build 裡安裝套件）。
    - 不連線到伺服器、不 push image、不讀 .env。

    產生在 -OutDir 的檔案：
      game-room-<短碼>-linux-amd64.tar   docker save 的 image，傳到伺服器用 docker image load 載入
      game-room-<短碼>-release.json      這次打包的摘要（commit、image ID、tar 的 SHA256…，沒有秘密）

.PARAMETER OutDir
    輸出資料夾，預設 D:\game-room-release（沒有會自動建立）。

.PARAMETER Ref
    要打包的 commit，可以是分支名稱、tag 或 commit 編號，預設 HEAD。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\build_release.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\build_release.ps1 -OutDir D:\game-room-release -Ref origin/main
#>
param(
    [string]$OutDir = 'D:\game-room-release',
    [string]$Ref = 'HEAD'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

# 寫死的 Node image（docs/deploy-v1.md 第 4 節「部署契約」）。
# 要換版本時，Dockerfile 兩個階段的版本檢查要一起改，PR 說明要寫「部署影響」。
$NodeTag = 'node:24.23.0-trixie-slim'
$Platform = 'linux/amd64'

# 自我檢查等伺服器啟動最多幾秒
$SelfCheckStartupSeconds = 30

function Invoke-Native {
    # PowerShell 5.1 不會因為外部指令失敗而停下來，所以每次都自己檢查結束代碼。
    param([Parameter(Mandatory = $true)][string]$Step, [Parameter(Mandatory = $true)][string]$File,
          [string[]]$Arguments = @())
    $output = & $File @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "「$Step」失敗（結束代碼 $LASTEXITCODE）。"
    }
    return $output
}

function Invoke-NativeExitCode {
    # 只要結束代碼、不要輸出的外部指令（例如「檔案在不在」）。
    # PowerShell 5.1 在 Stop 模式下，外部指令寫到 stderr 的字會被當成錯誤而中斷，所以這裡暫時改成 Continue。
    param([Parameter(Mandatory = $true)][string]$File, [string[]]$Arguments = @())
    $ErrorActionPreference = 'Continue'
    & $File @Arguments 2>&1 | Out-Null
    return $LASTEXITCODE
}

function Get-Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

function Resolve-NodeDigest([string]$Tag) {
    # Out-Host：下載進度只顯示在畫面上，不混進這個函式的回傳值
    & docker pull --platform $Platform $Tag | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "下載 Node image $Tag 失敗（結束代碼 $LASTEXITCODE）。請確認網路正常。不要改用其他版本：Dockerfile 會檢查 Node 版本。"
    }
    $digests = Invoke-Native '讀取 Node image 的 digest' 'docker' @('image', 'inspect', '--format', '{{range .RepoDigests}}{{println .}}{{end}}', $Tag)
    $match = @($digests | Where-Object { $_ -match '^(docker\.io/library/)?node@sha256:[0-9a-f]{64}$' })
    if ($match.Count -lt 1) {
        throw "找不到 $Tag 的 node@sha256 digest。"
    }
    return ($match[0] -replace '^docker\.io/library/', '')
}

function Invoke-HttpGet([string]$Url) {
    # 用 .NET 的 HttpClient：5.1 和 7 行為一樣，而且 503 這類狀態碼不會被當成例外
    $handler = New-Object System.Net.Http.HttpClientHandler
    $handler.UseProxy = $false
    $client = New-Object System.Net.Http.HttpClient($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(5)
    try {
        $response = $client.GetAsync($Url).GetAwaiter().GetResult()
        $mediaType = ''
        if ($null -ne $response.Content.Headers.ContentType) {
            $mediaType = [string]$response.Content.Headers.ContentType.MediaType
        }
        return [pscustomobject]@{
            Status    = [int]$response.StatusCode
            MediaType = $mediaType
            Body      = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        }
    }
    finally {
        $client.Dispose()
    }
}

Add-Type -AssemblyName System.Net.Http

# repo 根目錄 = 這個腳本所在的 deploy 資料夾的上一層。
# 不用 git rev-parse --show-toplevel：路徑有中文時，PowerShell 讀 git 輸出會變亂碼。
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repoRoot
Invoke-Native '確認是 git repo（git rev-parse）' 'git' @('rev-parse', '--is-inside-work-tree') | Out-Null

# 1. 工作目錄不能有沒 commit 的修改（還沒進 git 的新檔案不算，它們不會進 image）
$dirty = Invoke-Native '檢查工作目錄（git status）' 'git' @('status', '--porcelain', '--untracked-files=no')
if ($dirty) {
    throw "工作目錄有還沒 commit 的修改，請先 commit 或 stash：`n$($dirty -join "`n")"
}

# 2. 要打包的 commit；不是本機的 origin/main 時只警告
$commit = (Invoke-Native "找到 $Ref 對應的 commit（git rev-parse）" 'git' @('rev-parse', '--verify', "$Ref^{commit}")).Trim()
if ($commit -notmatch '^[0-9a-f]{40}$') {
    throw "commit 編號格式不對：$commit"
}
$originMain = & git rev-parse --verify --quiet 'origin/main^{commit}'
if ($LASTEXITCODE -ne 0 -or $commit -ne ($originMain | Out-String).Trim()) {
    Write-Warning "$Ref（$commit）不是本機的 origin/main。繼續打包。"
}
$short = $commit.Substring(0, 12)
$tag = "game-room:$short"

# 3. Docker 有沒有在執行
if ((Invoke-NativeExitCode 'docker' @('version')) -ne 0) {
    throw '連不到 Docker。請先開啟 Docker Desktop，等它顯示 running 再執行一次。'
}

if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir | Out-Null
}
$OutDir = (Resolve-Path -LiteralPath $OutDir).Path

$worktree = Join-Path $OutDir "worktree-$short"
$started = Get-Date
$worktreeAdded = $false
try {
    # 4. 拿到這個 commit 的乾淨檔案
    if (Test-Path -LiteralPath $worktree) {
        throw "暫存資料夾已經存在：$worktree（可能是上次中斷留下的）。請先執行 git worktree remove --force `"$worktree`"，或手動刪掉後執行 git worktree prune。"
    }
    Invoke-Native '建立乾淨的暫存資料夾（git worktree add）' 'git' @('worktree', 'add', '--detach', $worktree, $commit) | Out-Null
    $worktreeAdded = $true

    # 5. Node image 的 digest
    $nodeDigest = Resolve-NodeDigest $NodeTag

    # 6. 打包 image
    & docker build --platform $Platform `
        --provenance=false `
        --build-arg "NODE_IMAGE=$nodeDigest" `
        --build-arg "GAME_ROOM_COMMIT=$commit" `
        --build-arg "GAME_ROOM_RELEASE=$short" `
        -t $tag $worktree
    if ($LASTEXITCODE -ne 0) {
        throw "打包 image（docker build）失敗（結束代碼 $LASTEXITCODE）。往上看 docker 印出的錯誤訊息。"
    }
}
finally {
    # 不管成功或失敗，都移除暫存資料夾
    if ($worktreeAdded) {
        if ((Invoke-NativeExitCode 'git' @('worktree', 'remove', '--force', $worktree)) -ne 0) {
            Write-Warning "移除暫存資料夾失敗，請手動執行：git worktree remove --force `"$worktree`""
        }
    }
    if ((Invoke-NativeExitCode 'git' @('worktree', 'prune')) -ne 0) {
        Write-Warning '整理暫存資料夾紀錄（git worktree prune）失敗，可以之後手動執行一次。'
    }
}
$buildSeconds = [int]((Get-Date) - $started).TotalSeconds

# 7. 自我檢查：用跟伺服器一樣的限制啟動一次（根目錄唯讀、/tmp 記憶體暫存、--init、不給環境變數）。
#    連接埠只綁 127.0.0.1，本機的埠號由 Docker 挑一個沒在用的，不會跟 npm run dev 的 3000 衝突。
Write-Output ''
Write-Output "自我檢查 $tag …"
# 容器取固定的名字：docker run 建好容器卻啟動失敗時，也能用名字把它移除
$containerName = "game-room-selfcheck-$short"
Invoke-NativeExitCode 'docker' @('rm', '--force', $containerName) | Out-Null  # 清掉上次中斷留下的同名容器（沒有也沒關係）
$selfCheckPassed = $false
try {
    Invoke-Native '啟動自我檢查的容器（docker run）' 'docker' @(
        'run', '--detach', '--name', $containerName, '--init', '--read-only', '--tmpfs', '/tmp',
        '--publish', '127.0.0.1::3000', $tag) | Out-Null

    $portLine = (Invoke-Native '查自我檢查容器的連接埠（docker port）' 'docker' @('port', $containerName, '3000/tcp')) | Select-Object -First 1
    if ([string]$portLine -notmatch '^127\.0\.0\.1:(\d+)$') {
        throw "看不懂 docker port 的結果：$portLine"
    }
    $baseUrl = "http://127.0.0.1:$($Matches[1])"

    # 7-1. 等伺服器啟動，GET / 要回 200 的 HTML（奪旗大廳）
    $homePage = $null
    $deadline = (Get-Date).AddSeconds($SelfCheckStartupSeconds)
    while ($null -eq $homePage) {
        try {
            $homePage = Invoke-HttpGet "$baseUrl/"
        }
        catch {
            $running = (Invoke-Native '查自我檢查容器的狀態（docker inspect）' 'docker' @('inspect', '--format', '{{.State.Running}}', $containerName) | Out-String).Trim()
            if ($running -ne 'true') {
                throw '自我檢查：容器啟動後就結束了。'
            }
            if ((Get-Date) -gt $deadline) {
                throw "自我檢查：等了 $SelfCheckStartupSeconds 秒，伺服器還是連不上。"
            }
            Start-Sleep -Milliseconds 500
        }
    }
    if ($homePage.Status -ne 200 -or $homePage.MediaType -ne 'text/html' -or $homePage.Body -notmatch 'id="lobby-screen"') {
        throw "自我檢查：GET / 應該回 200 的奪旗大廳網頁，實際是 $($homePage.Status) $($homePage.MediaType)。"
    }
    Write-Output '  GET / 回 200，是奪旗大廳的網頁'

    # 7-2. 沒設定 Discord 值時，GET /api/activity/config 要回 503
    $config = Invoke-HttpGet "$baseUrl/api/activity/config"
    if ($config.Status -ne 503) {
        throw "自我檢查：GET /api/activity/config 應該回 503，實際是 $($config.Status)。"
    }
    Write-Output '  GET /api/activity/config 回 503（沒設定 Discord 值）'

    # 7-3. image 裡不能有 .env。
    #      看容器裡印出的字（present / absent）判斷，不看結束代碼：docker exec 自己失敗時也會回 1，會被誤認成「沒有」
    $envState = (Invoke-Native '檢查容器裡有沒有 /app/.env（docker exec）' 'docker' @(
        'exec', $containerName, 'sh', '-c', 'if [ -e /app/.env ]; then echo present; else echo absent; fi') | Out-String).Trim()
    if ($envState -ne 'absent') {
        throw "自我檢查：image 裡有 /app/.env（或檢查結果看不懂：$envState），不能這樣出貨。"
    }
    Write-Output '  容器裡沒有 /app/.env'

    $selfCheckPassed = $true
}
finally {
    if (-not $selfCheckPassed) {
        Write-Output ''
        Write-Output '自我檢查失敗，容器的輸出如下：'
        $ErrorActionPreference = 'Continue'
        & docker logs $containerName 2>&1 | ForEach-Object { Write-Output "  $_" }
        $ErrorActionPreference = 'Stop'
    }
    # 7-4. 停止並移除這個容器
    if ((Invoke-NativeExitCode 'docker' @('rm', '--force', $containerName)) -ne 0) {
        Write-Warning "移除自我檢查的容器失敗，請手動執行：docker rm --force $containerName"
        # 自我檢查本身通過、只有移除失敗時也要停下來（不產生 tar）；自我檢查已經失敗時，保留原本的錯誤訊息
        if ($selfCheckPassed) {
            throw '自我檢查：停止並移除自我檢查的容器（docker rm）失敗。'
        }
    }
}
Write-Output '自我檢查 OK'
Write-Output ''

$imageId = (Invoke-Native '讀取 image ID（docker image inspect）' 'docker' @('image', 'inspect', '--format', '{{.Id}}', $tag)).Trim()

# 8. 存成 tar 檔
$imageTarName = "game-room-$short-linux-amd64.tar"
$imageTar = Join-Path $OutDir $imageTarName
Write-Output "存成 $imageTar …"
Invoke-Native '存成 tar 檔（docker save）' 'docker' @('save', '-o', $imageTar, $tag) | Out-Null
$imageTarItem = Get-Item -LiteralPath $imageTar

# Docker Desktop 用 containerd 存 image、又加了 --provenance=false 時，image_id 是 image manifest 的 digest；
# 伺服器如果用傳統的存法，docker image load 之後看到的是 config 的 digest。兩個都記下來。
# 用 Windows 10 以後內建的 tar.exe 讀 tar 裡的 manifest.json。
$tarExe = Join-Path $env:SystemRoot 'System32\tar.exe'
if (-not (Test-Path -LiteralPath $tarExe)) {
    $tarExe = 'tar'
}
$manifest = Invoke-Native '讀取 tar 檔裡的 manifest.json（tar）' $tarExe @('-xOf', $imageTar, 'manifest.json')
$configBlob = (($manifest | Out-String) | ConvertFrom-Json)[0].Config
if ($configBlob -notmatch '^blobs/sha256/([0-9a-f]{64})$') {
    throw "tar 檔 manifest.json 裡的 Config 格式不對：$configBlob"
}
$configId = "sha256:$($Matches[1])"

# 9. 摘要
$summary = [ordered]@{
    commit           = $commit
    commit_short     = $short
    image_tag        = $tag
    image_id         = $imageId
    image_config_id  = $configId
    node_image       = $nodeDigest
    image_tar        = $imageTarName
    image_tar_bytes  = $imageTarItem.Length
    image_tar_sha256 = Get-Sha256 $imageTar
    built_at_utc     = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    build_seconds    = $buildSeconds
    self_check       = 'OK'
}
$json = $summary | ConvertTo-Json
$summaryPath = Join-Path $OutDir "game-room-$short-release.json"
[System.IO.File]::WriteAllText($summaryPath, $json + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Output $json
Write-Output ''
Write-Output "完成。image：$imageTar"
Write-Output "摘要：$summaryPath"
