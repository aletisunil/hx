/**
 * Provider protocol.
 *
 * A provider converts an `AssembledContext` into wire format, streams the
 * response, and converts it back into core message types. All provider-specific
 * quirks - cache markers, reasoning fields, tool-call encodings - stay behind
 * this boundary.
 */

import type { AssembledContext } from "../core/context.ts";
import type { StopReason } from "../core/messages.ts";
import { type PlanWindow, type TurnUsage, turnUsage } from "../core/usage.ts";
import { certificateFailure } from "../net.ts";

/** A chunk off the wire. */
export interface StreamDelta {
  readonly kind: "delta";
  readonly text?: string | null;
  readonly thinking?: string | null;
  /** Opaque provider payload for the turn's reasoning, emitted once at the end
   * of the stream. Stored on the thinking block and never shown to the user. */
  readonly thinkingSignature?: string | null;
  readonly toolUseId?: string | null;
  readonly toolName?: string | null;
  /** Partial JSON for a tool call; accumulated by the consumer. */
  readonly toolInputJson?: string | null;
}

export interface StreamEnd {
  readonly kind: "end";
  readonly stopReason: StopReason;
  readonly usage: TurnUsage;
  /** The model's window as the backend reported it running this turn. */
  readonly contextWindow: number | null;
  readonly maxOutputTokens: number | null;
  /** The subscription's usage windows as the backend reported them with this turn. */
  readonly planWindows: readonly PlanWindow[];
}

export type StreamItem = StreamDelta | StreamEnd;

export const delta = (fields: Omit<StreamDelta, "kind">): StreamDelta => ({
  kind: "delta",
  ...fields,
});

export function streamEnd(
  stopReason: StopReason,
  fields: Partial<Omit<StreamEnd, "kind" | "stopReason">> = {},
): StreamEnd {
  return {
    kind: "end",
    stopReason,
    usage: fields.usage ?? turnUsage(),
    contextWindow: fields.contextWindow ?? null,
    maxOutputTokens: fields.maxOutputTokens ?? null,
    planWindows: fields.planWindows ?? [],
  };
}

export interface ProviderRequest {
  readonly context: AssembledContext;
  readonly model: string;
  readonly maxTokens: number;
  readonly temperature: number | null;
  readonly stopSequences: readonly string[];
  readonly extra: Readonly<Record<string, unknown>>;
}

export interface Provider {
  readonly name: string;
  /**
   * The tool set must stay the same for the whole conversation. Set by a route
   * where a different set needs a new process on a rebuilt session, and every
   * earlier thinking block was produced under the old set. The loop then sends
   * every tool, and refuses when called the ones the mode or a skill rules out.
   */
  readonly stableTools?: boolean;
  /** Stream a completion. Throws `ProviderError` on failure; stops when `signal` aborts. */
  astream(request: ProviderRequest, signal: AbortSignal): AsyncGenerator<StreamItem>;
  aclose(): Promise<void>;
}

/**
 * Transport or API failure. `retryable` says whether the loop should retry with
 * backoff (429, 5xx, connection resets) rather than surfacing to the user;
 * `planWindows` carries the subscription's usage windows when the refusal
 * reported them - a limit reached is the moment they matter most.
 */
/**
 * A request that got no response, as a provider error. A certificate failure
 * says what to do about it and is not retried: another attempt meets the same
 * certificate. Anything else - a reset, a refused connection - is retried.
 */
export function unreached(error: unknown): ProviderError {
  const certificate = certificateFailure(error);
  if (certificate !== null) return new ProviderError(certificate);
  return new ProviderError((error as Error).message, { retryable: true });
}

export class ProviderError extends Error {
  override name = "ProviderError";
  readonly status: number | null;
  readonly retryable: boolean;
  readonly planWindows: readonly PlanWindow[];

  constructor(
    message: string,
    options: {
      status?: number | null;
      retryable?: boolean;
      planWindows?: readonly PlanWindow[];
    } = {},
  ) {
    super(message);
    this.status = options.status ?? null;
    this.retryable = options.retryable ?? false;
    this.planWindows = options.planWindows ?? [];
  }
}
