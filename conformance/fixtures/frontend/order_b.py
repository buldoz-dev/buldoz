from buldoz.providers import fake

fake.Parent("c", name="c")
a = fake.Tagged("a", name="a")
fake.Parent("b", description=a.arn)
