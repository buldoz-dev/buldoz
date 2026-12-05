"""FE-10: two providers, no default provider config, a resource without provider=."""
from buldoz.providers import fake

fake.Provider("a", region="eu-west-1", account="1")
fake.Provider("b", region="eu-west-2", account="1")
fake.Parent("p")
