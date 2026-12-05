"""SY-07: a secret lookup returns a handle, never a value."""
from _common import emit, node

from buldoz import synth as rt

handle = rt.call("secret", {"ref": "ssm:/demo/db-password"})["handle"]
# a store secret ref (ssm:) resolves through the program's aws backend (01 § Secret refs)
aws = {"aws.default": {"kind": "aws", "config": {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}}}
emit([node("db:main", Password=handle)], backends=aws)
