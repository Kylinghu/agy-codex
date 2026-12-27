// Simulate only the host and the DOM. Use the exact SDK, transport, validators
// and production module served in resources/read. No browser or npm required.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate as flush} from "node:timers/promises";

const html = readFileSync(process.argv[2], "utf8");
const source = html.match(/<script type="module">([\s\S]*?)<\/script>/)[1];
const globalPane = process.argv[3] === "global";
const hostCapabilities = {serverTools: {}};
if (!globalPane) Object.assign(hostCapabilities, {message: {text: {}}, updateModelContext: {text: {}}});

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.style = {setProperty(key, value) { this[key] = value; }};
    this.value = this.textContent = "";
  }
  setAttribute(key, value) { this[key] = value; }
  get firstChild() { return this.children[0]; }
  get lastChild() { return this.children.at(-1); }
  append(...children) {
    for (const c of children) c.parentNode = this;
    this.children.push(...children);
  }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  remove() { this.parentNode.children = this.parentNode.children.filter(c => c !== this); }
  querySelectorAll(tag) {
    return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.querySelectorAll(tag)]);
  }
  focus() { document.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  click() { assert(!this.disabled && !this.hidden, this.textContent + " unavailable"); this.onclick(); }
}
const ids = new Map();
for (const [, tag, id, attrs] of html.matchAll(/<(\w+)[^>]*? id="([^"]+)"([^>]*)>/g)) {
  const el = new Element(tag);
  for (const key of ["disabled", "hidden", "open"]) el[key] = attrs.includes(key);
  ids.set(id, el);
}
const get = id => { assert(ids.has(id), id); return ids.get(id); };
const root = new Element("html");
const events = {};
globalThis.document = {
  documentElement: root, getElementById: get, createElement: tag => new Element(tag),
  addEventListener(name, handler) { events[name] = handler; }
};
const timers = new Map();
globalThis.setTimeout = (fn, delay) => { timers.set(fn, delay); return fn; };
globalThis.clearTimeout = fn => timers.delete(fn);
const timer = delay => [...timers].find(([, ms]) => ms === delay)?.[0];

const trace = [];
const send = data => events.message({source: window.parent, data: {jsonrpc: "2.0", ...data}});
const notify = (name, params) => send({method: "ui/notifications/" + name, params});
const names = ["host_capture_ui", "host_request_decision", "host_prepare_dependencies",
  "host_git_operation", "host_run_validation"];
const run = {
  run_id: "RUN-A", status: "running", revision: 1, elapsed_seconds: 24, timeout_seconds: 240,
  workspace: "D:\\工作区", activity: "waiting_host_action", pending_actions: 5,
  requests: names.map((name, i) => ({name, status: "pending", request_id: "r" + i,
    delivery: "waiting", arguments: {reason: "<script>untrusted</script>"}})),
  commands: {active: [{command: "git status", thread_id: "a"}]},
  swarm: {primary_thread: {thread_id: "root"}, agents: [
    {thread_id: "a", status: "active", commands_total: 2, commands_failed: 1},
    {thread_id: "b", parent_thread_id: "a", status: "completed"}]},
  usage: {observed_total: {input_tokens: 70, output_tokens: 29}},
  quota: {primary_used_percent: 80, observed_at: 1700000000, trend: {confidence: "high"}},
  progress: {context: {estimated_utilization: 0.42}},
  delivery_files: [{path: "a b", uri: "file:///tmp/a%20b"}, {path: "bad", uri: "javascript:void(0)"}],
  checks: [{check_id: "audit", result: "PASS", freshness: "stale"}],
  recent_failure: {command: "failed test", exit_code: 1}, tail: ["one", "two"]
};
const done = {run_id: "RUN-B", status: "completed", last_message: "Done"};
const snapshot = selected => ({runs: [run, done], selected});
let hold = false;
let rejectNext = false;
let held;
const actions = [];
const resultFor = structuredContent => ({content: [], structuredContent});
globalThis.window = {
  addEventListener(name, handler) { events[name] = handler; },
  removeEventListener(name) { delete events[name]; },
  parent: {postMessage(msg) {
    trace.push(msg);
    const {id, method, params} = msg;
    const answer = result => queueMicrotask(() => send({id, result}));
    if (method === "ui/initialize") {
      answer({protocolVersion: params.protocolVersion, hostInfo: {name: "Test", version: "1"},
        hostCapabilities, hostContext: {theme: "dark", styles: {variables: {"--font-sans": "Test"}}}});
    } else if (method === "tools/call") {
      const args = params.arguments;
      if (rejectNext) {
        rejectNext = false;
        answer({isError: true, content: [{type: "text", text: "Unavailable"}]});
      } else if (params.name === "panel_snapshot") {
        const reply = () => answer(resultFor(snapshot(args.run_id === "RUN-B" ? done : run)));
        if (hold) held = reply;
        else reply();
      } else {
        assert.equal(params.name, "panel_action");
        actions.push(args);
        answer(resultFor({status: "ok"}));
      }
    } else if (method === "com.google.antigravity/toggle-aux-pane") {
      queueMicrotask(() => send({id, error: {code: -32601, message: "Method not found"}}));
    } else if (id != null) answer({});
  }}
};
console.debug = () => {};
await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));
await flush();
assert.deepEqual(trace.slice(0, 3).map(m => m.method),
  ["ui/initialize", "ui/notifications/initialized", "tools/call"], get("empty").textContent);
assert.equal(trace[0].params.appInfo.name, "AGY Codex");
assert.equal(trace[2].params.name, "panel_snapshot");
assert.deepEqual(trace[2].params.arguments, {});
assert.equal(root["data-theme"], "dark");
assert.equal(root.style["--font-sans"], "Test");
notify("host-context-changed", {theme: "light", styles: {variables: {"--font-sans": "Changed"}}});
await flush();
assert.equal(root["data-theme"], "light");
assert.equal(root.style["--font-sans"], "Changed");
assert.equal(get("status").textContent, "等待宿主 · 同步阻塞", get("offline").textContent);
assert.equal(get("budget").value, 10);
assert.equal(get("total").textContent, "累计 99 Token");
assert.equal(get("checks").firstChild.lastChild.textContent, "stale");
assert.equal(get("tree").querySelectorAll("code")[0].textContent, "git status");
assert.equal(get("requests").children.length, 5);
assert.equal(get("context").hidden, globalPane);
const card = get("requests").firstChild;
const find = text => card.querySelectorAll("button").find(el => el.textContent === text);
assert.equal(!!find("发给对话"), !globalPane);
if (!globalPane) {
  find("发给对话").click();
  await flush();
  assert.equal(trace.at(-1).method, "ui/message");
  assert.match(trace.at(-1).params.content[0].text, /host_capture_ui/);
  get("context").click();
  await flush();
  assert.equal(trace.at(-1).method, "ui/update-model-context");
}
assert.equal(get("delivery").querySelectorAll("button").length, 1);
get("delivery").firstChild.click();
await flush();
assert.equal(trace.at(-1).method, "com.google.antigravity/toggle-aux-pane");
assert.deepEqual(trace.at(-1).params, {tabType: "fileView", uri: "file:///tmp/a%20b"});
assert.match(get("feedbackText").textContent, /a b/);

const reply = card.querySelectorAll("textarea")[0];
reply.value = "已核对";
card.querySelectorAll("textarea")[1].value = "screenshot.png";
timer(2500)();
await flush();
assert.equal(get("requests").firstChild, card);
find("回传").click();
await flush();
assert.deepEqual(actions.at(-1), {action: "respond", run_id: "RUN-A", request_id: "r0",
  status: "fulfilled", result: "已核对", images: ["screenshot.png"]});
find("拒绝").click();
await flush();
assert.equal(actions.at(-1).status, "declined");
assert(!("images" in actions.at(-1)));
rejectNext = true;
get("text").value = "保留草稿";
get("text").oninput();
get("queue").click();
await flush();
assert.equal(get("text").value, "保留草稿");
assert.match(get("feedbackText").textContent, /Unavailable/);
get("text").value = "修正";
get("images").value = "a.png\n b.png ";
get("images").oninput();
assert(get("queue").disabled);
get("steer").click();
await flush();
assert.deepEqual(actions.at(-1), {run_id: "RUN-A", action: "steer", text: "修正", images: ["a.png", "b.png"]});
get("text").value = "继续";
get("text").oninput();
get("queue").click();
await flush();
assert.deepEqual(actions.at(-1), {run_id: "RUN-A", action: "queue", text: "继续"});
get("kill").click();
get("cancel").click();
assert.equal(actions.length, 4);
for (const action of ["interrupt", "kill"]) {
  get(action).click();
  assert(get("confirm").open);
  get("proceed").click();
  await flush();
  assert.deepEqual(actions.at(-1), {run_id: "RUN-A", action});
}
rejectNext = true;
get("refresh").click();
await flush();
assert.match(get("offline").textContent, /Unavailable/);
assert(get("kill").disabled);
get("overviewRetry").click();
await flush();
assert(get("offline").hidden);
assert.equal(get("runs").value, "RUN-A");
document.hidden = true;
events.visibilitychange();
assert(!timer(2500));
document.hidden = false;
hold = true;
events.visibilitychange();
await flush();
get("runs").onchange({target: {value: "RUN-B"}});
hold = false;
held();
await flush();
assert.equal(get("runs").value, "RUN-B");
assert.equal(get("message").textContent, "Done");
assert(get("kill").disabled);
assert(timer(15000) && !timer(2500));
notify("tool-input", {arguments: {run_id: "RUN-A"}});
notify("tool-result", resultFor({run_id: "RUN-A"}));
await flush();
assert.equal(get("runs").value, "RUN-A");
assert(timer(2500));
notify("tool-cancelled", {reason: "cancelled"});
await flush();
assert.match(get("feedbackText").textContent, /取消/);
assert.equal(actions.length, 6);

// Reproduce a long-running six-agent run with a historical PowerShell error.
const replay = async data => {
  notify("tool-result", resultFor(snapshot(data)));
  await flush();
};
const live = {...run, activity: "worker", pending_actions: 0, requests: [],
  spawn_efforts: {high: 6}, subagent_effort: "persistent", max_subagents: 6,
  commands: {running: 1, failed: 64, active: [{thread_id: "root", command: "py -m pytest"}]},
  swarm: {primary_thread: {thread_id: "root", commands_failed: 16}, agents_active: 1,
    agents: ["UI", "Projection", "Brain", "Docs", "Runtime", "Draft"].map((role, i) =>
      ({role, thread_id: String(i), status: i === 5 ? "active" : "completed", commands_failed: 9,
        last_command: {command: "cargo test"}}))},
  recent_failure: {command: "Get-Process", exit_code: 1, output_tail: "old output",
    last_failure_at: Date.now() / 1000 - 109, successes_since_failure: 18},
  usage: {observed_total: {input_tokens: 143000000, output_tokens: 828191, cached_input_tokens: 141570000}},
  quota: {secondary_used_percent: 82, secondary_window_duration_mins: 10080, secondary_observed_at: 1700000000},
  progress: {context: {estimated_utilization: 0.685}}};
await replay(live);
assert.equal(get("status").textContent, "运行中");
assert(get("alerts").hidden && get("failure").hidden);
assert(!get("history").hidden && !get("history").open);
assert.match(get("historyTitle").textContent, /历史命令异常 64 次 · 最近 1分/);
assert.match(get("historyText").textContent, /18 条命令成功.*\nGet-Process/);
assert.equal(get("tree").querySelectorAll("b")[1].textContent, "UI");
assert(get("tree").querySelectorAll("small").every(s => !s.className?.includes("danger")));
assert.equal(get("total").textContent, "累计 143.83M Token");
const resources = get("resources").querySelectorAll("span").map(s => s.textContent).join(" ");
assert.match(resources, /输入缓存占比 99.0%.*上下文 68.5%.*周额度已用 · 观测于 .*82%/);
const scheduling = get("allocation").querySelectorAll("div").map(s => s.textContent).join(" ");
assert.match(scheduling, /子代理配置 · persistent.*实际启动 · high × 6/);
assert.match(get("observedTitle").textContent, /事件观测/);
assert.match(get("deltaTitle").textContent, /工作区净变化/);

// Edge validation is asynchronous. A timed-out synchronous card keeps its draft.
const edge = {...run.requests[4], delivery: "async", blocking: false};
const validation = {...live, requests: [edge], async_host_actions: 1, pending_actions: 1,
  recent_failure: {command: "node vitest.mjs", exit_code: 1}};
await replay(validation);
assert.equal(get("status").textContent, "运行中");
assert.match(get("asyncNote").textContent, /1 条异步宿主待办，任务仍在推进/);
assert(get("failure").hidden && !get("history").open);
const validationCard = get("requests").firstChild;
assert(!validationCard.open);
assert.match(validationCard.firstChild.textContent, /异步待办 · 运行验证/);
validationCard.open = true;
validationCard.querySelectorAll("textarea")[0].value = "draft";
await replay({...validation, activity: "waiting_host_action", async_host_actions: 0,
  requests: [{...edge, delivery: "waiting", blocking: true}]});
assert.match(get("status").textContent, /同步阻塞/);
await replay({...validation, requests: [{...edge, blocking: true}]});
assert.equal(get("requests").firstChild, validationCard);
assert.equal(validationCard.querySelectorAll("textarea")[0].value, "draft");
assert.match(validationCard.firstChild.textContent, /异步待办/);
await replay({...live, status: "interrupted", failure_reason: "timeout"});
assert(!get("failure").hidden && get("failure").className.includes("danger"));
assert.equal(get("failureText").textContent, "timeout");
console.log("ui/initialize OK", globalPane ? "global" : "aux_pane");
