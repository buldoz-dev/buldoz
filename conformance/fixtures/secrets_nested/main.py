"""DX audit E1: secrets nested inside a property (a Lambda function's
`Environment.Variables`, a container's command line). `fake:Function` is a
test-only type (fake-function.json, added to the fake bundle by the test):
the fake cloud echoes both properties in its reads, in clear.

- `Environment.Variables.DB_PASSWORD`: a given secret (store ref);
- `Environment.Variables.API_TOKEN`: a literal the program marks sensitive;
- `Command[1]`: the secret in a list; `Command[2]`: an interp over it;
- `Auth.Token`: a plain literal at a path the registry marks sensitive.

Config keys: `mode` (the plain `MODE` variable: changing it updates the
function, which echoes everything back), `token` (API_TOKEN), `fn_name`
(renames `fn`, aliased to its old address: a move inside the stack)."""
from buldoz import Config, Output, ResourceOptions
from buldoz.providers import fake

config = Config()
pw = config.require_secret("db_password")
fn_name = config.get("fn_name") or "fn"
fake.Function(
    fn_name, name="sc-fn",
    opts=ResourceOptions(aliases=["fn"]) if fn_name != "fn" else None,
    auth={"token": "auth-literal-0123456789"},
    environment={"variables": {
        "DB_PASSWORD": pw,
        "API_TOKEN": Output.secret(config.get("token") or "nested-token-0123456789"),
        "MODE": config.get("mode") or "prod",
    }},
    command=["serve", pw, Output.concat("--password=", pw)],
)
