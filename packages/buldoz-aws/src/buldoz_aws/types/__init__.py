"""Type drivers of the native AWS provider, by registry type name."""

from __future__ import annotations

from .base import Driver
from .ec2 import SecurityGroup, SecurityGroupIngress, Subnet, Vpc
from .iam import Role
from .s3 import Bucket
from .sqs import Queue

DRIVERS: dict[str, Driver] = {d.type_name: d for d in (
    Queue(), Vpc(), Subnet(), SecurityGroup(), SecurityGroupIngress(), Role(), Bucket(),
)}
