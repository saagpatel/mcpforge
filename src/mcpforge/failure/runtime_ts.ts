/** Dependency-free failure runtime suitable for copying into generated servers.
 *
 * The validator deliberately supports only the JSON Schema subset used by the
 * synthetic fixtures: type, required, properties, items, and enum.
 */
export type FailureKind =
  | "timeout"
  | "malformed"
  | "cancelled"
  | "upstream_error"
  | "cursor_expired"
  | "page_shifted";

export type FailureContract = {
  retryable: boolean;
  partial_result_allowed: boolean;
};

export type Outcome = {
  status: "complete" | "incomplete" | "failed";
  failure: null | {
    kind: FailureKind;
    retryable: boolean;
    partial_result: boolean;
    detail: string;
  };
  items: unknown[];
};

type Schema = {
  type?: string;
  required?: string[];
  properties?: Record<string, Schema>;
  items?: Schema;
  enum?: unknown[];
};

type Step =
  | { emit: unknown }
  | { emit_raw: string }
  | { hang: true }
  | { cancel_after_steps: number };

export type Upstream = {
  name?: string;
  response_schema: Schema;
  script: Step[];
};

export type RuntimeOptions = {
  /** External caller cancellation. */
  signal?: AbortSignal;
  /** Shutdown budget after any failure, including late acquisition (default 1000ms). */
  cleanupTimeoutMs?: number;
  /** Observe the normalized cancellation outcome before cancellation escapes. */
  onCancelled?: (outcome: Outcome) => void;
};

/** An operation receives the runtime's cancellation signal and returns one
 * value or an async iterable of partial values. */
export type Operation =
  | ((signal: AbortSignal) => Promise<unknown> | AsyncIterable<unknown>)
  | AsyncIterable<unknown>;

const transientKinds = new Set<FailureKind>([
  "timeout", "upstream_error", "cursor_expired", "page_shifted",
]);

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`;
  if (value !== null && typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>).sort(([left], [right]) => left.localeCompare(right));
    return `{${entries.map(([key, child]) => `${JSON.stringify(key)}:${stableJson(child)}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

/** The TypeScript equivalent of mcpforge.contracts.resolve_outcome. */
export function resolveOutcome(
  contract: FailureContract,
  kind: FailureKind,
  havePartial: boolean,
  detail: string,
): Outcome {
  const partial = contract.partial_result_allowed && havePartial && kind !== "cancelled";
  return {
    status: partial ? "incomplete" : "failed",
    failure: {
      kind,
      retryable: contract.retryable && transientKinds.has(kind),
      partial_result: partial,
      detail,
    },
    items: [],
  };
}

function schemaError(value: unknown, schema: Schema, path = "$" ): string | undefined {
  if (schema.enum && !schema.enum.some((candidate) => stableJson(candidate) === stableJson(value))) {
    return `${path} is not an allowed enum value`;
  }
  if (schema.type) {
    const valid = schema.type === "object"
      ? value !== null && typeof value === "object" && !Array.isArray(value)
      : schema.type === "array"
        ? Array.isArray(value)
        : schema.type === "integer"
          ? typeof value === "number" && Number.isInteger(value)
          : schema.type === "number"
            ? typeof value === "number" && Number.isFinite(value)
            : schema.type === "null"
              ? value === null
              : typeof value === schema.type;
    if (!valid) return `${path} must be ${schema.type}`;
  }
  if (value !== null && typeof value === "object" && !Array.isArray(value)) {
    const objectValue = value as Record<string, unknown>;
    for (const key of schema.required ?? []) {
      if (!Object.hasOwn(objectValue, key)) return `${path}.${key} is required`;
    }
    for (const [key, childSchema] of Object.entries(schema.properties ?? {})) {
      if (Object.hasOwn(objectValue, key)) {
        const error = schemaError(objectValue[key], childSchema, `${path}.${key}`);
        if (error) return error;
      }
    }
  }
  if (Array.isArray(value) && schema.items) {
    for (let index = 0; index < value.length; index += 1) {
      const error = schemaError(value[index], schema.items, `${path}[${index}]`);
      if (error) return error;
    }
  }
  return undefined;
}

function errorOutcome(contract: FailureContract, kind: FailureKind, partial: unknown[], detail: string): Outcome {
  const resolved = resolveOutcome(contract, kind, partial.length > 0, detail);
  return { ...resolved, items: resolved.status === "incomplete" ? [...partial] : [] };
}

/** Keep decoding failures and the operation's own timeouts distinguishable. Names
 * also match errors that were created in another realm; a fatal TextDecoder is
 * recognized by the code Node.js sets. */
function failureKind(error: unknown): FailureKind {
  if (error === null || typeof error !== "object") return "upstream_error";
  const { name, code } = error as { name?: unknown; code?: unknown };
  if (name === "SyntaxError" || code === "ERR_ENCODING_INVALID_ENCODED_DATA") return "malformed";
  return name === "TimeoutError" ? "timeout" : "upstream_error";
}

const failureDetails: Partial<Record<FailureKind, string>> = {
  timeout: "upstream timed out",
  malformed: "upstream returned malformed data",
  cancelled: "upstream cancelled",
};

/** A stream whose items are always ready never lets a timer or abort event run. */
const yieldEveryMs = 10;

/** Execute an upstream operation inside the failure contract.
 *
 * `operation` receives an AbortSignal and may return a single value or an
 * async iterable. Streamed values are validated as they arrive, so allowed
 * partial results survive timeout and malformed-data outcomes. A `timeoutMs` of
 * Infinity means no deadline.
 *
 * docs/FAILURE-SEMANTICS.md has the table of states this follows. Only accept(),
 * finish(), fail() and cancel() change the result, and only while the call is open.
 * fail() and cancel() close it, disarm the deadline and let go of the item buffer.
 */
export async function callOperation(
  operation: Operation,
  contract: FailureContract,
  timeoutMs: number,
  responseSchema: Schema = {},
  options: RuntimeOptions = {},
): Promise<Outcome> {
  const controller = new AbortController();
  const deadline = performance.now() + Math.max(0, timeoutMs);
  let items: unknown[] = [];
  let outcome: Outcome | undefined;
  let closed = false;
  let cancelled = false;
  // Whether the operation has a step in flight that an abort may interrupt.
  let stepping = false;
  let timeoutId: ReturnType<typeof setTimeout> | undefined;
  let announce!: () => void;
  const closing = new Promise<void>((resolve) => { announce = resolve; });

  // Work that never suspends can starve the timer that watches the deadline.
  const late = () => performance.now() >= deadline;
  const close = (kind: FailureKind) => {
    outcome = errorOutcome(contract, kind, items, failureDetails[kind] ?? "upstream failed");
    items = [];
    closed = true;
    clearTimeout(timeoutId);
    announce();
  };
  /** Record the first failure. After the deadline that is always the timeout. */
  const fail = (kind: FailureKind) => {
    if (!closed) close(late() ? "timeout" : kind);
  };
  /** Take the end of the stream or of its cleanup, if it is in time. */
  const finish = () => {
    if (late()) fail("timeout");
  };
  /** Take a value that arrived in time. */
  const accept = (value: unknown) => {
    finish();
    if (closed) return;
    if (schemaError(value, responseSchema)) fail("malformed");
    else items.push(value);
  };
  /** Cancellation replaces an earlier failure and never returns items. */
  const cancel = () => {
    cancelled = true;
    close("cancelled");
    if (stepping) controller.abort("cancelled");
  };

  const nextOrAbort = async (iterator: AsyncIterator<unknown>) => {
    let stop!: () => void;
    const aborted = new Promise<undefined>((resolve) => {
      stop = () => resolve(undefined);
      controller.signal.addEventListener("abort", stop, { once: true });
    });
    try {
      // Observe late next() rejections after abort, without accumulating a new
      // race handler on the same pending abort promise for every streamed item.
      return await Promise.race([iterator.next(), aborted]);
    } finally {
      controller.signal.removeEventListener("abort", stop);
    }
  };
  const consume = async (iterator: AsyncIterator<unknown>): Promise<void> => {
    let yieldedAt = performance.now();
    while (!closed) {
      stepping = true;
      const next = await nextOrAbort(iterator);
      stepping = false;
      if (next === undefined || next.done) return finish();
      accept(next.value);
      if (performance.now() - yieldedAt >= yieldEveryMs) {
        await new Promise<void>((resolve) => setTimeout(resolve, 0));
        yieldedAt = performance.now();
      }
    }
  };
  const run = async (): Promise<void> => {
    if (closed) return;
    let iterator: AsyncIterator<unknown> | undefined;
    try {
      stepping = true;
      // Retain ownership of the factory after interruption: a late
      // iterable must still be acquired and closed without consuming it.
      const result = typeof operation === "function"
        ? await operation(controller.signal)
        : operation;
      stepping = false;
      if (result !== null && typeof result === "object" && Symbol.asyncIterator in result) {
        iterator = (result as AsyncIterable<unknown>)[Symbol.asyncIterator]();
        await consume(iterator);
      } else accept(result);
    } catch (error) {
      fail(failureKind(error));
    } finally {
      // Nothing aborts the signal from here on until the cleanup has settled.
      stepping = false;
      if (iterator?.return) await iterator.return();
    }
  };

  if (options.signal?.aborted) cancel();
  options.signal?.addEventListener("abort", cancel, { once: true });
  if (!closed && timeoutMs !== Infinity) {
    timeoutId = setTimeout(() => {
      fail("timeout");
      if (stepping) controller.abort("timeout");
    }, Math.max(0, timeoutMs));
  }
  // The one owner of the run, also after the caller has been released.
  const settled = run()
    .then(finish, (error: unknown) => fail(failureKind(error)))
    .then(() => controller.abort("released"));
  await Promise.race([settled, closing]);
  let cleanupTimedOut = false;
  if (closed) {
    // A non-cooperative factory or return() may outlive this finite budget.
    let budgetId: ReturnType<typeof setTimeout> | undefined;
    cleanupTimedOut = await Promise.race([
      settled.then(() => false),
      new Promise<boolean>((resolve) => {
        budgetId = setTimeout(() => resolve(true), Math.max(0, options.cleanupTimeoutMs ?? 1000));
      }),
    ]);
    clearTimeout(budgetId);
  }
  clearTimeout(timeoutId);
  options.signal?.removeEventListener("abort", cancel);
  // A late run still refers to these variables, so take the result away from it.
  const result: Outcome = outcome ?? { status: "complete", failure: null, items };
  outcome = undefined;
  items = [];
  if (cleanupTimedOut && result.failure) result.failure.detail += "; cleanup_timed_out";
  if (cancelled) {
    options.onCancelled?.(result);
    throw new Error("cancelled");
  }
  return result;
}

/** Run a descriptor's deterministic script and normalize its outcome.
 *
 * A hang is an unresolved promise, so timeout behavior is event-driven rather
 * than dependent on a racing sleep. Script cancellation is useful to exercise
 * the same caller-cancellation path as an AbortSignal.
 */
export async function callUpstream(
  upstream: Upstream,
  contract: FailureContract,
  timeoutMs: number,
  options: RuntimeOptions = {},
): Promise<Outcome> {
  const controller = new AbortController();
  const items: unknown[] = [];
  let cancellation: (() => void) | undefined;
  const cancelled = new Promise<never>((_resolve, reject) => {
    cancellation = () => reject(new Error("cancelled"));
  });
  controller.signal.addEventListener("abort", () => {
    if (controller.signal.reason === "cancelled") cancellation?.();
  });
  const onAbort = () => controller.abort("cancelled");
  if (options.signal?.aborted) onAbort();
  options.signal?.addEventListener("abort", onAbort, { once: true });

  const run = async (): Promise<Outcome> => {
    let cancelAfter: number | undefined;
    if (controller.signal.aborted) throw new Error("cancelled");
    for (const step of upstream.script) {
      if ("cancel_after_steps" in step) {
        cancelAfter = step.cancel_after_steps;
        if (cancelAfter === 0) {
          controller.abort("cancelled");
          throw new Error("cancelled");
        }
        continue;
      }
      if ("hang" in step) {
        if (cancelAfter !== undefined && cancelAfter > 0) cancelAfter -= 1;
        if (cancelAfter === 0) controller.abort("cancelled");
        await new Promise<never>((_resolve, reject) => {
          const stop = () => reject(new Error(String(controller.signal.reason ?? "cancelled")));
          if (controller.signal.aborted) stop();
          else controller.signal.addEventListener("abort", stop, { once: true });
        });
      }
      let value: unknown;
      if ("emit_raw" in step) {
        try {
          value = JSON.parse(step.emit_raw);
        } catch {
          return errorOutcome(contract, "malformed", items, "upstream returned malformed data");
        }
      } else if ("emit" in step) {
        value = step.emit;
      } else {
        throw new Error("invalid upstream step");
      }
      const validationError = schemaError(value, upstream.response_schema);
      if (validationError) return errorOutcome(contract, "malformed", items, "upstream returned malformed data");
      items.push(value);
      if (cancelAfter !== undefined && cancelAfter > 0) {
        cancelAfter -= 1;
        if (cancelAfter === 0) {
          controller.abort("cancelled");
          throw new Error("cancelled");
        }
      }
    }
    return { status: "complete", failure: null, items };
  };

  let timeoutId: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_resolve, reject) => {
    timeoutId = setTimeout(() => {
      controller.abort("timeout");
      reject(new Error("timeout"));
    }, Math.max(0, timeoutMs));
  });
  try {
    return await Promise.race([run(), timeout, cancelled]);
  } catch (error) {
    const reason = error instanceof Error ? error.message : "upstream error";
    if (reason === "cancelled") {
      const outcome = errorOutcome(contract, "cancelled", items, "upstream cancelled");
      options.onCancelled?.(outcome);
      throw error;
    }
    if (reason === "timeout") return errorOutcome(contract, "timeout", items, "upstream timed out");
    return errorOutcome(contract, "upstream_error", items, reason);
  } finally {
    if (timeoutId !== undefined) clearTimeout(timeoutId);
    options.signal?.removeEventListener("abort", onAbort);
    controller.abort("released");
  }
}
