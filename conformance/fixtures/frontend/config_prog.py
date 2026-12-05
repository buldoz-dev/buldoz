"""FE-20: Config, get_stack, get_project."""
from buldoz import Config, export, get_project, get_stack
from buldoz.providers import fake

c = Config()
fake.Parent("p", description=f"{get_project()}/{get_stack()}/{c.require('stage')}/{c.get('absent', 'dflt')}"
                              f"/{c.require_int('count') + 1}/{c.get_bool('flag')}/{Config('fake').require('region')}")
export("password", c.require_secret("db_password"))
