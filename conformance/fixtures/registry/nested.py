"""RG-10: one fake:Composite with a nested value the fake can leave out."""
from buldoz.providers import fake

fake.Composite("comp", name="nested-comp", encryption={"Algorithm": "AES256"})
