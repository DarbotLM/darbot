import { test } from "bun:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import type { BaseEvent, RunAgentInput } from "@ag-ui/client";
import { from, lastValueFrom, NEVER, toArray } from "rxjs";
import type { RegisteredAgent } from "../src/copilot";
import { busyOnly, idleLearningFor } from "../src/idle-learning";

const env = {
  DARBOT_LEARNING_TOKEN: "t".repeat(32),
  DARBOT_LEARNING_SCOPE: "tenant-a",
};
const model = { provider: "openai", defaultModel: "teacher" } as const;
const agent = {
  type: "built_in",
  id: "support",
  name: "Support",
  systemPrompt: "Help users",
} as const;
const ids = { threadId: "thread", runId: "run" };
const route = randomUUID();
const answer = '{"priority":"urgent"}';
const start = { type: "RUN_STARTED", ...ids };
const end = { type: "RUN_FINISHED", ...ids };
const chunk = {
  type: "TEXT_MESSAGE_CHUNK",
  messageId: "reply",
  role: "assistant",
  delta: answer,
};
const reply = [
  start,
  { type: "TEXT_MESSAGE_START", messageId: "reply", role: "assistant" },
  { type: "TEXT_MESSAGE_CONTENT", messageId: "reply", delta: answer },
  { type: "TEXT_MESSAGE_END", messageId: "reply" },
  end,
];

function turn(
  content = "[[local:priority]] Service unavailable",
): RunAgentInput {
  return {
    ...ids,
    tools: [],
    context: [],
    state: {},
    forwardedProps: {},
    messages: [{ id: "msg", role: "user", content }],
  };
}

type Body = Record<string, unknown>;
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function fixture(
  prediction: Body | null = { route, answer: null },
  profile: RegisteredAgent = agent,
  actor = "user-7",
  deployment = env,
) {
  const requests: Array<{ path: string; body: Body }> = [];
  const teacher: RunAgentInput[] = [];
  const run = idleLearningFor(
    actor,
    profile,
    model,
    null,
    deployment,
    async (path, body) => {
      requests.push({ path, body });
      if (!prediction) throw new Error("offline");
      return path === "/predict" ? prediction : {};
    },
  );
  assert.ok(run);
  return {
    requests,
    teacher,
    run,
    async send(input = turn(), events: object[] = reply) {
      const stream = run(input, {
        run(request) {
          teacher.push(request);
          return from(events as BaseEvent[]);
        },
      });
      const result = await lastValueFrom(stream.pipe(toArray()));
      await tick();
      return result as unknown as Body[];
    },
  };
}

test("inactive for anonymous requests, deleted agents and incomplete configuration", () => {
  assert.equal(idleLearningFor("", agent, model, null, env), undefined);
  assert.equal(idleLearningFor("u", agent, model, null, {}), undefined);
  assert.equal(
    idleLearningFor("u", agent, model, null, {
      ...env,
      DARBOT_LEARNING_TOKEN: "short",
    }),
    undefined,
  );
  assert.equal(
    idleLearningFor(
      "u",
      { ...agent, type: "unavailable", reason: "deleted" },
      model,
      null,
      env,
    ),
    undefined,
  );
});

test("busy leases contain no message for an untagged, resumed, multipart or contextual turn", async () => {
  const original = turn();
  const cases = [
    turn("Ordinary chat"),
    turn("[[local:summarize]] not a task"),
    turn(`[[local:priority]] ${"x".repeat(4001)}`),
    { ...original, messages: [...original.messages, ...original.messages] },
    {
      ...original,
      messages: [
        {
          ...original.messages[0],
          content: [
            { type: "text", text: "[[local:intent]] x" },
            { type: "image" },
          ],
        },
      ],
    },
    { ...original, resume: [{ interruptId: "call" }] },
    { ...original, context: [{ description: "a", value: "b" }] },
    { ...original, forwardedProps: { darbotRun: "signed-hop" } },
  ];
  for (const input of cases) {
    const f = fixture();
    await f.send(input as RunAgentInput);
    assert.equal(f.teacher[0], input);
    assert.deepEqual(
      f.requests.map(({ path }) => path),
      ["/begin", "/end"],
    );
    assert.deepEqual(Object.keys(f.requests[0].body), ["lease"]);
    assert.deepEqual(f.requests[0].body, f.requests[1].body);
  }
});

test("a miss invokes the teacher with its schema, binding the clean reply to the original request and route", async () => {
  const f = fixture({ route, answer: null, teacherPrompt: "Use this schema" });
  assert.deepEqual(await f.send(), reply);
  assert.equal(f.teacher[0].messages[0].content, "Use this schema");
  assert.deepEqual(
    f.requests.map(({ path }) => path),
    ["/begin", "/predict", "/observe", "/end"],
  );
  const example = f.requests[1].body;
  assert.match(String(example.scope), /^[a-f0-9]{64}$/);
  assert.deepEqual(example, {
    scope: example.scope,
    agent: agent.id,
    job: "priority",
    prompt: "Service unavailable",
  });
  assert.deepEqual(f.requests[2].body, { ...example, answer, route });
});

test("all four earned jobs return text and provenance, never tools, observations or calls to the teacher", async () => {
  for (const [job, json] of Object.entries({
    intent: '{"intent":"billing"}',
    priority: answer,
    extract: '{"orderId":"AB-557","ticketId":null}',
    refund: '{"recommendation":"review"}',
  })) {
    const f = fixture({ route, answer: json, model: "v1" });
    const events = await f.send(turn(`[[local:${job}]] Order AB-557`));
    assert.deepEqual(f.teacher, []);
    assert.deepEqual(
      f.requests.map(({ path }) => path),
      ["/begin", "/predict", "/end"],
    );
    assert.deepEqual(
      events.map((e) => e.type),
      [
        "RUN_STARTED",
        "CUSTOM",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
      ],
    );
    assert.deepEqual(events[1].value, { job, route, model: "v1" });
    assert.equal(events[3].delta, json);
  }
});

test("a failed or malformed prediction falls through to the untagged request", async () => {
  for (const response of [
    null,
    { answer: "" },
    { answer: "x".repeat(2001) },
    { answer: '{"priority":"urgent","tool":"issue_refund"}' },
  ]) {
    const f = fixture(response);
    await f.send();
    assert.equal(f.teacher[0].messages[0].content, "Service unavailable");
    assert.equal(
      f.requests.some((r) => r.path === "/observe"),
      false,
    );
  }
});

test("complete built-in chunks are captured, tools, stops, errors, interrupts and truncations are excluded", async () => {
  const good = fixture();
  await good.send(turn(), [start, chunk, { ...end, finishReason: "stop" }]);
  assert.equal(good.requests[2].path, "/observe");
  for (const events of [
    [start, chunk, end],
    reply.slice(0, -1),
    [start, chunk, { ...end, finishReason: "length" }],
    [start, chunk, { type: "RUN_ERROR" }],
    [...reply.slice(0, -1), { ...end, outcome: { type: "interrupt" } }],
    [start, { type: "TOOL_CALL_START" }, ...reply.slice(1)],
    [
      start,
      { ...chunk, delta: "x".repeat(2001) },
      { ...end, finishReason: "stop" },
    ],
  ]) {
    const f = fixture();
    await f.send(turn(), events);
    assert.equal(
      f.requests.some((r) => r.path === "/observe"),
      false,
    );
  }
});

test("cancellation releases an in-flight lease without starting the teacher", async () => {
  const f = fixture();
  let started = false;
  const subscription = f
    .run(turn(), {
      run() {
        started = true;
        return NEVER;
      },
    })
    .subscribe();
  subscription.unsubscribe();
  await tick();
  assert.equal(started, false);
  assert.deepEqual(f.requests.at(-1), {
    path: "/end",
    body: f.requests[0].body,
  });
});

test("scopes separate deployments, actors, identities and roles without exposing credentials", async () => {
  const remote = {
    id: "remote",
    type: "remote_mastra",
    name: "Help",
    endpoint: "https://example.test/a?secret=private",
    standingMessage: { id: "role", role: "system", content: "Help customers" },
    headers: { authorization: "sensitive" },
  } as const;
  const scopes: unknown[] = [];
  for (const f of [
    fixture(),
    fixture(undefined, agent, "user-8"),
    fixture(undefined, agent, "user-7", {
      ...env,
      DARBOT_LEARNING_SCOPE: "tenant-b",
    }),
    fixture(undefined, { ...agent, id: "other" }),
    fixture(undefined, { ...agent, systemPrompt: "Changed" }),
    fixture(undefined, remote),
    fixture(undefined, { ...remote, headers: { authorization: "different" } }),
  ]) {
    await f.send();
    assert.doesNotMatch(JSON.stringify(f.requests), /sensitive|private|user-7/);
    scopes.push(f.requests[1].body.scope);
  }
  assert.equal(new Set(scopes).size, 6);
  assert.equal(scopes[5], scopes[6]);
});

test("runtime clones preserve learned routes and remote fallback role and signing", async () => {
  const { buildAgents, CloningRunAgent } = await import("../src/copilot");
  const sent: RunAgentInput[] = [];
  const endpoint = Bun.serve({
    hostname: "127.0.0.1",
    port: 0,
    async fetch(request) {
      const payload = (await request.json()) as RunAgentInput;
      sent.push(payload);
      const canonical = { threadId: payload.threadId, runId: payload.runId };
      const events = [
        { ...start, ...canonical },
        ...reply.slice(1, -1),
        { ...end, ...canonical },
      ];
      return new Response(
        events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join(""),
        { headers: { "content-type": "text/event-stream" } },
      );
    },
  });
  try {
    const remote = {
      type: "remote_ag_ui",
      id: "remote",
      name: "Remote",
      endpoint: `http://127.0.0.1:${endpoint.port}/`,
      standingMessage: { id: "standing", role: "system", content: "Your role" },
    } as const;
    const agents = await buildAgents(
      [agent, remote],
      model,
      null,
      undefined,
      undefined,
      () => "signed",
    );
    for (const profile of [agent, remote]) {
      const f = fixture({ route, answer, model: "v1" }, profile);
      const clone = CloningRunAgent.withLearning(
        agents[profile.id],
        f.run,
      ).clone();
      clone.setMessages(turn().messages);
      const result = await clone.runAgent();
      assert.equal(result.newMessages.at(-1)?.content, answer);
      assert.equal(f.requests[1].path, "/predict");
    }
    assert.equal(sent.length, 0);
    const miss = fixture(
      { route, answer: null, teacherPrompt: "Review the priority" },
      remote,
    );
    const clone = CloningRunAgent.withLearning(
      agents[remote.id],
      miss.run,
    ).clone();
    clone.setMessages(turn().messages);
    await clone.runAgent();
    assert.equal(sent.length, 1);
    assert.equal(sent[0].messages[0].content, "Your role");
    assert.equal(sent[0].messages.at(-1)?.content, "Review the priority");
    assert.equal((sent[0].forwardedProps as Body).darbotRun, "signed");
  } finally {
    endpoint.stop(true);
  }
});

test("headless jobs only report activity even if the body contains a tag", async () => {
  const paths: string[] = [];
  const middleware = busyOnly(env, async (path) => {
    paths.push(path);
    return {};
  });
  assert.ok(middleware);
  const input = turn();
  await lastValueFrom(
    middleware(input, {
      run(request) {
        assert.equal(request, input);
        return from(reply as BaseEvent[]);
      },
    }),
  );
  await tick();
  assert.deepEqual(paths, ["/begin", "/end"]);
});
