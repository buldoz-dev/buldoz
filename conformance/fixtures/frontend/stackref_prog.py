"""FE-20 (StackReference): exports and resources of another stack, read live."""
from buldoz import StackReference
from buldoz.providers import fake

net = StackReference("acme/network/net")
vpc_id = net.get_output("vpc_id")
details = net.get_output_details("db_password")
vpc = net.resource("net/vpc")

fake.Tagged("app", name=vpc_id.apply(lambda v: "app-" + v), labels=[vpc.cidr_block])
fake.Secretive("db", password=details.secret_value)
