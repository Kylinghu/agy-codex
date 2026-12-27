// App and the host helpers are module-local bindings from tools/build_panel.py.
const app = new App({name: "AGY Codex", version: "1.1.0"}, {}, {webMcpBridge: false});
const byId = id => document.getElementById(id);
const show = (id, visible) => { byId(id).hidden = !visible; };
const lines = input => input.value.split(/\r?\n/).map(path => path.trim()).filter(Boolean);
const finite = Number.isFinite;
const format = value => finite(value) ? value.toLocaleString("en-US") : "—";

function node(tag, text, cls) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (cls) element.className = cls;
  return element;
}

function line(...children) {
  const row = node("div", "", "line spread");
  row.append(...children);
  return row;
}

function button(label, click, cls) {
  const btn = node("button", label, cls);
  btn.onclick = click;
  return btn;
}

function put(id, value) {
  const element = byId(id);
  if (element.textContent !== value) element.textContent = value;
}

// Retain focus, disclosure state and text selection between identical snapshots.
function changed(id, data, render) {
  const element = byId(id);
  const key = JSON.stringify(data);
  if (element.renderKey === key) return;
  render(element);
  element.renderKey = key;
}

function feedback(text, tone = "") {
  put("feedbackText", text);
  byId("feedback").className = "line " + tone;
  show("feedback", text);
}

function duration(seconds) {
  if (!finite(seconds)) return "—";
  const s = Math.floor(seconds);
  const pair = n => String(n).padStart(2, "0");
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60]
    .slice(s < 3600 ? 1 : 0).map(pair).join(":");
}

function timestamp(value) {
  if (!value) return "未记录";
  const date = new Date(finite(value) ? value * 1000 : value);
  return date.toLocaleString("zh-CN", {month: "numeric", day: "numeric", hour: "2-digit",
    minute: "2-digit", second: "2-digit", hour12: false});
}

function asynchronous(req) {
  // A synchronous request may have timed out since it was created.
  return req.delivery ? req.delivery !== "waiting" : (req.blocking ?? req.arguments?.blocking) === false;
}

function stateLabel(run) {
  if (run.status === "running" && run.activity === "waiting_host_action") {
    return ["等待宿主 · 同步阻塞", "warning"];
  }
  return ({
    running: ["运行中", "info"], active: ["运行中", "info"],
    completed: ["已完成", "success"], failed: ["失败", "danger"],
    interrupted: ["已中断", "warning"], unknown: ["状态未确认", "warning"]
  })[run.status] ?? [run.status || "—", ""];
}

function renderHeader(run) {
  put("workspace", [run.objective_id, run.workspace].filter(Boolean).join(" · "));
  byId("workspace").title = byId("workspace").textContent;
  const [label, cls] = stateLabel(run);
  put("status", label);
  byId("status").className = cls;
  const count = run.async_host_actions ?? run.requests?.filter(r => r.status === "pending" && asynchronous(r)).length;
  show("asyncNote", run.status === "running" && count > 0);
  put("asyncNote", "有 " + format(count) + " 条异步宿主待办" +
    (run.activity === "waiting_host_action" ? "" : "，任务仍在推进"));
  const total = run.timeout_seconds;
  const elapsed = run.elapsed_seconds;
  put("elapsed", duration(elapsed) + (total > 0 ? " / " + duration(total) : ""));
  const budget = byId("budget");
  budget.hidden = !finite(elapsed) || !(total > 0);
  if (!budget.hidden) {
    budget.value = Math.min(100, elapsed / total * 100);
    budget.className = budget.value >= 90 ? "warning" : cls;
    budget.title = "已用预算 " + Math.round(elapsed / total * 100) + "%";
  }
}

function commandText(cmd) {
  if (!cmd) return "";
  const exit = cmd.exit_code != null ? "退出码 " + cmd.exit_code : "";
  return [cmd.command, exit, cmd.output_tail].filter(Boolean).join("\n");
}

function renderTree(run) {
  const {swarm = {}, commands = {}, progress = {}} = run;
  const agents = swarm.agents || [];
  const stage = progress.stage || run.activity;
  const stageLabel = ({worker: "", waiting_host_action: "同步等待", wrapping_up: "收尾中"})[stage] ?? stage;
  put("activity", [run.status === "running" ? stageLabel : "", run.status === "running" && commands.running
    ? commands.running + " 条命令执行中" : ""].filter(Boolean).join(" · "));
  const active = commands.active || [];
  const pending = commands.unresolved || [];
  show("commands", active.length || pending.length);
  put("commandText", [...active.map(cmd => "执行中  " + commandText(cmd)),
    ...pending.map(cmd => "未闭合  " + commandText(cmd))].join("\n\n"));
  show("logs", run.tail?.length);
  put("tail", (run.tail || []).join("\n"));
  show("reply", run.last_message);
  put("message", run.last_message || "");

  changed("tree", [run.run_id, run.status, swarm, active.map(c => [c.thread_id, c.command])], tree => {
    const current = new Map(active.map(c => [c.thread_id, c]));
    const visited = new Set();
    const thread = (data, title) => {
      const box = node("div", "", "thread");
      const [status, tone] = stateLabel(data);
      const name = node("b", title, "dot " + tone);
      name.title = data.thread_id || "";
      const stats = node("small", status + " · " + format(data.commands_total) + " 条命令");
      const heading = line(name, stats);
      if (data.commands_failed) {
        const count = node("small", data.commands_failed + " 次异常", data.status === "failed" ? "tone danger" : "muted");
        if (data.last_failure_at) count.title = "最近 " + timestamp(data.last_failure_at) +
          " · 此后本线程成功 " + format(data.successes_since_failure) + " 次";
        heading.append(count);
      }
      box.append(heading);
      const cmd = current.get(data.thread_id) || data.last_command;
      if (cmd?.command) {
        const code = node("code", cmd.command);
        code.title = commandText(cmd);
        code.tabIndex = 0;
        box.append(code);
      }
      return box;
    };
    const primary = {...swarm.primary_thread, status: run.status};
    const root = thread(primary, "主线程");
    if (!agents.length) return tree.replaceChildren(root);
    const group = node("details");
    group.open = tree.firstChild == null || tree.run !== run.run_id || tree.lastChild.open !== false;
    tree.run = run.run_id;
    group.append(node("summary", "子代理 " + agents.length + " · 完成 " + agents.filter(a => a.status === "completed").length +
      (run.status === "running" ? " · 活跃 " + format(swarm.agents_active) : "")));
    function add(agent, parent, depth) {
      if (visited.has(agent)) return;
      visited.add(agent);
      const label = agent.model || agent.thread_id?.slice(-8) || "代理 " + (agents.indexOf(agent) + 1);
      const branch = node("div", "", depth < 4 ? "branch" : "");
      branch.append(thread(agent, agent.role || [label, agent.effort].filter(Boolean).join(" · ")));
      parent.append(branch);
      if (agent.thread_id) {
        for (const child of agents) {
          if (child.parent_thread_id === agent.thread_id) add(child, branch, depth + 1);
        }
      }
    }
    for (const agent of agents) {
      if (!agent.parent_thread_id || agent.parent_thread_id === (primary.thread_id || run.thread_id)) {
        add(agent, group, 0);
      }
    }
    for (const agent of agents) add(agent, group, 0);
    const focused = tree.lastChild === document.activeElement?.parentNode;
    tree.replaceChildren(root, group);
    if (focused) group.firstChild.focus({preventScroll: true});
  });
}

function tokens(group) {
  if (!finite(group?.input_tokens) || !finite(group?.output_tokens)) return "—";
  return format(group.input_tokens + group.output_tokens);
}

function meter(label, percent, tooltip) {
  const box = node("div");
  const value = finite(percent) ? Number(percent.toFixed(1)) + "%" : "—";
  box.append(line(node("span", label), node("span", value, "mono")));
  if (finite(percent)) {
    const bar = node("progress");
    bar.setAttribute("aria-label", label);
    bar.max = 100;
    bar.value = Math.max(0, Math.min(percent, 100));
    bar.className = percent >= 100 ? "danger" : percent >= 85 ? "warning" : "info";
    box.append(bar);
  }
  if (tooltip) box.title = tooltip;
  return box;
}

function renderResources(run) {
  const usage = run.usage || {};
  const ctx = run.progress?.context || {};
  const quota = run.quota || {};
  const trend = quota.trend || {};
  const observed = usage.observed_total || usage;
  const sum = observed.input_tokens + observed.output_tokens;
  const cache = observed.input_tokens > 0 && finite(observed.cached_input_tokens)
    ? (100 * observed.cached_input_tokens / observed.input_tokens).toFixed(1) + "%" : "—";
  put("total", "累计 " + (sum >= 1e6 ? (sum / 1e6).toFixed(2) + "M" : tokens(observed)) + " Token");
  byId("total").title = tokens(observed) + " Token";
  const actual = Object.entries(run.spawn_efforts || {}).map(([level, n]) => level + " × " + n);
  const settings = [run.subagent_effort, run.max_subagents ? "并发上限 " + run.max_subagents : ""].filter(Boolean);
  show("scheduling", actual.length || settings.length || usage.primary_thread || usage.descendant_threads);
  changed("allocation", [usage, settings, actual], box => {
    box.replaceChildren();
    if (usage.primary_thread || usage.descendant_threads) {
      box.append(line(node("span", "主线程 " + tokens(usage.primary_thread)),
        node("span", "子线程 " + tokens(usage.descendant_threads))));
    }
    if (settings.length) box.append(node("div", "子代理配置 · " + settings.join(" · ")));
    if (actual.length) box.append(node("div", "实际启动 · " + actual.join(" · ")));
  });
  changed("resources", [usage, ctx, quota, run.quota_applies], box => {
    const ratio = ctx.estimated_utilization ?? (ctx.model_context_window && finite(ctx.last_input_tokens)
      ? ctx.last_input_tokens / ctx.model_context_window : null);
    const cacheRow = line(node("span", "输入缓存占比"), node("span", cache, "mono"));
    box.replaceChildren(cacheRow,
      meter("上下文", finite(ratio) ? ratio * 100 : null,
        format(ctx.last_input_tokens) + " / " + format(ctx.model_context_window)));
    if ((run.quota_applies ?? quota.quota_applies) === false) {
      box.append(node("small", "当前路由不使用账号额度"));
      return;
    }
    if (!run.quota) {
      box.append(node("small", "暂无账号额度观测"));
      return;
    }
    for (const key of ["primary", "secondary"]) {
      const mins = quota[key + "_window_duration_mins"];
      if (!finite(quota[key + "_used_percent"]) && !mins) continue;
      const span = mins ? (mins % 1440 === 0 ? mins / 1440 + " 天" :
        mins % 60 === 0 ? mins / 60 + " 小时" : mins + " 分钟") : key === "primary" ? "主窗口" : "次窗口";
      const when = timestamp(quota[key + "_observed_at"] || quota.observed_at);
      const label = mins === 10080 ? "周额度已用" : span + "额度已用";
      box.append(meter(label + " · 观测于 " + when, quota[key + "_used_percent"]));
    }
    if (quota.ordinary_usage_allowed === false) box.append(node("strong", "常规额度不可用", "tone danger"));
    const rate = trend.burn_percent_per_min;
    const left = trend.estimated_runway_mins;
    const burn = finite(rate) ? "消耗 " + rate + "%/分钟" : "暂无消耗趋势";
    const confidence = ({high: "高", medium: "中", low: "低"})[trend.confidence] || "未知";
    if (finite(rate) || finite(left)) box.append(node("small", [burn, finite(left) ? "预计可用 " + left + " 分钟" : "",
      "可信度" + confidence]
      .filter(Boolean).join(" · ")));
  });
}

function renderEvidence(run) {
  const checks = run.checks || [];
  put("checkCount", checks.length ? String(checks.length) : "暂无记录");
  changed("checks", checks, box => box.replaceChildren(...checks.map(check => {
    const tone = ({fresh: "success", stale: "warning"})[check.freshness] || "";
    return line(node("code", check.check_id), node("span", check.result ?? "—"),
      node("span", check.freshness || "unknown", "tag " + tone));
  })));
  for (const [id, key, label] of [["delivery", "delivery_files", "交付文件"],
    ["delta", "workspace_delta_files", "工作区净变化"], ["observed", "observed_files", "事件观测"]]) {
    const files = run[key] || [];
    const count = run.file_counts?.[key] ?? files.length;
    put(id + "Title", label + " · " + (count > files.length ? files.length + "/" : "") + count);
    changed(id, files, box => {
      box.replaceChildren(...files.map(({path, uri}) => {
        if (!/^file:\/\/\//i.test(uri)) return node("code", path, "file");
        const link = button(path, () => openFile(uri, path), "file");
        link.title = path;
        return link;
      }));
      if (!files.length) box.append(node("small", count ? "没有可显示的路径" : "暂无文件"));
    });
  }
}

async function openFile(uri, path) {
  try {
    // Same optional isError + passthrough result shape as ui/open-link.
    const result = await app.request({
      method: "com.google.antigravity/toggle-aux-pane", params: {tabType: "fileView", uri}
    }, McpUiOpenLinkResultSchema);
    if (!result.isError) return;
  } catch (error) {
    if (error.code !== -32601) return feedback("打开文件失败 · " + error.message, "danger");
  }
  feedback("当前视图无法打开文件，可复制路径 " + path, "warning");
}

const requestNames = {
  host_prepare_dependencies: "准备依赖", host_capture_ui: "截取界面",
  host_run_validation: "运行验证", host_git_operation: "Git 操作",
  host_request_decision: "用户决策"
};
const cards = new Map();

async function share(message, attach) {
  const caps = app.getHostCapabilities();
  if (attach ? !caps?.updateModelContext : !caps?.message) return;
  const params = {content: [{type: "text", text: message}]};
  try {
    const result = attach ? await app.updateModelContext(params) : await app.sendMessage(params);
    if (result?.isError) throw Error("宿主未接受消息");
    feedback(attach ? "已附加到下一条消息" : "已发给对话", "success");
  } catch (error) {
    feedback(error.message, "danger");
  }
}

function requestCard(runId, req) {
  const card = node("details");
  const args = req.arguments || {};
  const title = requestNames[req.name] || req.name;
  const info = node("details");
  info.append(node("summary", "请求详情"), node("pre", req.request_id + "\n" + JSON.stringify(args, null, 2)));
  card.append(node("summary"),
    node("div", args.question || args.reason || args.preview || req.name), info);
  const result = node("textarea");
  result.rows = 2;
  result.placeholder = "填写实际结果或拒绝原因";
  result.setAttribute("aria-label", title + " · 回传内容");
  if (Array.isArray(args.options)) {
    const choices = node("div", "", "line");
    for (const item of args.options) {
      if (typeof item === "string") choices.append(button(item, () => {
        result.value = item;
        result.focus();
      }));
    }
    card.append(choices);
  }
  const attachments = node("details");
  const images = node("textarea");
  images.rows = 2;
  images.placeholder = "本地图片路径，每行一个";
  images.setAttribute("aria-label", title + " · 回传图片路径");
  attachments.append(node("summary", "附加图片路径"), images);
  const respond = status => {
    if (status === "fulfilled" && !result.value.trim()) {
      result.focus();
      return feedback("请先填写回传结果", "warning");
    }
    const payload = {action: "respond", request_id: req.request_id, status, result: result.value.trim()};
    if (status === "fulfilled" && lines(images).length) payload.images = lines(images);
    perform(runId, payload);
  };
  const buttons = node("div", "", "line");
  buttons.append(button("回传", () => respond("fulfilled"), "primary"),
    button("拒绝", () => respond("declined")));
  if (app.getHostCapabilities()?.message) {
    buttons.append(button("发给对话", () => share(
      "请核对以下 Codex 待办及所需授权。此消息不授予操作权限。\n" +
      JSON.stringify({run_id: runId, request_id: req.request_id, name: req.name, arguments: args}), false)));
  }
  card.append(result, attachments, buttons);
  return card;
}

function renderAlerts(run) {
  const pending = (run.requests || []).filter(req => req.status === "pending");
  for (const [id, card] of cards) {
    if (!pending.some(req => req.request_id === id)) {
      card.remove();
      cards.delete(id);
    }
  }
  for (const req of pending) {
    let card = cards.get(req.request_id);
    const asyncAction = asynchronous(req);
    if (!card) {
      card = requestCard(run.run_id, req);
      card.open = !asyncAction;
      byId("requests").append(card);
      cards.set(req.request_id, card);
    }
    // Retain drafts and focus across a timeout transition.
    card.className = asyncAction ? "notice info" : "notice warning";
    const label = asyncAction ? "异步待办" : req.delivery === "waiting" ? "同步等待" : "待处理";
    const title = label + " · " + (requestNames[req.name] || req.name);
    if (card.firstChild.textContent !== title) card.firstChild.textContent = title;
  }
  const stopped = run.status === "failed" || run.status === "interrupted";
  const failure = [run.failure_reason || run.error, run.next_action].filter(Boolean).join("\n");
  const urgent = stopped || (run.activity === "waiting_host_action" && failure);
  byId("failure").className = urgent ? "notice danger" : "notice warning";
  put("failureTitle", stopped ? "任务" + stateLabel(run)[0] : "任务提示");
  put("failureText", failure);
  show("failure", stopped || failure);
  const recent = run.recent_failure;
  const failed = run.commands?.failed;
  show("history", recent || failed);
  const age = finite(recent?.last_failure_at) ? Math.max(0, Math.floor(Date.now() / 1000 - recent.last_failure_at)) : null;
  const when = age == null ? "" : age >= 3600 ? timestamp(recent.last_failure_at) :
    (age >= 60 ? Math.floor(age / 60) + "分" : "") + age % 60 + "秒前";
  put("historyTitle", "历史命令异常" + (failed ? " " + failed + " 次" : "") + (when ? " · 最近 " + when : ""));
  put("historyText", [recent?.successes_since_failure > 0
    ? "此后同线程有 " + recent.successes_since_failure + " 条命令成功" : "",
    commandText(recent) || "未记录命令详情"].filter(Boolean).join("\n"));
  const partial = run.pending_actions > pending.length;
  show("pendingCount", partial);
  if (partial) put("pendingCount", "待办 " + run.pending_actions + " · 当前显示 " + pending.length);
  show("alerts", pending.length || partial || stopped || failure);
}

let selected = null;
let target;
let connected = false;
let busy = false;
let online = false;
let timer;
let refreshing = false;
let retry = false;
let epoch = 0;
const drafts = new Map();

function selectRun(id) {
  if (target === id) return;
  if (selected) drafts.set(selected.run_id, [byId("text").value, byId("images").value]);
  selected = null;
  target = id;
  epoch++;
  if (byId("confirm").open) byId("confirm").close();
  cards.clear();
  byId("requests").replaceChildren();
  [byId("text").value, byId("images").value] = drafts.get(id) || ["", ""];
  byId("attachments").open = !!byId("images").value;
  byId("scroll").scrollTop = 0;
  for (const id of ["commands", "logs", "reply", "changes", "observations", "history", "scheduling"]) byId(id).open = false;
  byId("deliveries").open = true;
  feedback("");
  show("overview", false);
  show("detail", false);
  show("composer", false);
  show("empty", true);
  put("empty", "正在读取任务…");
}

function controls() {
  const active = selected?.status === "running";
  const blocked = !active || busy || !online || !connected;
  const images = lines(byId("images")).length;
  const text = byId("text").value.trim();
  byId("text").disabled = byId("images").disabled = !active || busy;
  byId("text").placeholder = active ? "补充指令…" : "当前任务已停止";
  byId("steer").disabled = blocked || (!text && !images);
  byId("queue").disabled = blocked || !text || !!images;
  byId("interrupt").disabled = byId("kill").disabled = blocked;
  byId("runs").disabled = busy || !byId("runs").renderKey || !byId("runs").value;
  byId("refresh").disabled = busy || refreshing || !connected;
  for (const card of cards.values()) {
    for (const btn of card.querySelectorAll("button")) btn.disabled = busy || !online || !connected;
  }
}

function render(snapshot) {
  const run = snapshot.selected;
  if (run && selected?.run_id === run.run_id && selected.revision > run.revision) return;
  const runs = [...snapshot.runs];
  if (run && !runs.some(r => r.run_id === run.run_id)) runs.unshift(run);
  selectRun(run?.run_id);
  selected = run;
  changed("runs", runs.map(r => [r.run_id, r.status, r.activity, r.objective_id, r.pending_actions]), picker => {
    const options = runs.map(r => {
      const opt = node("option", [r.run_id, stateLabel(r)[0], r.objective_id].filter(Boolean).join(" · "));
      opt.value = r.run_id;
      return opt;
    });
    if (!options.length) {
      const empty = node("option", "AGY Codex");
      empty.value = "";
      options.push(empty);
    }
    picker.replaceChildren(...options);
  });
  byId("runs").value = run?.run_id || runs[0]?.run_id || "";
  show("empty", !run);
  show("detail", run);
  show("overview", run);
  show("composer", run);
  if (!run) {
    put("empty", runs.length ? "请选择运行任务" : "暂无运行记录\n提交 Codex 任务后，进度会显示在这里。");
  } else {
    renderHeader(run);
    renderAlerts(run);
    renderTree(run);
    renderResources(run);
    renderEvidence(run);
    if (run.status !== "running" && byId("confirm").open) byId("confirm").close();
  }
  online = true;
  show("offline", snapshot.truncated);
  if (snapshot.truncated) put("offline", "快照过大，当前仅显示摘要");
  show("overviewRetry", false);
  controls();
}

function unpack(response) {
  if (response.isError) throw Error(response.structuredContent?.error ||
    response.content?.find(c => c.type === "text")?.text || "工具调用失败");
  return response.structuredContent;
}

function schedule() {
  clearTimeout(timer);
  if (connected && !document.hidden && !busy && !refreshing) {
    timer = setTimeout(refresh, selected?.status === "running" ? 2500 : 15000);
  }
}

// Serialize reads. A switch or write invalidates any in-flight snapshot.
async function refresh() {
  clearTimeout(timer);
  if (!connected || document.hidden || busy) return;
  if (refreshing) {
    retry = true;
    return;
  }
  refreshing = true;
  const started = epoch;
  controls();
  try {
    const snapshot = unpack(await app.callServerTool({
      name: "panel_snapshot", arguments: target ? {run_id: target} : {}
    }));
    if (started !== epoch) return;
    if (!Array.isArray(snapshot?.runs) || (target && snapshot.selected?.run_id !== target)) {
      throw Error("未找到所选任务，请重新选择");
    }
    render(snapshot);
  } catch (error) {
    if (started !== epoch) return;
    online = false;
    put("offline", "刷新失败 · " + error.message);
    show("offline", true);
    show("overviewRetry", target);
    if (!selected) put("empty", "请刷新重试");
  } finally {
    refreshing = false;
    controls();
    if (retry) {
      retry = false;
      refresh();
    } else schedule();
  }
}

async function perform(runId, payload) {
  if (busy || !online || !connected || runId !== selected?.run_id) return;
  busy = true;
  epoch++;
  clearTimeout(timer);
  controls();
  try {
    unpack(await app.callServerTool({name: "panel_action", arguments: {run_id: runId, ...payload}}));
    if (runId !== selected?.run_id) return;
    if (payload.action === "steer" || payload.action === "queue") {
      byId("text").value = byId("images").value = "";
      byId("attachments").open = false;
    }
    feedback("已提交 · " + payload.action, "success");
  } catch (error) {
    if (runId === selected?.run_id) feedback("操作未确认 · " + error.message, "danger");
  } finally {
    busy = false;
    online = false;
    controls();
    refresh();
  }
}

function confirmStop(action) {
  const runId = selected.run_id;
  const kill = action === "kill";
  put("confirmTitle", kill ? "终止整个任务？" : "中断当前轮次？");
  put("confirmText", runId + (kill ? " 将停止该任务及其子进程。已写入的文件会保留。" : " 将向当前轮次发送中断请求。"));
  put("proceed", kill ? "确认 Kill" : "确认 Interrupt");
  byId("proceed").onclick = () => {
    byId("confirm").close();
    if (selected?.status === "running") perform(runId, {action});
  };
  byId("confirm").showModal();
}

byId("runs").onchange = event => { selectRun(event.target.value); refresh(); };
byId("refresh").onclick = refresh;
byId("overviewRetry").onclick = () => { selectRun(undefined); refresh(); };
byId("dismiss").onclick = () => feedback("");
byId("context").onclick = () => share(JSON.stringify({
  run_id: selected.run_id, status: selected.status, revision: selected.revision,
  activity: selected.activity, pending_actions: selected.pending_actions
}), true);
byId("text").oninput = byId("images").oninput = controls;
byId("steer").onclick = () => perform(selected.run_id, {
  action: "steer", text: byId("text").value.trim(), images: lines(byId("images"))
});
byId("queue").onclick = () => perform(selected.run_id, {action: "queue", text: byId("text").value.trim()});
byId("interrupt").onclick = () => confirmStop("interrupt");
byId("kill").onclick = () => confirmStop("kill");
byId("cancel").onclick = () => byId("confirm").close();
document.addEventListener("visibilitychange", () => {
  clearTimeout(timer);
  if (!document.hidden) refresh();
});

function applyTheme(ctx) {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
}

app.ontoolinput = ({arguments: args}) => {
  if (args?.run_id && args.run_id !== target) {
    selectRun(args.run_id);
    refresh();
  }
};
app.ontoolresult = response => {
  try {
    const data = unpack(response);
    if (Array.isArray(data?.runs)) {
      if (target && data.selected?.run_id !== target) return;
      epoch++;
      render(data);
      schedule();
    } else {
      if (data?.run_id) selectRun(data.run_id);
      refresh();
    }
  } catch (error) {
    feedback(error.message, "danger");
  }
};
app.ontoolcancelled = () => feedback("入口调用已取消，任务状态以最新记录为准", "warning");
app.onhostcontextchanged = applyTheme;

try {
  await app.connect();
  applyTheme(app.getHostContext());
  const caps = app.getHostCapabilities();
  show("context", caps?.updateModelContext);
  connected = !!caps?.serverTools;
  if (connected) refresh();
  else put("empty", "当前宿主不支持调用侧栏工具");
} catch (error) {
  put("empty", "无法连接 Antigravity\n" + error.message);
}
