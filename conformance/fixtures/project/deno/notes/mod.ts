/**
 * The conformance suite's sample Deno project provider (19 § Conformance,
 * PP-10 Deno): `Note`, an observable type whose objects live in the
 * provider's own store (`PP_STORE/notes.json`), and `Probe`, whose create
 * attempts what its `action` names — so the worker's permission flags
 * (19 § Allowances) show in the result. The test declares
 * `allow = { env = ["PP_*"], read = [store], write = [store] }` so the sample
 * can reach its store: every opt-in is in buldoz.toml.
 */
import * as project from "@buldoz-dev/buldoz/provider";

type Store = Record<string, project.Values>;

function storeDir(): string {
  const dir = Deno.env.get("PP_STORE");
  if (!dir) throw new project.Fatal("PP_STORE is not set");
  return dir;
}

function load(): Store {
  try {
    return JSON.parse(Deno.readTextFileSync(`${storeDir()}/notes.json`));
  } catch (error) {
    if (error instanceof Deno.errors.NotFound) return {};
    throw error;
  }
}

function save(data: Store): void {
  Deno.mkdirSync(storeDir(), { recursive: true });
  Deno.writeTextFileSync(`${storeDir()}/notes.json`, JSON.stringify(data));
}

function record(op: string, type: string, phase: string): void {
  const file = Deno.env.get("PP_CALLS");
  if (file) Deno.writeTextFileSync(file, JSON.stringify({ op, type, phase }) + "\n", { append: true });
}

/** A note in the provider's own store. */
export class Note extends project.Resource {
  static override description = "A note in the provider's own store.";
  static override fields = {
    text: project.input("string"),
    color: project.input("string", { default: "blue" }),
    token: project.input("string", { sensitive: true, required: false }),
    note_id: project.output("string", { identifier: true }),
    digest: project.output("string", { sensitive: true }),
  };

  create(desired: project.Values, ctx: project.Context): project.Values {
    record("create", ctx.type, ctx.phase);
    const data = load();
    const id = `n-${Object.keys(data).length + 1}`;
    const digest = `d-${String(desired.text).length}-${id}`;
    data[id] = { text: desired.text, color: desired.color ?? "blue", note_id: id, digest };
    save(data);
    ctx.log.info(`created ${id}`);
    return { note_id: id, digest };
  }

  read(identifier: project.Values, ctx: project.Context): project.Values | null {
    record("read", ctx.type, ctx.phase);
    return load()[identifier.note_id] ?? null;
  }

  update(identifier: project.Values, desired: project.Values, _prior: project.Values, ctx: project.Context) {
    record("update", ctx.type, ctx.phase);
    const data = load();
    const current = data[identifier.note_id];
    if (!current) throw new project.NotFound(`no note ${identifier.note_id}`);
    data[identifier.note_id] = { ...current, text: desired.text, color: desired.color ?? "blue" };
    save(data);
    return null;
  }

  delete(identifier: project.Values, _prior: project.Values, ctx: project.Context): void {
    record("delete", ctx.type, ctx.phase);
    const data = load();
    delete data[identifier.note_id];
    save(data);
  }
}

/** Attempts what `action` names (not observable: no read). */
export class Probe extends project.Resource {
  static override fields = {
    action: project.input("string"),
    target: project.input("string", { required: false }),
    probe_id: project.output("string", { identifier: true }),
    secret: project.output("string"),
  };

  async create(desired: project.Values, ctx: project.Context): Promise<project.Values> {
    const target = desired.target ?? "";
    switch (desired.action) {
      case "run":
        new Deno.Command("true").outputSync();
        break;
      case "net":
        await (await fetch(target)).body?.cancel();
        break;
      case "write":
        Deno.writeTextFileSync(target, "x");
        break;
      case "read":
        Deno.readTextFileSync(target);
        break;
      case "env":
        Deno.env.get(target);
        break;
      case "throttled":
        throw new project.Throttled("slow down", { code: "TooFast", retryAfter: 2 });
      case "secret":
        return { probe_id: "p-secret", secret: new project.Secret("s3cr3t-value-pp10") };
    }
    Deno.writeTextFileSync(`${ctx.tmp}/scratch`, String(desired.action)); // its temp dir: always writable
    return { probe_id: `p-${desired.action}` };
  }
}
