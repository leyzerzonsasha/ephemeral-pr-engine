<#
.SYNOPSIS
    Runs the Block 2 Exit Checklist for ephemeral-pr-engine before starting Block 3.

.DESCRIPTION
    Verifies:
      1. Required CLI tools & GitHub repo variables (TFSTATE_BUCKET, AWS_REGION)
      2. PR status (closed/merged) & PR Preview Down workflow success
      3. Zero orphaned AWS preview resources (ECS services/tasks, S3 preview states, ALB target groups)
      4. Shared ALB returns expected 404 JSON for the torn-down PR route
      5. Terraform lockfile (.terraform.lock.hcl) tracking in Git
      6. Credential hygiene (scans repo for static AWS keys & lists active IAM keys)
      7. Node.js 20 GitHub Actions deprecation check (Block 3 prep)

.EXAMPLE
    .\scripts\verify-block2-exit.ps1
.EXAMPLE
    .\scripts\verify-block2-exit.ps1 -PrNumber 1 -AutoCommitLockfile
#>

[CmdletBinding()]
param(
    [int]$PrNumber = 1,
    [string]$AwsRegion = "",
    [string]$ClusterName = "ephemeral-pr-previews",
    [string]$AlbName = "pr-engine-shared-alb",
    [string]$IamUser = "admin_dev",
    [switch]$AutoCommitLockfile
)

$ErrorActionPreference = "Continue"

$script:PassCount = 0
$script:WarnCount = 0
$script:FailCount = 0

function Write-Section {
    param([string]$Title)
    Write-Host ""
    Write-Host "=== $Title ===" -ForegroundColor Cyan
}

function Write-Pass {
    param([string]$Message)
    $script:PassCount++
    Write-Host "[PASS] $Message" -ForegroundColor Green
}

function Write-Warn {
    param([string]$Message)
    $script:WarnCount++
    Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

function Write-Fail {
    param([string]$Message)
    $script:FailCount++
    Write-Host "[FAIL] $Message" -ForegroundColor Red
}

function Get-GhVariable {
    param([string]$Name)
    $val = gh variable get $Name 2>$null
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($val)) {
        return $val.Trim()
    }
    $listJson = gh variable list --json name,value 2>$null
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($listJson)) {
        $match = ($listJson | ConvertFrom-Json) | Where-Object { $_.name -eq $Name } | Select-Object -First 1
        if ($match) { return $match.value.Trim() }
    }
    return $null
}

# ---------------------------------------------------------------------------
# 1. Pre-flight: CLI Tools & Repository Variables
# ---------------------------------------------------------------------------
Write-Section "1. Pre-flight & GitHub Variables"

$requiredTools = @("git", "gh", "aws", "terraform")
$missingTools = @()
foreach ($tool in $requiredTools) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) {
        Write-Pass "Found CLI tool: $tool"
    } else {
        Write-Fail "Missing required CLI tool: $tool"
        $missingTools += $tool
    }
}

if ($missingTools.Count -gt 0) {
    Write-Host "`nAborting: install missing tools before re-running." -ForegroundColor Red
    exit 1
}

$tfStateBucket = Get-GhVariable -Name "TFSTATE_BUCKET"
if ($tfStateBucket) {
    Write-Pass "Resolved TFSTATE_BUCKET: $tfStateBucket"
} else {
    Write-Fail "Could not resolve GitHub variable TFSTATE_BUCKET."
}

if ([string]::IsNullOrWhiteSpace($AwsRegion)) {
    $ghRegion = Get-GhVariable -Name "AWS_REGION"
    $AwsRegion = if ($ghRegion) { $ghRegion } else { "eu-west-1" }
}
Write-Pass "Target AWS Region: $AwsRegion"

# ---------------------------------------------------------------------------
# 2. GitHub PR & PR Preview Down Workflow Check
# ---------------------------------------------------------------------------
Write-Section "2. PR #$PrNumber State & Teardown Workflow"

$prJson = gh pr view $PrNumber --json state,title,closedAt,mergedAt 2>$null
if ($LASTEXITCODE -eq 0 -and $prJson) {
    $pr = $prJson | ConvertFrom-Json
    if ($pr.state -in @("CLOSED", "MERGED")) {
        Write-Pass "PR #$PrNumber ('$($pr.title)') is $($pr.state)."
    } else {
        Write-Fail "PR #$PrNumber is still $($pr.state). Merge or close it to trigger PR Preview Down."
    }
} else {
    Write-Fail "Unable to fetch PR #$PrNumber via gh CLI."
}

$runsJson = gh run list --workflow "PR Preview Down" --limit 5 --json databaseId,status,conclusion,createdAt,displayTitle 2>$null
if ($LASTEXITCODE -eq 0 -and $runsJson) {
    $runs = @($runsJson | ConvertFrom-Json)
    if ($runs.Count -eq 0) {
        Write-Fail "No runs found for workflow 'PR Preview Down'."
    } else {
        $latest = $runs[0]
        if ($latest.status -eq "completed" -and $latest.conclusion -eq "success") {
            Write-Pass "Latest 'PR Preview Down' run (#$($latest.databaseId)) completed with success."
        } else {
            Write-Fail "Latest 'PR Preview Down' run (#$($latest.databaseId)) status=$($latest.status), conclusion=$($latest.conclusion)."
        }
    }
} else {
    Write-Fail "Could not query GitHub Actions runs for 'PR Preview Down'."
}

# ---------------------------------------------------------------------------
# 3. AWS Orphaned Resource Check (ECS, S3 State, ALB Target Groups)
# ---------------------------------------------------------------------------
Write-Section "3. AWS Orphaned Preview Resources ($AwsRegion)"

# 3a. ECS Services
$ecsSvcJson = aws ecs list-services --cluster $ClusterName --region $AwsRegion --output json 2>$null
if ($LASTEXITCODE -eq 0 -and $ecsSvcJson) {
    $ecsSvcs = ($ecsSvcJson | ConvertFrom-Json).serviceArns
    if ($null -eq $ecsSvcs -or $ecsSvcs.Count -eq 0) {
        Write-Pass "ECS cluster '$ClusterName' has 0 active services."
    } else {
        Write-Fail "ECS cluster '$ClusterName' still has $($ecsSvcs.Count) active service(s): $($ecsSvcs -join ', ')"
    }
} else {
    Write-Warn "Could not inspect ECS cluster '$ClusterName' (cluster may be destroyed or IAM lacks ecs:ListServices)."
}

# 3b. ECS Running Tasks
$ecsTaskJson = aws ecs list-tasks --cluster $ClusterName --region $AwsRegion --output json 2>$null
if ($LASTEXITCODE -eq 0 -and $ecsTaskJson) {
    $ecsTasks = ($ecsTaskJson | ConvertFrom-Json).taskArns
    if ($null -eq $ecsTasks -or $ecsTasks.Count -eq 0) {
        Write-Pass "ECS cluster '$ClusterName' has 0 running tasks."
    } else {
        Write-Fail "ECS cluster '$ClusterName' still has $($ecsTasks.Count) running task(s): $($ecsTasks -join ', ')"
    }
}

# 3c. S3 Per-PR Terraform State Files
if ($tfStateBucket) {
    $s3Json = aws s3api list-objects-v2 --bucket $tfStateBucket --prefix "previews/" --output json 2>$null
    if ($LASTEXITCODE -eq 0 -and $s3Json) {
        $s3Resp = $s3Json | ConvertFrom-Json
        $contents = @($s3Resp.Contents | Where-Object { $null -ne $_ })
        if ($contents.Count -eq 0) {
            Write-Pass "No preview state files remain under s3://$tfStateBucket/previews/."
        } else {
            $keys = ($contents | ForEach-Object { $_.Key }) -join ", "
            Write-Fail "Leftover state file(s) found in S3 previews/: $keys"
        }
    } else {
        Write-Warn "Could not list s3://$tfStateBucket/previews/."
    }
}

# 3d. ALB Target Group for PR
$tgJson = aws elbv2 describe-target-groups --region $AwsRegion --output json 2>$null
if ($LASTEXITCODE -eq 0 -and $tgJson) {
    $prTgs = @(($tgJson | ConvertFrom-Json).TargetGroups | Where-Object { $_.TargetGroupName -like "pr-*-tg" })
    if ($prTgs.Count -eq 0) {
        Write-Pass "No lingering per-PR ALB target groups (pr-*-tg) exist in $AwsRegion."
    } else {
        $names = ($prTgs | ForEach-Object { $_.TargetGroupName }) -join ", "
        Write-Fail "Leftover ALB target group(s) found: $names"
    }
}

# ---------------------------------------------------------------------------
# 4. Shared ALB 404 Route Verification
# ---------------------------------------------------------------------------
Write-Section "4. Shared ALB Route Verification"

$albJson = aws elbv2 describe-load-balancers --names $AlbName --region $AwsRegion --output json 2>$null
if ($LASTEXITCODE -eq 0 -and $albJson) {
    $albDns = ($albJson | ConvertFrom-Json).LoadBalancers[0].DNSName
    $testUrl = "http://$albDns/pr-$PrNumber/"
    Write-Host "Testing $testUrl ..."

    $statusCode = $null
    $body = ""
    try {
        $resp = Invoke-WebRequest -Uri $testUrl -UseBasicParsing -TimeoutSec 10
        $statusCode = [int]$resp.StatusCode
        $body = $resp.Content
    } catch {
        if ($_.Exception.Response) {
            $statusCode = [int]$_.Exception.Response.StatusCode
            if ($_.ErrorDetails -and $_.ErrorDetails.Message) {
                $body = $_.ErrorDetails.Message
            } else {
                try {
                    $stream = $_.Exception.Response.GetResponseStream()
                    if ($stream) {
                        $reader = New-Object System.IO.StreamReader($stream)
                        $body = $reader.ReadToEnd()
                        $reader.Close()
                    }
                } catch { }
            }
        } else {
            Write-Fail "HTTP request to $testUrl failed: $($_.Exception.Message)"
        }
    }

    if ($statusCode -eq 404 -and $body -match "No active preview environment matches this path") {
        Write-Pass "ALB returned expected 404 JSON for /pr-$PrNumber/: $body"
    } elseif ($null -ne $statusCode) {
        Write-Fail "Expected 404 JSON for /pr-$PrNumber/, got HTTP $statusCode with body: $body"
    }
} else {
    Write-Warn "Shared ALB '$AlbName' is not currently provisioned in $AwsRegion (okay if you destroyed infra/base to pause hourly billing)."
}

# ---------------------------------------------------------------------------
# 5. Terraform Lockfile & Git Hygiene
# ---------------------------------------------------------------------------
Write-Section "5. Terraform Lockfile & Git Status"

$lockFiles = Get-ChildItem -Path "infra" -Filter ".terraform.lock.hcl" -Recurse -Force -ErrorAction SilentlyContinue
if (-not $lockFiles) {
    Write-Warn "No .terraform.lock.hcl files found under infra/."
} else {
    $untrackedLocks = @()
    foreach ($file in $lockFiles) {
        $relPath = Resolve-Path -Path $file.FullName -Relative
        $relPath = $relPath -replace '^\.\\', '' -replace '\\', '/'
        git ls-files --error-unmatch $relPath *> $null
        if ($LASTEXITCODE -eq 0) {
            Write-Pass "Tracked in Git: $relPath"
        } else {
            Write-Warn "Untracked lockfile: $relPath (commit to pin identical AWS provider versions on Windows & Ubuntu)."
            $untrackedLocks += $relPath
        }
    }

    if ($untrackedLocks.Count -gt 0 -and $AutoCommitLockfile) {
        Write-Host "Auto-committing untracked lockfile(s)..." -ForegroundColor Cyan
        git add $untrackedLocks
        git commit -m "chore(terraform): track provider lockfile for reproducible CI runs"
        if ($LASTEXITCODE -eq 0) {
            Write-Pass "Committed lockfile(s). Run 'git push' when ready."
        } else {
            Write-Fail "Failed to commit lockfile(s)."
        }
    }
}

$dirty = git status --porcelain
if ([string]::IsNullOrWhiteSpace($dirty)) {
    Write-Pass "Working tree is clean."
} else {
    Write-Warn "Working tree has uncommitted changes:`n$dirty"
}

# ---------------------------------------------------------------------------
# 6. Credential Hygiene & IAM Key Check
# ---------------------------------------------------------------------------
Write-Section "6. Credential Hygiene & IAM Keys"

$secretMatches = git grep -n -E "(AKIA[0-9A-Z]{16}|aws_secret_access_key\s*=\s*['""][^'""]+)" 2>$null
if ($LASTEXITCODE -eq 1) {
    Write-Pass "No hardcoded AWS access keys detected in tracked repository files."
} elseif ($LASTEXITCODE -eq 0) {
    Write-Fail "Potential hardcoded AWS credentials found in tracked files:`n$secretMatches"
} else {
    Write-Warn "git grep secret scan returned unexpected exit code $LASTEXITCODE."
}

$iamKeysJson = aws iam list-access-keys --user-name $IamUser --output json 2>$null
if ($LASTEXITCODE -eq 0 -and $iamKeysJson) {
    $keys = @((($iamKeysJson | ConvertFrom-Json).AccessKeyMetadata))
    if ($keys.Count -eq 0) {
        Write-Pass "IAM user '$IamUser' has no active static access keys."
    } else {
        Write-Warn "IAM user '$IamUser' has $($keys.Count) access key(s) - confirm any previously exposed key is deleted/rotated:"
        foreach ($k in $keys) {
            Write-Host "       - KeyId: $($k.AccessKeyId) | Status: $($k.Status) | Created: $($k.CreateDate)" -ForegroundColor Yellow
        }
    }
} else {
    Write-Warn "Could not list IAM access keys for '$IamUser' (check manually in AWS IAM Console if you still need to rotate exposed keys)."
}

# ---------------------------------------------------------------------------
# 7. Block 3 Prep: GitHub Actions Node.js 20 Deprecation Check
# ---------------------------------------------------------------------------
Write-Section "7. Workflow Action Versions (Block 3 Prep)"

$workflowFiles = Get-ChildItem -Path ".github/workflows" -Include "*.yml", "*.yaml" -File -ErrorAction SilentlyContinue
$deprecatedHits = @()
foreach ($wf in $workflowFiles) {
    $matches = Select-String -Path $wf.FullName -Pattern "(actions/checkout@v4|aws-actions/configure-aws-credentials@v4)"
    foreach ($m in $matches) {
        $deprecatedHits += "$($wf.Name):$($m.LineNumber) -> $($m.Line.Trim())"
    }
}

if ($deprecatedHits.Count -eq 0) {
    Write-Pass "No Node.js 20 deprecated action tags (@v4) found in workflows."
} else {
    Write-Warn "Actions flagged for Node.js 20 deprecation (bump these during Block 3 workflow edits):"
    foreach ($hit in $deprecatedHits) {
        Write-Host "       - $hit" -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "=========================================" -ForegroundColor Cyan
Write-Host " Block 2 Exit Checklist Summary" -ForegroundColor Cyan
Write-Host "   PASS : $script:PassCount" -ForegroundColor Green
Write-Host "   WARN : $script:WarnCount" -ForegroundColor Yellow
Write-Host "   FAIL : $script:FailCount" -ForegroundColor Red
Write-Host "=========================================" -ForegroundColor Cyan

if ($script:FailCount -gt 0) {
    Write-Host "`nResolve [FAIL] items above before moving to Block 3." -ForegroundColor Red
    exit 1
} else {
    Write-Host "`nBlock 2 exit checks passed! Ready for Block 3 (previewctl + Infracost)." -ForegroundColor Green
    exit 0
}