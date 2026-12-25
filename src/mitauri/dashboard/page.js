"use strict";

const POLL_MS = 5000;
const $ = (id) => document.getElementById(id);
let timer = null;
let lastGood = null;
let signedIn = false;

/* Everything is set as text: names and errors can come from outside. */
function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined && text !== null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function clock(seconds) {
  const when = new Date(seconds * 1000);
  const time = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  if (when.toDateString() === new Date().toDateString()) return time;
  return when.toLocaleDateString([], { day: "2-digit", month: "2-digit" }) + " " + time;
}

function ago(seconds) {
  if (seconds < 90) return `${Math.round(seconds)} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 129600) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} days ago`;
}

function duration(seconds) {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} d ${hours} h`;
  return hours ? `${hours} h ${minutes} min` : `${minutes} min`;
}

function facts(target, rows) {
  target.replaceChildren(...rows.flatMap(([label, value, className]) => {
    const dd = value instanceof Node ? node("dd") : node("dd", value, className);
    if (value instanceof Node) dd.append(value);
    return [node("dt", label), dd];
  }));
}

const STATE = {
  near: ["near", "good"], in_room: ["in room", "good"], nearby: ["nearby", ""],
  away: ["away", "dim"], not_connected: ["not connected", "dim"], unknown: ["unknown", "warn"],
};

function presenceRow(sensor, device, seen) {
  const [label, className] = STATE[seen.state] || [seen.state, ""];
  const row = node("tr");
  row.append(node("td", sensor), node("td", device), node("td", label, className));
  if (seen.state === "unknown") {
    const reason = node("td", seen.reason, "dim");
    reason.colSpan = 2;
    row.append(reason);
  } else {
    row.append(
      node("td", seen.metres_rough === undefined ? "–" : `~${seen.metres_rough} m`, "n"),
      node("td", seen.seen_seconds_ago === undefined ? "–" : ago(seen.seen_seconds_ago), "n"),
    );
  }
  return row;
}

function renderPresence(sensors) {
  const rows = [];
  for (const [sensor, devices] of Object.entries(sensors).sort()) {
    if (devices.state === "unknown") {
      rows.push(presenceRow(sensor, "–", devices));
      continue;
    }
    for (const [device, seen] of Object.entries(devices).sort()) rows.push(presenceRow(sensor, device, seen));
  }
  if (!rows.length) {
    const empty = node("td", "No sensors are set up.", "dim");
    empty.colSpan = 5;
    const row = node("tr");
    row.append(empty);
    rows.push(row);
  }
  $("presence").replaceChildren(...rows);
}

function locationLink(place) {
  const lat = place.latitude.toFixed(5);
  const lon = place.longitude.toFixed(5);
  const link = node("a", `${lat}, ${lon}`);
  link.href = `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=17/${lat}/${lon}`;
  link.rel = "noreferrer noopener";
  link.target = "_blank";
  return link;
}

function renderPhone(phone, now) {
  const place = phone.location;
  const rows = [phone.connected
    ? ["App", phone.since ? `connected for ${duration(now - phone.since)}` : "connected", "good"]
    : ["App", phone.gone_at ? `not connected, lost ${ago(now - phone.gone_at)}` : "not connected since the server started", "bad"]];
  if (place.latitude !== undefined) {
    rows.push(["Location", locationLink(place)]);
    if (place.accuracy_m !== undefined && place.accuracy_m !== null) rows.push(["Accuracy", `±${Math.round(place.accuracy_m)} m`]);
    rows.push(["Fix asked", ago(place.age_seconds)]);
  } else if (place.error) {
    rows.push(["Location", place.error, "bad"]);
  } else {
    rows.push(["Location", phone.connected ? "asking the phone…" : "phone not connected", "dim"]);
  }
  facts($("phone"), rows);
}

function renderWatch(watch) {
  const rows = [];
  if (watch.error) {
    rows.push(["Status", watch.error, "bad"]);
  } else if (watch.linked === undefined) {
    rows.push(["Status", "asking the phone…", "dim"]);
  } else if (!watch.linked) {
    rows.push(["Status", "not linked", "dim"]);
  } else {
    rows.push(["Link", watch.connected ? "connected" : "not connected", watch.connected ? "good" : "bad"]);
    if (watch.battery_percent !== undefined) {
      rows.push(["Battery", `${watch.battery_percent}%`, watch.battery_percent < 20 ? "bad" : ""]);
    }
  }
  if (watch.age_seconds !== undefined) rows.push(["Asked", ago(watch.age_seconds)]);
  facts($("watch"), rows);
}

function renderServer(server) {
  const rows = [["Up for", duration(server.uptime_seconds)]];
  if (server.claude !== undefined) rows.push(["Claude", server.claude ? "process running" : "no process yet"]);
  if (server.discord !== undefined) rows.push(["Discord", server.discord ? "connected" : "not connected", server.discord ? "good" : "bad"]);
  if (server.memory_mb !== undefined) rows.push(["Memory", `${server.memory_mb} MB`]);
  if (server.load !== undefined) rows.push(["Load", server.load]);
  rows.push(["Disk free", `${server.disk_free_gb} GB (${server.disk_free_percent}%)`, server.disk_free_percent < 10 ? "bad" : ""]);
  if (server.modules_off.length) rows.push(["Modules off", server.modules_off.join(", ")]);
  facts($("server"), rows);
}

function renderDevices(devices, reporters, now) {
  const rows = devices.map((device) => {
    const report = reporters[device.listener];
    const detail = device.listener
      ? `report-only${report ? `, reported ${ago(report.seconds_ago)}${report.listening ? "" : ", can't listen"}` : ", no report yet"}`
      : "full access";
    return [device.name, detail];
  });
  facts($("devices"), rows.length ? rows : [["None", "No device is paired."]]);
}

function renderProblems(problems) {
  if (!problems.length) {
    const row = node("tr");
    row.append(node("td", "None.", "dim"));
    $("problems").replaceChildren(row);
    return;
  }
  $("problems").replaceChildren(...problems.map((problem) => {
    const row = node("tr");
    row.append(node("td", clock(problem.time), "time"), node("td", problem.source, "source"), node("td", problem.text, "text"));
    return row;
  }));
}

function render(status) {
  const issues = status.issues;
  $("attention").hidden = !issues.length;
  $("issues").replaceChildren(...issues.map((issue) => node("li", issue)));
  $("summary").textContent = issues.length ? `${issues.length} need${issues.length === 1 ? "s" : ""} attention` : "all normal";
  $("summary").className = issues.length ? "bad" : "good";
  renderPresence(status.sensors);
  renderPhone(status.phone, status.now);
  renderWatch(status.watch);
  renderServer(status.server);
  renderDevices(status.devices, status.reporters, status.now);
  renderProblems(status.problems);
}

/* Live: who is speaking, and where each request's time goes. It follows /dashboard/live, which gives the last
   requests from the trace files first (timings and scores only) and then every event as it happens, with names and
   what was said. The server drops those a minute after the last page stopped asking. */
const LIVE_REQUESTS = 30;
const LIVE_SPEAKERS = 20;
const LIVE_POLL_MS = 1000;
const PINNED_MS = 30000;
let live = null;
let liveRunning = false;
let liveNext = -1;
let threshold = 0.45;
let selected = null;
let pinnedAt = 0;
let drawing = false;
const requests = new Map();
const speakers = [];

const STAGES = {
  audio_received: "Audio received", stt: "Speech to text", speaker_id: "Speaker ID", voices: "Voice profile",
  instant: "Instant answer", door: "Door", brain: "Claude", brain_first_words: "First words", tool: "Tool",
  tts: "Voice", first_audio: "First audio", delivery: "Delivery", message: "Message", photo: "Photo", stopped: "Stopped",
};
const ROLES = { owner: "owner", family: "family", friend: "friend", guest: "unknown guest" };

function seconds(ms) {
  return ms === undefined || ms === null ? "–" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`;
}

function meter(score) {
  const box = node("div", null, "meter");
  const fill = node("div", null, score !== null && score !== undefined && score >= threshold ? "fill" : "fill guest");
  fill.style.width = `${Math.max(0, Math.min(1, score || 0)) * 100}%`;
  const mark = node("div", null, "mark");
  mark.style.left = `${threshold * 100}%`;
  mark.title = `threshold ${threshold}`;
  box.append(fill, mark);
  return box;
}

function speakerName(speaker) {
  if (!speaker) return "";
  return speaker.name ? `${speaker.name} (${ROLES[speaker.role] || speaker.role})` : ROLES[speaker.role] || speaker.role;
}

function addEvent(event) {
  let request = requests.get(event.trace);
  if (!request) {
    request = { id: event.trace, source: event.source, start: event.time, events: [], speaker: null };
    requests.set(event.trace, request);
    while (requests.size > LIVE_REQUESTS) requests.delete(requests.keys().next().value);
  }
  request.events.push(event);
  if (event.stage === "request") {
    if (event.phase === "start") request.start = event.time;
    else request.end = event;
    request.via = event.via || request.via;
  }
  if (event.stage === "first_audio") request.firstAudio = event.ms;
  if (event.text !== undefined) {
    if (event.stage === "stt" || event.stage === "message" || event.stage === "photo") request.heard = event.text;
    if (event.stage === "delivery") request.reply = event.text;
  }
  if (event.stage === "speaker_id" && event.phase === "end") {
    request.speaker = { role: event.role, score: event.score, name: event.name, time: event.time };
    speakers.push(request.speaker);
    while (speakers.length > LIVE_SPEAKERS) speakers.shift();
  }
  return request;
}

/* Pairs each start with its end, so every stage becomes one bar, and the rest become points in time. */
function lanes(request) {
  const open = new Map();
  const result = [];
  for (const event of request.events) {
    if (event.stage === "request") continue;
    const key = event.stage + (event.tool ? ":" + event.tool : "");
    const offset = (event.time - request.start) * 1000;
    if (event.phase === "start") {
      open.set(key, [...(open.get(key) || []), { offset, event }]);
    } else if (event.phase === "end") {
      const started = (open.get(key) || []).shift();
      const begin = started ? started.offset : offset - (event.ms || 0);
      result.push({ event, offset: begin, ms: event.ms || 0 });
    } else {
      result.push({ event, offset, point: true });
    }
  }
  for (const pending of open.values()) {
    for (const started of pending) result.push({ event: started.event, offset: started.offset, running: true });
  }
  return result.sort((a, b) => a.offset - b.offset);
}

function laneLabel(event) {
  const name = STAGES[event.stage] || event.stage;
  if (event.stage === "tool") return `${name}: ${event.tool}`;
  if (event.stage === "stt" && event.engine) return `${name} (${event.engine}${event.prepared ? ", early" : ""})`;
  if (event.stage === "tts" && event.engine) return `${name} (${event.engine}${event.cached ? ", cached" : ""}${event.fallback ? ", fallback" : ""})`;
  if (event.stage === "speaker_id" && event.score !== undefined && event.score !== null) return `${name} ${event.score.toFixed(2)}`;
  if (event.stage === "delivery" && event.kind) return `${name} (${event.kind})`;
  return name;
}

function renderWaterfall(request) {
  const box = $("waterfall");
  if (!request) return box.replaceChildren(node("p", "No requests yet. Ask Mitauri something.", "dim"));
  const items = lanes(request);
  const total = request.end ? request.end.ms : Math.max(1, ...items.map((i) => i.offset + (i.ms || 0)), (Date.now() / 1000 - request.start) * 1000);
  const firstWords = request.events.find((e) => e.stage === "brain_first_words");
  const headline = node("div", null, "headline");
  const fact = (label, value) => {
    const span = node("span", `${label} `);
    span.append(node("strong", value));
    return span;
  };
  headline.append(fact("Total", request.end ? seconds(total) : "running"), fact("First audio", seconds(request.firstAudio)));
  if (firstWords) headline.append(fact("Claude's first words", seconds(firstWords.ms)));
  if (request.speaker) headline.append(fact("Speaker", speakerName(request.speaker)));
  const rows = items.map((item) => {
    const lane = node("div", null, "lane");
    const track = node("div", null, "track");
    const bar = node("div", null, `bar ${item.point ? "point" : ""} ${item.event.status || ""}`);
    bar.style.left = `${Math.min(100, item.offset / total * 100)}%`;
    if (!item.point) bar.style.width = `${Math.max(0.4, (item.running ? total - item.offset : item.ms) / total * 100)}%`;
    bar.title = `${laneLabel(item.event)}: starts at ${seconds(item.offset)}${item.point ? "" : `, takes ${seconds(item.ms)}`}`;
    track.append(bar);
    const value = item.point ? `at ${seconds(item.offset)}` : item.running ? "running" : seconds(item.ms);
    lane.append(node("span", laneLabel(item.event), "label"), track, node("span", value, "n"));
    return lane;
  });
  const said = [];
  if (request.heard) said.push(saidLine("Heard", request.heard));
  if (request.reply) said.push(saidLine("Answered", request.reply));
  box.replaceChildren(headline, ...rows, ...said);
}

function saidLine(label, text) {
  const line = node("p", null, "said");
  line.append(node("span", `${label}: `), document.createTextNode(text));
  return line;
}

function renderLive() {
  drawing = false;
  const latest = speakers[speakers.length - 1];
  const now = $("speaker-now");
  if (latest) {
    const score = latest.score === null || latest.score === undefined ? "too short" : latest.score.toFixed(2);
    now.replaceChildren(node("span", speakerName(latest), `who ${latest.role === "guest" ? "warn" : "good"}`),
      node("span", score, "score"), meter(latest.score), node("span", `threshold ${threshold}`, "dim"));
  } else {
    now.replaceChildren(node("span", "Nobody has spoken yet.", "dim"));
  }
  $("speakers").replaceChildren(...[...speakers].reverse().map((speaker) => {
    const row = node("tr");
    const bar = node("td", null, "meter-cell");
    bar.append(meter(speaker.score));
    row.append(node("td", clock(speaker.time), "time"), node("td", speakerName(speaker)),
      node("td", speaker.score === null || speaker.score === undefined ? "too short" : speaker.score.toFixed(2), "n"), bar);
    return row;
  }));
  const newest = [...requests.values()].reverse();
  if (!requests.has(selected)) selected = newest.length ? newest[0].id : null;
  $("requests").replaceChildren(...newest.map((request) => {
    const row = node("tr", null, request.id === selected ? "selected" : "");
    const status = request.end ? request.end.status : "running";
    const from = request.via ? `${request.source} (${request.via})` : request.source;
    row.append(node("td", clock(request.start), "time"), node("td", from + (request.end && request.end.job ? `: ${request.end.job}` : "")),
      node("td", speakerName(request.speaker)), node("td", seconds(request.firstAudio), "n"),
      node("td", request.end ? seconds(request.end.ms) : "…", "n"), node("td", status, status === "ok" ? "good" : status === "running" ? "dim" : "bad"));
    row.addEventListener("click", () => {
      selected = request.id;
      pinnedAt = Date.now();
      renderLive();
    });
    return row;
  }));
  renderWaterfall(requests.get(selected));
}

function drawSoon() {
  if (!drawing) {
    drawing = true;
    requestAnimationFrame(renderLive);
  }
}

/* Asked every second rather than streamed: some virus scanners hold a response back until it's complete. */
async function pollLive() {
  clearTimeout(live);
  try {
    const response = await fetch(`/dashboard/live?after=${liveNext}`);
    if (response.status === 401) return showLogin();
    if (!response.ok) throw new Error(String(response.status));
    const body = await response.json();
    threshold = body.threshold;
    if (body.history) {
      requests.clear();
      speakers.length = 0;
      for (const events of body.history) for (const event of events) addEvent(event);
    }
    for (const event of body.events) {
      const isNew = !requests.has(event.trace);
      addEvent(event);
      /* A new request takes over the waterfall, unless you clicked one in the last half minute. */
      if (isNew && event.stage === "request" && Date.now() - pinnedAt > PINNED_MS) selected = event.trace;
    }
    liveNext = body.next;
    $("live-state").textContent = "live";
    $("live-state").className = "dim";
    /* Only when something changed: drawing replaces the rows, and a click in that moment would be lost. */
    if (body.history || body.events.length || [...requests.values()].some((request) => !request.end)) drawSoon();
  } catch {
    $("live-state").textContent = "not reaching the server";
    $("live-state").className = "bad";
  }
  if (liveRunning) live = setTimeout(pollLive, LIVE_POLL_MS);
}

function startLive() {
  if (liveRunning) return;
  liveRunning = true;
  liveNext = -1;
  pollLive();
}

function stopLive() {
  liveRunning = false;
  clearTimeout(live);
  $("live-state").textContent = "";
}

function showLogin() {
  signedIn = false;
  stopLive();
  clearTimeout(timer);
  $("status").hidden = true;
  $("logout").hidden = true;
  $("login").hidden = false;
  $("summary").textContent = "";
  $("updated").textContent = "";
}

async function poll() {
  clearTimeout(timer);
  try {
    const response = await fetch("/dashboard/status");
    if (response.status === 401) return showLogin();
    if (!response.ok) throw new Error(String(response.status));
    render(await response.json());
    signedIn = true;
    if (!document.hidden) startLive();  // it may have been hidden while this was loading
    lastGood = Date.now();
    $("login").hidden = true;
    $("status").hidden = false;
    $("logout").hidden = false;
    $("updated").textContent = `updated ${clock(lastGood / 1000)}`;
    $("updated").className = "";
  } catch {
    $("summary").textContent = "server not answering";
    $("summary").className = "bad";
    $("updated").textContent = lastGood ? `last answer ${clock(lastGood / 1000)}` : "";
  }
  /* A hidden tab stops polling, and with it the phone stops being asked for its location. */
  if (!document.hidden) timer = setTimeout(poll, POLL_MS);
}

async function login(code) {
  $("login-error").hidden = true;
  let response;
  try {
    response = await fetch("/dashboard/login", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
    });
  } catch {
    response = null;
  }
  if (!response || !response.ok) {
    $("login").hidden = false;
    $("login-error").textContent = response && response.status === 429
      ? "Too many wrong tries. Wait 15 minutes."
      : "That code didn't work. Codes work once and expire after 10 minutes.";
    $("login-error").hidden = false;
    return;
  }
  $("code").value = "";
  poll();
}

$("login").addEventListener("submit", (event) => {
  event.preventDefault();
  login($("code").value.trim());
});

$("logout").addEventListener("click", async () => {
  await fetch("/dashboard/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearTimeout(timer);
    stopLive();
  } else if (signedIn) {
    poll();
  }
});

/* The code in the link sits after the #, so it's never sent in a URL or kept in the address bar. */
const linked = location.hash.slice(1);
if (linked) {
  history.replaceState(null, "", location.pathname);
  login(linked);
} else {
  poll();
}
