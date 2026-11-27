#requires -Version 5.1
<#
.SYNOPSIS
  AgentPulse 发布前检查：防止把被回退 / 未提交的旧代码构建进镜像。
.DESCRIPTION
  1. 工作区必须与 Git HEAD 一致（发现被 IDE 回退或未提交改动时列出清单并中止）
  2. 与 origin/main 比对，提示未推送的提交（仅提示，不阻断）
  3. Docker 守护进程可用
  4. 目标集群 kubeconfig 存在且可访问，并打印当前线上镜像
.PARAMETER Restore
  工作区被修改时，用 HEAD 覆盖已跟踪文件的本地改动（丢弃这些改动，慎用；不删除未跟踪文件）
.PARAMETER SkipRemote
  跳过 origin/main 比对（离线时使用）
.EXAMPLE
  powershell -File scripts/release-check.ps1
.EXAMPLE
  powershell -File scripts/release-check.ps1 -Restore
#>
param(
    [switch]$Restore,
    [switch]$SkipRemote,
    [string]$KubeConfig = "$env:USERPROFILE\.sealos\bja.sealos.run\ns-8eh5ejlm\kubeconfig",
    [string]$Namespace = "ns-8eh5ejlm"
)

$ErrorActionPreference = "Stop"
$script:failed = $false

function Ok($msg)   { Write-Host "[OK]   $msg" -ForegroundColor Green }
function Bad($msg)  { Write-Host "[FAIL] $msg" -ForegroundColor Red; $script:failed = $true }
function Info($msg) { Write-Host "[INFO] $msg" -ForegroundColor Cyan }
function Warn($msg) { Write-Host "[WARN] $msg" -ForegroundColor Yellow }

$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    Info "项目目录：$root"

    # 1. 工作区 vs HEAD ------------------------------------------------------
    $dirty = @(git status --porcelain)
    $tracked = @($dirty | Where-Object { $_ -notmatch '^\?\?' })
    $untracked = @($dirty | Where-Object { $_ -match '^\?\?' })

    if ($tracked.Count -gt 0) {
        if ($Restore) {
            Warn "检测到已跟踪文件被修改，按 -Restore 用 HEAD 覆盖："
            $tracked | ForEach-Object { Write-Host "       $_" }
            git checkout -- . | Out-Null
            Ok "已跟踪文件已还原到 HEAD"
        }
        else {
            Bad "工作区与 HEAD 不一致（可能被 IDE 回退，或有未提交改动）："
            $tracked | ForEach-Object { Write-Host "       $_" }
            Write-Host "       若是要保留的改动：先 git commit；若是被回退的旧代码：加 -Restore 重跑" -ForegroundColor Yellow
        }
    }
    else {
        Ok "已跟踪文件与 HEAD 一致（$(git rev-parse --short HEAD)）"
    }
    if ($untracked.Count -gt 0) {
        Warn "存在未跟踪文件（不会进入 Git 基线，构建前请确认是否需要提交）："
        $untracked | ForEach-Object { Write-Host "       $_" }
    }

    # 2. 与 origin/main 比对（仅提示） --------------------------------------
    if (-not $SkipRemote) {
        git fetch origin main --quiet 2>$null
        if ($LASTEXITCODE -eq 0) {
            $local = git rev-parse HEAD
            $remote = git rev-parse origin/main
            if ($local -eq $remote) {
                Ok "HEAD 与 origin/main 一致"
            }
            else {
                $ahead = git rev-list --count origin/main..HEAD
                $behind = git rev-list --count HEAD..origin/main
                Warn "与 origin/main 有分叉：领先 $ahead 个提交，落后 $behind 个提交（不影响本次构建，建议发布前处理）"
            }
        }
        else {
            Warn "无法访问 origin（离线或代理未启动），跳过远程比对"
        }
    }

    # 3. Docker 守护进程 -----------------------------------------------------
    $server = docker info --format '{{.ServerVersion}}' 2>$null
    if ($LASTEXITCODE -eq 0 -and $server) {
        Ok "Docker 可用（Server $server）"
    }
    else {
        Bad "Docker 守护进程不可用，请先启动 Docker Desktop"
    }

    # 4. 目标集群 -------------------------------------------------------------
    if (-not (Test-Path $KubeConfig)) {
        Bad "kubeconfig 不存在：$KubeConfig"
    }
    else {
        $image = kubectl --kubeconfig $KubeConfig -n $Namespace get deployment agentpulse `
            -o jsonpath='{.spec.template.spec.containers[0].image}' 2>$null
        if ($LASTEXITCODE -eq 0 -and $image) {
            Ok "集群可访问，当前线上镜像：$image"
        }
        else {
            Bad "无法访问集群或 agentpulse Deployment 不存在（命名空间 $Namespace）"
        }
    }

    Write-Host ""
    if ($script:failed) {
        Write-Host "检查未通过，发布中止。" -ForegroundColor Red
        exit 1
    }
    Write-Host "检查通过，可以构建发布。" -ForegroundColor Green
    exit 0
}
finally {
    Pop-Location
}
