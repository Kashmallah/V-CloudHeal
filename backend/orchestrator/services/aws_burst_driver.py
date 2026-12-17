"""Optional Hybrid Cloud Bursting driver using AWS Boto3 EC2 with cost guardrails."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

from ..config import settings

logger = logging.getLogger("vcloudheal.aws_burst")


@dataclass
class CloudBurstResult:
    success: bool
    instance_id: str
    public_ip: str | None
    private_ip: str | None
    mode: str
    command: str
    message: str
    duration_ms: float


class AWSBurstDriver:
    """Provisions and terminates AWS EC2 burst nodes via Boto3 or safe simulation."""

    def _use_live_boto3(self) -> bool:
        return not settings.aws_simulation_mode

    def _boto3_launch(self, vm_alias: str) -> CloudBurstResult:
        import boto3

        t0 = time.perf_counter()
        ec2 = boto3.client("ec2", region_name=settings.aws_region)
        params = {
            "ImageId": settings.aws_ami_id,
            "InstanceType": settings.aws_instance_type,
            "MinCount": 1,
            "MaxCount": 1,
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "Name", "Value": vm_alias},
                        {"Key": "Project", "Value": "V-CloudHeal"},
                        {"Key": "ManagedBy", "Value": "V-CloudHeal-Orchestrator"},
                    ],
                }
            ],
        }
        if settings.aws_subnet_id:
            params["SubnetId"] = settings.aws_subnet_id
        if settings.aws_security_group_id:
            params["SecurityGroupIds"] = [settings.aws_security_group_id]

        resp = ec2.run_instances(**params)
        inst = resp["Instances"][0]
        instance_id = inst["InstanceId"]
        waiter = ec2.get_waiter("instance_running")
        waiter.wait(InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 24})
        desc = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        return CloudBurstResult(
            success=True,
            instance_id=instance_id,
            public_ip=desc.get("PublicIpAddress"),
            private_ip=desc.get("PrivateIpAddress"),
            mode="boto3_live",
            command=f"boto3.client('ec2', region_name='{settings.aws_region}').run_instances(InstanceType='{settings.aws_instance_type}')",
            message=f"EC2 instance {instance_id} running in {settings.aws_region}",
            duration_ms=elapsed,
        )

    def _boto3_terminate(self, instance_id: str) -> tuple[bool, str, float]:
        import boto3

        t0 = time.perf_counter()
        ec2 = boto3.client("ec2", region_name=settings.aws_region)
        ec2.terminate_instances(InstanceIds=[instance_id])
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        return True, f"Terminated AWS EC2 instance {instance_id}", elapsed

    async def launch_burst_instance(self, vm_alias: str, slot_index: int = 1) -> CloudBurstResult:
        cmd_str = (
            f"boto3.client('ec2', region_name='{settings.aws_region}').run_instances("
            f"ImageId='{settings.aws_ami_id}', InstanceType='{settings.aws_instance_type}', MinCount=1, MaxCount=1)"
        )
        if self._use_live_boto3():
            try:
                return await asyncio.to_thread(self._boto3_launch, vm_alias)
            except Exception as exc:
                logger.warning("Live Boto3 launch failed (%s); reporting error", exc)
                return CloudBurstResult(
                    success=False,
                    instance_id="",
                    public_ip=None,
                    private_ip=None,
                    mode="boto3_live",
                    command=cmd_str,
                    message=f"AWS EC2 launch failed: {exc}",
                    duration_ms=0.0,
                )

        t0 = time.perf_counter()
        await asyncio.sleep(0.25)
        fake_id = f"i-0{uuid.uuid4().hex[:16]}"
        pub_ip = f"54.210.{100 + slot_index}.{40 + slot_index}"
        priv_ip = f"172.31.10.{20 + slot_index}"
        elapsed = round((time.perf_counter() - t0) * 1000.0 + 1450.0, 2)
        return CloudBurstResult(
            success=True,
            instance_id=fake_id,
            public_ip=pub_ip,
            private_ip=priv_ip,
            mode="simulated",
            command=cmd_str,
            message=f"Simulated AWS EC2 {settings.aws_instance_type} burst instance {fake_id} launched in {settings.aws_region}",
            duration_ms=elapsed,
        )

    async def terminate_burst_instance(self, instance_id: str, mode: str = "simulated") -> tuple[bool, str, str, float]:
        cmd_str = f"boto3.client('ec2', region_name='{settings.aws_region}').terminate_instances(InstanceIds=['{instance_id}'])"
        if mode == "boto3_live" and self._use_live_boto3():
            try:
                ok, msg, ms = await asyncio.to_thread(self._boto3_terminate, instance_id)
                return ok, cmd_str, msg, ms
            except Exception as exc:
                return False, cmd_str, f"AWS EC2 terminate error: {exc}", 0.0
        t0 = time.perf_counter()
        await asyncio.sleep(0.1)
        ms = round((time.perf_counter() - t0) * 1000.0 + 120.0, 2)
        return True, cmd_str, f"Terminated burst EC2 instance {instance_id} to prevent billing", ms


aws_burst_driver = AWSBurstDriver()
