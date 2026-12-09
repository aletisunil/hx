/**
 * Late injection of per-turn context.
 *
 * Anything that changes during a session - the todo list, files modified since
 * they were read, git status - must NOT live in the system prompt: rewriting
 * the prefix invalidates the provider's cache on every turn.
 *
 * Injectors emit `<hx-reminder>` blocks. Each block is added to a user message
 * once, when that message joins the transcript, and stays there: the history
 * is append-only. A reminder is never stripped or regenerated afterwards,
 * because a thinking block is valid only in the conversation that produced
 * it - on models with preserved thinking, removing a reminder the model was
 * shown invalidates every later thinking block. A reminder that says what the
 * newest one already says is not added again; the model acts on the newest.
 */

import { compareCodePoints } from "../json.ts";
import { strip } from "../py.ts";
import { type Message, textBlock } from "./messages.ts";

export const REMINDER_OPEN = "<hx-reminder>";
export const REMINDER_CLOSE = "</hx-reminder>";

/** One block of late-injected context. */
export interface Injection {
  /** Injector name, for debugging via `/context`. */
  readonly source: string;
  readonly text: string;
  /** Higher priority renders closer to the end of the message. */
  readonly priority: number;
}

/** Returns the current injection, or `null` to contribute nothing this turn. */
export type Injector = () => Injection | null;

/** Holds the active injectors and applies them to a message list. */
export class InjectionRegistry {
  private injectors = new Map<string, Injector>();

  register(name: string, injector: Injector): void {
    this.injectors.set(name, injector);
  }

  unregister(name: string): void {
    this.injectors.delete(name);
  }

  /** Run every injector, drop `null` results, sort by priority then name so
   * output is deterministic (a reordered prefix is a cache miss). */
  collect(): Injection[] {
    const collected: Injection[] = [];
    for (const name of [...this.injectors.keys()].sort(compareCodePoints)) {
      let injection: Injection | null;
      try {
        injection = (this.injectors.get(name) as Injector)();
      } catch {
        // A broken injector must not kill the turn.
        continue;
      }
      if (injection !== null && strip(injection.text)) collected.push(injection);
    }
    return collected.sort(
      (a, b) => a.priority - b.priority || compareCodePoints(a.source, b.source),
    );
  }

  /**
   * `message` with the current reminders added, ready to join the transcript.
   *
   * Only a user message that has not been sent yet is annotated - the caller
   * calls this as it appends one. Nothing is added when no injector has
   * anything to say, or when the reminder is word for word the newest one
   * already in `history`.
   */
  annotate(message: Message, history: readonly Message[]): Message {
    if (message.role !== "user") return message;
    const injections = this.collect();
    if (injections.length === 0) return message;
    const block = render(injections);
    if (block === latestReminder(history)) return message;
    return { ...message, content: [...message.content, textBlock(block)] };
  }
}

/** The newest `<hx-reminder>` block in `history`, or `null` when there is none. */
export function latestReminder(history: readonly Message[]): string | null {
  for (let i = history.length - 1; i >= 0; i--) {
    const m = history[i] as Message;
    if (m.role !== "user") continue;
    for (let j = m.content.length - 1; j >= 0; j--) {
      const block = m.content[j];
      if (block?.type === "text" && isReminderText(block.text)) return strip(block.text);
    }
  }
  return null;
}

/** Whether a text block is a reminder this registry rendered. */
export const isReminderText = (text: string): boolean => strip(text).startsWith(REMINDER_OPEN);

/** Render injections into a single reminder-wrapped string. */
export function render(injections: Injection[]): string {
  const body = injections.map((i) => strip(i.text)).join("\n\n");
  return `${REMINDER_OPEN}\n${body}\n${REMINDER_CLOSE}`;
}
