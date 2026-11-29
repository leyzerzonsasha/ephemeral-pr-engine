#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import Any


@dataclass
class Finding:
    region: str
    service: str
    resource: str
    est_cost: str


def aws_json(args: list[str]) -> tuple[dict[str, Any] | list[Any] | None, str | None]:
    res = subprocess.run(
        ["aws", *args, "--output", "json"],
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip().splitlines()
        msg = err[-1] if err else f"exit {res.returncode}"
        return None, msg
    if not res.stdout.strip():
        return {}, None
    return json.loads(res.stdout), None


def scan_region(region: str) -> tuple[list[Finding], list[str]]:
    findings: list[Finding] = []
    skipped: list[str] = []

    def check(service_label: str, args: list[str]) -> Any | None:
        data, err = aws_json([*args, "--region", region])
        if err:
            if any(k in err for k in ("AccessDenied", "UnauthorizedOperation", "AuthFailure", "OptInRequired")):
                skipped.append(f"{region}:{service_label} (no access)")
            else:
                skipped.append(f"{region}:{service_label} ({err[:80]})")
            return None
        return data

    # 1. Application / Network Load Balancers (ELBv2)
    data = check("elbv2", ["elbv2", "describe-load-balancers"])
    if isinstance(data, dict):
        for lb in data.get("LoadBalancers", []):
            findings.append(
                Finding(
                    region,
                    f"ELBv2 ({lb.get('Type', 'alb')})",
                    f"{lb.get('LoadBalancerName')} [{lb.get('State', {}).get('Code')}]",
                    "~$0.0225/hr + LCU (~$16-22/mo)",
                )
            )

    # 2. Classic Load Balancers (ELB v1)
    data = check("elb", ["elb", "describe-load-balancers"])
    if isinstance(data, dict):
        for lb in data.get("LoadBalancerDescriptions", []):
            findings.append(
                Finding(region, "Classic ELB", lb.get("LoadBalancerName", "unknown"), "~$0.025/hr")
            )

    # 3. ECS Running Services & Tasks (Fargate has no free tier)
    data = check("ecs", ["ecs", "list-clusters"])
    if isinstance(data, dict):
        for cluster_arn in data.get("clusterArns", []):
            cluster_name = cluster_arn.split("/")[-1]
            svcs = check("ecs-services", ["ecs", "list-services", "--cluster", cluster_arn])
            if isinstance(svcs, dict):
                for s in svcs.get("serviceArns", []):
                    findings.append(
                        Finding(
                            region,
                            "ECS Service",
                            f"{cluster_name}/{s.split('/')[-1]}",
                            "Fargate compute + $0.005/hr public IPv4",
                        )
                    )
            tasks = check("ecs-tasks", ["ecs", "list-tasks", "--cluster", cluster_arn])
            if isinstance(tasks, dict):
                for t in tasks.get("taskArns", []):
                    findings.append(
                        Finding(
                            region,
                            "ECS Task",
                            f"{cluster_name}/{t.split('/')[-1]}",
                            "Fargate vCPU/RAM billed per second",
                        )
                    )

    # 4. EC2 Instances
    data = check(
        "ec2",
        [
            "ec2",
            "describe-instances",
            "--filters",
            "Name=instance-state-name,Values=pending,running,stopping,stopped",
        ],
    )
    if isinstance(data, dict):
        for r in data.get("Reservations", []):
            for inst in r.get("Instances", []):
                state = inst.get("State", {}).get("Name")
                itype = inst.get("InstanceType")
                iid = inst.get("InstanceId")
                pub_ip = " + Public IPv4" if inst.get("PublicIpAddress") else ""
                note = f"EC2 {itype}{pub_ip}" if state == "running" else "Stopped (EBS still bills)"
                findings.append(Finding(region, f"EC2 ({state})", f"{iid} ({itype})", note))

    # 5. EBS Volumes
    data = check("ebs", ["ec2", "describe-volumes"])
    if isinstance(data, dict):
        for vol in data.get("Volumes", []):
            findings.append(
                Finding(
                    region,
                    f"EBS ({vol.get('State')})",
                    f"{vol.get('VolumeId')} ({vol.get('Size')} GB {vol.get('VolumeType')})",
                    "~$0.08-$0.10/GB-mo",
                )
            )

    # 6. NAT Gateways
    data = check(
        "nat-gw",
        ["ec2", "describe-nat-gateways", "--filter", "Name=state,Values=pending,available"],
    )
    if isinstance(data, dict):
        for nat in data.get("NatGateways", []):
            findings.append(
                Finding(
                    region,
                    "NAT Gateway",
                    f"{nat.get('NatGatewayId')} [{nat.get('State')}]",
                    "~$0.045/hr (~$32+/mo)",
                )
            )

    # 7. Elastic IPs
    data = check("eip", ["ec2", "describe-addresses"])
    if isinstance(data, dict):
        for addr in data.get("Addresses", []):
            status = "attached" if addr.get("AssociationId") else "UNATTACHED"
            findings.append(
                Finding(
                    region,
                    f"Elastic IP ({status})",
                    f"{addr.get('PublicIp')} ({addr.get('AllocationId')})",
                    "$0.005/hr (~$3.65/mo)",
                )
            )

    # 8. VPC Interface Endpoints
    data = check(
        "vpce",
        [
            "ec2",
            "describe-vpc-endpoints",
            "--filters",
            "Name=vpc-endpoint-type,Values=Interface",
            "Name=vpc-endpoint-state,Values=pending,available",
        ],
    )
    if isinstance(data, dict):
        for ep in data.get("VpcEndpoints", []):
            findings.append(
                Finding(
                    region,
                    "VPC Interface Endpoint",
                    f"{ep.get('VpcEndpointId')} ({ep.get('ServiceName')})",
                    "~$0.01/hr per AZ",
                )
            )

    # 9. RDS Instances
    data = check("rds", ["rds", "describe-db-instances"])
    if isinstance(data, dict):
        for db in data.get("DBInstances", []):
            findings.append(
                Finding(
                    region,
                    f"RDS ({db.get('DBInstanceStatus')})",
                    f"{db.get('DBInstanceIdentifier')} ({db.get('DBInstanceClass')})",
                    "Hourly compute + storage",
                )
            )

    # 10. EKS Clusters
    data = check("eks", ["eks", "list-clusters"])
    if isinstance(data, dict):
        for name in data.get("clusters", []):
            findings.append(Finding(region, "EKS Cluster", name, "$0.10/hr (~$73/mo)"))

    # 11. Secrets Manager
    data = check("secretsmanager", ["secretsmanager", "list-secrets"])
    if isinstance(data, dict):
        for sec in data.get("SecretList", []):
            findings.append(
                Finding(region, "Secrets Manager", sec.get("Name", "unknown"), "$0.40/secret-mo")
            )

    # 12. ECR Repositories with stored images
    data = check("ecr", ["ecr", "describe-repositories"])
    if isinstance(data, dict):
        for repo in data.get("repositories", []):
            rname = repo.get("repositoryName", "unknown")
            imgs = check("ecr-images", ["ecr", "describe-images", "--repository-name", rname])
            if isinstance(imgs, dict):
                details = imgs.get("imageDetails", [])
                if details:
                    total_mb = sum(d.get("imageSizeInBytes", 0) for d in details) / (1024 * 1024)
                    findings.append(
                        Finding(
                            region,
                            "ECR Storage",
                            f"{rname} ({len(details)} image(s), {total_mb:.1f} MB)",
                            "$0.10/GB-mo (pennies)",
                        )
                    )

    return findings, skipped


def scan_global() -> tuple[list[Finding], list[str]]:
    findings: list[Finding] = []
    skipped: list[str] = []

    data, err = aws_json(["route53", "list-hosted-zones"])
    if err:
        skipped.append(f"global:route53 ({err[:60]})")
    elif isinstance(data, dict):
        for hz in data.get("HostedZones", []):
            findings.append(
                Finding("global", "Route 53 Hosted Zone", hz.get("Name", "unknown"), "$0.50/mo")
            )

    return findings, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description="Check for active billable AWS resources.")
    parser.add_argument("--regions", nargs="+", default=["eu-west-1"], help="Regions to scan")
    parser.add_argument("--all-regions", action="store_true", help="Scan all enabled AWS regions")
    args = parser.parse_args()

    ident, err = aws_json(["sts", "get-caller-identity"])
    if err or not isinstance(ident, dict):
        print(f"[ERROR] AWS CLI not authenticated: {err}", file=sys.stderr)
        return 1

    print(f"Account: {ident.get('Account')} | Identity: {ident.get('Arn')}")

    regions = args.regions
    if args.all_regions:
        reg_data, reg_err = aws_json(["ec2", "describe-regions", "--query", "Regions[].RegionName"])
        if reg_err or not isinstance(reg_data, list):
            print(f"[ERROR] Could not list AWS regions: {reg_err}", file=sys.stderr)
            return 1
        regions = reg_data

    print(f"Scanning {len(regions)} region(s): {', '.join(regions)} ...\n")

    all_findings: list[Finding] = []
    all_skipped: list[str] = []

    g_findings, g_skipped = scan_global()
    all_findings.extend(g_findings)
    all_skipped.extend(g_skipped)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(regions))) as pool:
        futures = {pool.submit(scan_region, r): r for r in regions}
        for fut in concurrent.futures.as_completed(futures):
            f, s = fut.result()
            all_findings.extend(f)
            all_skipped.extend(s)

    if not all_findings:
        print("[ALL CLEAR] No active hourly/credit-burning resources found. Good night!")
    else:
        print(f"[WARNING] Found {len(all_findings)} billable resource(s):\n")
        for f in sorted(all_findings, key=lambda x: (x.region, x.service)):
            print(f"  - [{f.region}] {f.service:<24} | {f.resource:<38} | {f.est_cost}")

    if all_skipped:
        print(f"\n[INFO] Skipped {len(all_skipped)} check(s) due to IAM permissions or region settings.")
        if len(all_skipped) <= 10:
            for item in all_skipped:
                print(f"  - {item}")

    return 2 if all_findings else 0


if __name__ == "__main__":
    sys.exit(main())