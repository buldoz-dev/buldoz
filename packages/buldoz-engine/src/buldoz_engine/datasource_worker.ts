/**
 * Runs one user data source of a Deno program, outside the synth sandbox
 * (06 § User data sources). The Python runtime's worker is
 * `datasource_worker.py`; this is the same contract for `[project] runtime =
 * "deno"`, run by the engine as
 *
 *     deno run --quiet --no-prompt --cached-only --no-lock
 *       --allow-read --allow-net --allow-env <this file>
 *
 * with the program root as the working directory (the program's `deno.json`
 * resolves `@buldoz-dev/buldoz`), network allowed and the resolve-phase
 * credentials in the environment (10).
 *
 * stdin: `{"root": <program root>, "name": "module:function", "file":
 * <module file>, "args": {...}}`
 * stdout: `{"value": <JSON>}` or `{"error": {"type", "message"}}`
 *
 * The module is imported by the checked file's own path (no name shadowing
 * to guard against, unlike Python); the export must carry the front-end's
 * `dataSource` marker (`__buldoz_data_source__`, 06 § User data sources ◆).
 * The wrapper's `__wrapped__` is preferred so the worker runs the user's
 * body, not the RPC stub the front-end puts in its place.
 */

const MARK = "__buldoz_data_source__";

// deno-lint-ignore no-explicit-any
type Json = any;

async function run(request: Json): Promise<string> {
  const name: string = request.name;
  const functionName = name.slice(name.indexOf(":") + 1);
  const url = new URL(`file://${request.file}`).href;
  const module = await import(url);
  const exported = module[functionName];
  if (typeof exported !== "function" || !exported[MARK]) {
    throw new TypeError(
      `${name} is not decorated as a data source: export const ${functionName} = ` +
        `dataSource("${functionName}", …) at the top level of the module`,
    );
  }
  const target = exported.__wrapped__ ?? exported;
  const value = await target(request.args ?? {});
  return JSON.stringify({ value: value === undefined ? null : value });
}

async function main(): Promise<void> {
  const request = JSON.parse(await new Response(Deno.stdin.readable).text());
  let out: string;
  try {
    out = await run(request);
  } catch (error) {
    const err = error instanceof Error ? error : new Error(String(error));
    out = JSON.stringify({ error: { type: err.name, message: err.message } });
  }
  const bytes = new TextEncoder().encode(out);
  let done = 0;
  while (done < bytes.length) done += await Deno.stdout.write(bytes.subarray(done));
}

await main();
