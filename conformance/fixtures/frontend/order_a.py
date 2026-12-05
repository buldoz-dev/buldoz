from buldoz.providers import fake

a = fake.Tagged("a", name="a")
fake.Parent("b", description=a.arn)
fake.Parent("c", name="c")
