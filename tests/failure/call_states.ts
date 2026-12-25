/** Run the cases of test_call_states.py on a fake clock and print one log per case. */
import { readFileSync } from "node:fs";

const { callOperation } = await import(process.argv[2]);
const cases = JSON.parse(readFileSync(0, "utf8"));
const realImmediate = globalThis.setImmediate;
const turn = () => new Promise<void>((resolve) => realImmediate(resolve));
const errors: string[] = [];
process.on("unhandledRejection", (error) => errors.push(String(error)));

let now = 0;
let nextId = 1;
const timers = new Map<number, { at: number; run: () => void }>();
performance.now = () => now;
globalThis.setTimeout = ((run: () => void, ms = 0) => {
  timers.set(nextId, { at: now + ms, run });
  return nextId++;
}) as unknown as typeof setTimeout;
globalThis.clearTimeout = ((id: number) => { timers.delete(id); }) as typeof clearTimeout;

async function advance(done: () => boolean) {
  await turn();
  while (!done() && timers.size) {
    const [id, timer] = [...timers].reduce((a, b) => (b[1].at < a[1].at ? b : a));
    timers.delete(id);
    now = Math.max(now, timer.at);
    timer.run();
    await turn();
  }
}

async function pause([mode, ms]: [string, number]) {
  if (mode === "block") now += ms;
  else await new Promise<void>((resolve) => setTimeout(resolve, ms));
}

function fail(what: string) {
  if (what === "error") throw new Error("private");
  if (what === "decode") JSON.parse("{bad");
  if (what === "own_timeout") throw new DOMException("private", "TimeoutError");
}

async function runCase(spec: any) {
  now = 0;
  timers.clear();
  const log: any = { events: [], cancelled: null, interrupted: false, kept: 0 };
  const refs: WeakRef<object>[] = [];
  const caller = new AbortController();
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const note = (name: string) => { log.events.push([name, now]); };
  const deliver = (name: string) => {
    note(name);
    if (name === "invalid") return "invalid";
    const item = { value: refs.length };
    refs.push(new WeakRef(item));
    return item;
  };
  const operation = async (signal: AbortSignal) => {
    await pause(spec.factory);
    if (spec.shape === "scalar") {
      if (spec.last !== "end" && spec.last !== "invalid") note(spec.last);
      fail(spec.last);
      return deliver(spec.last === "end" ? "item" : spec.last);
    }
    let step = 0;
    return { [Symbol.asyncIterator]: () => ({
      async next() {
        const delay = spec.steps[step++];
        await pause(delay);
        if (step < spec.steps.length) return { done: false, value: deliver("item") };
        if (spec.last === "hang") await new Promise(() => {});
        if (spec.last === "invalid") return { done: false, value: deliver("invalid") };
        note(spec.last);
        fail(spec.last);
        return { done: true, value: undefined };
      },
      async return() {
        log.events.push(["closing", now]);
        const before = signal.aborted;
        await pause(spec.cleanup);
        if (spec.closes === "hang") await gate;
        log.interrupted ||= signal.aborted !== before;
        note(`closed:${spec.closes}`);
        fail(spec.closes);
        return { done: true, value: undefined };
      },
    }) };
  };
  let settled = false;
  let recorded: unknown;
  for (const at of spec.cancels) {
    setTimeout(() => {
      if (!settled) log.cancelled ??= now;
      caller.abort();
    }, at);
  }
  void callOperation(operation, { retryable: true, partial_result_allowed: spec.partial },
    spec.timeout ?? Infinity, { type: "object" },
    { signal: caller.signal, onCancelled: (outcome: unknown) => { recorded = outcome; } })
    .then((outcome: { items: unknown[] }) => {
      // Only count the items, so that nothing here keeps them alive.
      log.outcome = { ...outcome, items: outcome.items.length };
    }, (error: Error) => {
      log.outcome = error.message === "cancelled" && recorded ? "cancelled" : String(error);
    }).then(() => { settled = true; log.returned = now; });
  await advance(() => settled);
  if (!log.events.some(([name]: [string]) => name.startsWith("closed"))) {
    (globalThis as any).gc();
    log.kept = refs.filter((ref) => ref.deref()).length;
  }
  release();
  await advance(() => false);
  return log;
}

const logs = [];
for (const spec of cases) logs.push(await runCase(spec));
process.stdout.write(JSON.stringify({ logs, errors }));
