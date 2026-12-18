import { createHash, randomUUID } from "node:crypto";
import { request } from "node:http";
import {
  type AbstractAgent,
  type BaseEvent,
  EventType,
  type RunAgentInput,
} from "@ag-ui/client";
import { defer, finalize, from, type Observable, switchMap, tap } from "rxjs";
import type { RegisteredAgent, RuntimeModel } from "./copilot";

export type IdleLearning = (
  input: RunAgentInput,
  next: Pick<AbstractAgent, "run">,
) => Observable<BaseEvent>;

type Data = Record<string, unknown>;
type Post = (
  path: "/begin" | "/end" | "/predict" | "/observe",
  body: Data,
) => Promise<Data | null>;

// No environment proxies, redirects or caller-supplied hosts. Never include
// connection errors, training data or secrets in the server's logs.
function loopback(token: string): Post {
  return (path, body) =>
    new Promise<Data | null>((resolve) => {
      const bytes = Buffer.from(JSON.stringify(body));
      const req = request(
        {
          host: "127.0.0.1",
          port: 8765,
          path,
          agent: false,
          method: "POST",
          signal: AbortSignal.timeout(path === "/predict" ? 5000 : 1500),
          headers: {
            authorization: `Bearer ${token}`,
            "content-type": "application/json",
            "content-length": bytes.length,
          },
        },
        (response) => {
          const chunks: Buffer[] = [];
          let length = 0;
          response.on("error", () => resolve(null));
          response.on("close", () => resolve(null));
          if (response.statusCode !== 200) {
            response.destroy();
            resolve(null);
            return;
          }
          response.on("data", (chunk: Buffer) => {
            length += chunk.length;
            if (length > 64 * 1024) {
              response.destroy();
              resolve(null);
              return;
            }
            chunks.push(chunk);
          });
          response.on("end", () => {
            try {
              const data = JSON.parse(Buffer.concat(chunks).toString("utf8"));
              resolve(data && typeof data === "object" ? data : null);
            } catch {
              resolve(null);
            }
          });
        },
      );
      req.on("error", () => resolve(null));
      req.end(bytes);
    });
}

const answers = {
  intent: ["billing", "technical", "account", "shipping", "refund", "other"],
  priority: ["low", "normal", "high", "urgent"],
  extract: ["orderId", "ticketId"],
  refund: ["review", "request_details", "ineligible"],
};

function validAnswer(
  job: keyof typeof answers,
  prompt: string,
  answer: unknown,
): answer is string {
  if (!validText(answer, 2000)) return false;
  try {
    const data = JSON.parse(answer);
    if (!data || typeof data !== "object" || JSON.stringify(data) !== answer) {
      return false;
    }
    const keys = Object.keys(data);
    if (job === "extract") {
      const ids = new Set(prompt.match(/[A-Za-z0-9_-]+/g));
      return (
        keys.length === 2 &&
        (data.orderId === null || data.orderId !== data.ticketId) &&
        answers.extract.every((key) => data[key] === null || ids.has(data[key]))
      );
    }
    const key = job === "refund" ? "recommendation" : job;
    return (
      keys.length === 1 && keys[0] === key && answers[job].includes(data[key])
    );
  } catch {
    return false;
  }
}

function directJob(input: RunAgentInput) {
  const [user] = input.messages;
  if (
    input.messages.length !== 1 ||
    user?.role !== "user" ||
    typeof user.content !== "string" ||
    input.resume?.length ||
    input.context?.length ||
    (input.forwardedProps as Data | undefined)?.darbotRun
  ) {
    return null;
  }
  const match = /^\[\[local:([a-z]+)\]\]\s+([\s\S]+)$/.exec(user.content);
  const prompt = match?.[2].trim();
  if (
    !match ||
    !Object.hasOwn(answers, match[1]) ||
    !prompt ||
    prompt.length > 4000
  ) {
    return null;
  }
  return { job: match[1] as keyof typeof answers, prompt, user };
}

function validText(text: unknown, max: number): text is string {
  return typeof text === "string" && text.length <= max && !!text.trim();
}

// Accept only a single text response. The built-in agent emits CHUNKs;
// AG-UI endpoints usually emit START / CONTENT / END. Neither a completed
// observable alone nor a partial answer followed by an error is evidence.
function capture(input: RunAgentInput, save: (answer: string) => void) {
  let state: "new" | "ready" | "text" | "chunks" | "ended" | "done" | "bad" =
    "new";
  let id: string | undefined;
  let answer = "";
  return tap<BaseEvent>({
    next(event) {
      if (state === "bad") return;
      const e = event as BaseEvent & Data;
      const sameRun = e.threadId === input.threadId && e.runId === input.runId;
      switch (e.type) {
        case EventType.RUN_STARTED:
          if (state !== "new" || !sameRun) break;
          state = "ready";
          return;
        case EventType.TEXT_MESSAGE_START:
          if (
            state !== "ready" ||
            e.role !== "assistant" ||
            typeof e.messageId !== "string"
          ) {
            break;
          }
          id = e.messageId;
          state = "text";
          return;
        case EventType.TEXT_MESSAGE_CONTENT:
        case EventType.TEXT_MESSAGE_CHUNK:
          if (e.type === EventType.TEXT_MESSAGE_CHUNK) {
            if (e.role !== undefined && e.role !== "assistant") break;
            if (state === "ready" && typeof e.messageId === "string") {
              id = e.messageId;
              state = "chunks";
            }
            if (state !== "chunks") break;
          } else if (state !== "text") break;
          if (
            (e.messageId !== id && !(state === "chunks" && !e.messageId)) ||
            typeof e.delta !== "string" ||
            answer.length + e.delta.length > 2000
          ) {
            break;
          }
          answer += e.delta;
          return;
        case EventType.TEXT_MESSAGE_END:
          if (state !== "text" || e.messageId !== id) break;
          state = "ended";
          return;
        case EventType.RUN_FINISHED:
          if (
            !sameRun ||
            (state !== "ended" && state !== "chunks") ||
            e.outcome != null ||
            e.interrupts != null ||
            e.error != null ||
            // A stopped built-in stream can emit a bare RUN_FINISHED.
            (state === "chunks" && e.finishReason !== "stop") ||
            (e.finishReason != null && e.finishReason !== "stop")
          ) {
            break;
          }
          state = "done";
          return;
      }
      // Tools, reasoning, state changes, multiple replies and unknown events.
      state = "bad";
    },
    complete() {
      if (state === "done" && validText(answer, 2000)) save(answer);
    },
  });
}

function localReply(
  input: RunAgentInput,
  job: string,
  prediction: Data,
  answer: string,
) {
  const ids = { threadId: input.threadId, runId: input.runId };
  const messageId = randomUUID();
  // Only text is emitted, including for refund recommendations. No tool
  // invocation or permission can be represented by the sidecar's response.
  const events = [
    { type: EventType.RUN_STARTED, ...ids },
    {
      type: EventType.CUSTOM,
      name: "darbot.local_model",
      value: { job, route: prediction.route, model: prediction.model },
    },
    { type: EventType.TEXT_MESSAGE_START, role: "assistant", messageId },
    { type: EventType.TEXT_MESSAGE_CONTENT, messageId, delta: answer },
    { type: EventType.TEXT_MESSAGE_END, messageId },
    { type: EventType.RUN_FINISHED, ...ids, finishReason: "stop" },
  ];
  return from(events);
}

export function idleLearningFor(
  actorId: string,
  profile: RegisteredAgent,
  model: RuntimeModel,
  instructions: string | null,
  env: Record<string, string | undefined> = process.env,
  transport?: Post,
): IdleLearning | undefined {
  const token = env.DARBOT_LEARNING_TOKEN?.trim();
  const deployment = env.DARBOT_LEARNING_SCOPE?.trim();
  if (
    !token ||
    !/^[!-~]{32,}$/.test(token) ||
    !deployment ||
    !actorId ||
    profile.type === "unavailable"
  ) {
    return;
  }

  // Build from an allow-list. A remote profile contains live auth headers.
  const role =
    profile.type === "built_in"
      ? [profile.systemPrompt, instructions, model.provider, model.defaultModel]
      : [
          profile.standingMessage.content,
          profile.remoteAgentId,
          endpointIdentity(profile.endpoint),
        ];
  const agent = profile.id;
  const scope = createHash("sha256")
    .update(JSON.stringify([deployment, actorId, agent, profile.type, role]))
    .digest("hex");
  return learningStream(transport ?? loopback(token), { scope, agent });
}

// Scheduled runs and agent handoffs compete for local resources, but carry
// no user selection of a job. Never inspect their text for a routing tag.
export function busyOnly(
  env: Record<string, string | undefined> = process.env,
  transport?: Post,
): IdleLearning | undefined {
  const token = env.DARBOT_LEARNING_TOKEN?.trim();
  if (
    !token ||
    !/^[!-~]{32,}$/.test(token) ||
    !env.DARBOT_LEARNING_SCOPE?.trim()
  ) {
    return;
  }
  return learningStream(transport ?? loopback(token));
}

function learningStream(
  send: Post,
  identity?: { scope: string; agent: string },
): IdleLearning {
  const post: Post = async (path, body) => {
    try {
      return await send(path, body);
    } catch {
      return null;
    }
  };

  return (input, next) =>
    defer(() => {
      const lease = { lease: randomUUID() };
      let pending = post("/begin", lease);
      const heartbeat = setInterval(() => {
        pending = post("/begin", lease);
      }, 30_000);

      return defer(() => {
        const task = identity && directJob(input);
        if (!task) return next.run(input);
        const { job, user, prompt } = task;
        const example = { ...identity, job, prompt };
        return from(post("/predict", example)).pipe(
          switchMap((prediction) => {
            if (prediction && validAnswer(job, prompt, prediction.answer)) {
              return localReply(input, job, prediction, prediction.answer);
            }
            const route = prediction?.route;
            const content = validText(prediction?.teacherPrompt, 8000)
              ? prediction.teacherPrompt
              : prompt;
            return next
              .run({ ...input, messages: [{ ...user, content }] })
              .pipe(
                capture(input, (answer) => {
                  if (
                    prediction?.answer === null &&
                    typeof route === "string"
                  ) {
                    void post("/observe", { ...example, route, answer });
                  }
                }),
              );
          }),
        );
      }).pipe(
        finalize(() => {
          clearInterval(heartbeat);
          // An immediate hit or unsubscribe may beat the first lease write.
          void pending.then(() => post("/end", lease));
        }),
      );
    });
}

function endpointIdentity(endpoint: string) {
  try {
    const url = new URL(endpoint);
    return url.origin + url.pathname;
  } catch {
    return null;
  }
}
