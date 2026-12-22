/**
 * The TypeScript twin of the conformance suite's sample project provider
 * (fixtures/project/hooks, 19 § Conformance): `Webhook` (observable, `tags`
 * ownership, a sensitive input), `Marker` (not observable: no read) and
 * `ApiKey` (observable, `state_only`, a generated sensitive output) — the
 * same declarations, so the same compiled entries — for the contract kit run
 * against the Deno worker (PP-02, Deno). Its "remote API" is a JSON file per
 * type under `PP_STORE`; `PP_STORE/inject.json` (`{"<op>:<type>": "<error
 * class>"}`) makes the next such operation raise that taxonomy class.
 *
 * Synchronous file operations only: the worker runs one operation's file
 * work at a time, so no lock is needed.
 */
import * as project from "@buldoz-dev/buldoz/provider";

type Store = Record<string, project.Values>;

const ERRORS: Record<string, typeof project.ProviderError> = {
  Transient: project.Transient,
  Throttled: project.Throttled,
  AlreadyExists: project.AlreadyExists,
  PreconditionFailed: project.PreconditionFailed,
  DependencyViolation: project.DependencyViolation,
  OperationInProgress: project.OperationInProgress,
  NotFound: project.NotFound,
  Invalid: project.Invalid,
  Forbidden: project.Forbidden,
  QuotaExceeded: project.QuotaExceeded,
  Fatal: project.Fatal,
};

function storeDir(): string {
  const dir = Deno.env.get("PP_STORE") || "/nonexistent-pp-store";
  Deno.mkdirSync(dir, { recursive: true });
  return dir;
}

function load(name: string): Store {
  try {
    return JSON.parse(Deno.readTextFileSync(`${storeDir()}/${name}`));
  } catch (error) {
    if (error instanceof Deno.errors.NotFound) return {};
    throw error;
  }
}

function save(name: string, data: Store): void {
  Deno.writeTextFileSync(`${storeDir()}/${name}`, JSON.stringify(data, null, 1));
}

/** Raises an injected error (one shot). */
function hooks(op: string, ctx: project.Context): void {
  const key = `${op}:${ctx.type}`;
  const inject = load("inject.json");
  const error = inject[key] as string | undefined;
  if (error === undefined) return;
  delete inject[key];
  save("inject.json", inject);
  throw new ERRORS[error](`injected ${error} on ${key}`, { code: `Injected${error}` });
}

function newId(prefix: string): string {
  return prefix + crypto.randomUUID().replaceAll("-", "").slice(0, 10);
}

function put(type: string, id: string, values: project.Values): void {
  const data = load(`${type}.json`);
  data[id] = values;
  save(`${type}.json`, data);
}

function drop(type: string, id: string): void {
  const data = load(`${type}.json`);
  delete data[id]; // idempotent: absent is done
  save(`${type}.json`, data);
}

function withoutToken(values: project.Values): project.Values {
  const { token: _token, ...rest } = values;
  return rest;
}

/** A webhook registered on an internal API (observable, tags ownership). */
export class Webhook extends project.Resource {
  static override description = "A webhook registered on an internal API (observable, tags ownership).";
  static override ownership = "tags" as const;
  static override fields = {
    url: project.input("string"),
    token: project.input("string", { sensitive: true, required: false }),
    labels: project.input("object", { required: false, tags: true }),
    hook_id: project.output("string", { identifier: true }),
  };

  create(desired: project.Values, ctx: project.Context): project.Values {
    hooks("create", ctx);
    const id = newId("wh-");
    put("Webhook", id, { ...desired, hook_id: id });
    return { hook_id: id };
  }

  read(identifier: project.Values, ctx: project.Context): project.Values | null {
    hooks("read", ctx);
    const values = load("Webhook.json")[identifier.hook_id];
    return values === undefined ? null : withoutToken(values);
  }

  list(ctx: project.Context): project.Values[] {
    hooks("list", ctx);
    return Object.values(load("Webhook.json")).map(withoutToken);
  }

  update(identifier: project.Values, desired: project.Values, _prior: project.Values, ctx: project.Context): null {
    hooks("update", ctx);
    if (load("Webhook.json")[identifier.hook_id] === undefined) {
      throw new project.NotFound(`no webhook ${identifier.hook_id}`);
    }
    put("Webhook", identifier.hook_id, { ...desired, hook_id: identifier.hook_id });
    return null;
  }

  delete(identifier: project.Values, _prior: project.Values, ctx: project.Context): void {
    hooks("delete", ctx);
    drop("Webhook", identifier.hook_id);
  }
}

/** No read: not observable (19 § Not observable resources). */
export class Marker extends project.Resource {
  static override description = "No read: not observable (19 § Not observable resources). Every call";
  static override fields = {
    note: project.input("string"),
    slot: project.input("string", { required: false, createOnly: true }),
    marker_id: project.output("string", { identifier: true }),
  };

  create(desired: project.Values, ctx: project.Context): project.Values {
    hooks("create", ctx);
    const id = newId("mk-");
    put("Marker", id, { ...desired, marker_id: id });
    return { marker_id: id };
  }

  update(identifier: project.Values, desired: project.Values, _prior: project.Values, ctx: project.Context): null {
    hooks("update", ctx);
    put("Marker", identifier.marker_id, { ...desired, marker_id: identifier.marker_id });
    return null;
  }

  delete(identifier: project.Values | null, _prior: project.Values, ctx: project.Context): void {
    hooks("delete", ctx);
    if (identifier?.marker_id) drop("Marker", identifier.marker_id);
  }
}

/** An API key (observable, state_only): the secret is generated by the create and never readable again. */
export class ApiKey extends project.Resource {
  static override description = "An API key (observable, state_only): the secret is generated by the";
  static override fields = {
    name: project.input("string"),
    key_id: project.output("string", { identifier: true }),
    secret: project.output("string", { sensitive: true }),
  };

  create(desired: project.Values, ctx: project.Context): project.Values {
    hooks("create", ctx);
    const id = newId("key-");
    put("ApiKey", id, { ...desired, key_id: id });
    return { key_id: id, secret: "sk-" + crypto.randomUUID().replaceAll("-", "") };
  }

  read(identifier: project.Values, ctx: project.Context): project.Values | null {
    hooks("read", ctx);
    return load("ApiKey.json")[identifier.key_id] ?? null;
  }

  delete(identifier: project.Values, _prior: project.Values, ctx: project.Context): void {
    hooks("delete", ctx);
    drop("ApiKey", identifier.key_id);
  }
}
