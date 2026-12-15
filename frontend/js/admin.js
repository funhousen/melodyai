// Admin panel. Everything here is also enforced on the server: only ADMIN_USER_IDS can call the admin API.
(() => {
const $ = (s) => document.querySelector(s);
const el = (tag, props = {}, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids); return e; };
const api = (...a) => window.melodyApi.api(...a);
const fmt = (d) => d ? new Date(d).toLocaleString() : "";
const TABS = ["Overview", "Users", "Songs", "Jobs", "Payments", "Storage", "Settings"];
let tab = "Overview", isAdmin = false;

const btn = (label, fn, ghost = true) => el("button", {className: "btn" + (ghost ? " ghost" : ""), textContent: label,
  onclick: async () => { try { await fn(); } catch (e) { say(e.message); } }});
function table(head, rows) {
  const t = el("table", {className: "tbl"}), tb = el("tbody");
  t.append(el("thead", {}, el("tr", {}, ...head.map(h => el("th", {textContent: h})))), tb);
  rows.forEach(r => tb.append(el("tr", {}, ...r.map(c => el("td", {}, c instanceof Node ? c : String(c ?? ""))))));
  return el("div", {className: "scroll"}, t);
}
const post = (url, body) => api(url, {method: "POST", body: JSON.stringify(body || {})});

async function overview(body) {
  const s = await api("/api/admin/stats");
  const items = [["Users", s.users], ["Songs", s.songs], ["Songs, last 7 days", s.songs_7d], ["Active subscriptions", s.active_subs],
    ["Revenue (KES)", s.revenue_kes.toLocaleString()], ["Jobs waiting or running", s.queue]];
  body.append(el("div", {className: "stats"}, ...items.map(([k, v]) =>
    el("div", {className: "card"}, el("div", {className: "note", textContent: k}), el("b", {className: "big", textContent: v})))));
  const w = await api("/api/admin/workers");
  body.append(el("div", {className: "card"}, el("b", {textContent: "GPU workers"}), el("p", {className: "note", textContent: w.length
    ? w.map(x => x.name + ": " + (x.online ? "online" : "offline") + " (last seen " + x.seconds_ago + "s ago)").join("   |   ")
    : "No worker has connected since the server last started."})));
}

async function users(body) {
  const q = el("input", {placeholder: "Search by email"}), out = el("div");
  const grant = (u, plan, days) => btn(days ? "+" + days + " days" : "Revoke", async () => {
    await post(`/api/admin/users/${u.id}/grant`, {plan, days}); load();
  });
  const load = async () => {
    const list = await api("/api/admin/users?q=" + encodeURIComponent(q.value.trim()));
    out.replaceChildren(table(["Email", "Joined", "Plan", "Actions"], list.map(u => [u.email, fmt(u.created_at),
      u.is_admin ? "Admin" : (u.plan ? u.plan + " until " + fmt(u.expires_at) : "Free"),
      el("div", {className: "row"}, grant(u, "weekly", 7), grant(u, "monthly", 30), grant(u, "none"),
        u.is_admin ? "" : btn("Delete", async () => {
          if (!confirm("Permanently delete " + u.email + " and all their songs and recordings?")) return;
          await api("/api/admin/users/" + u.id, {method: "DELETE"}); load();
        }))])));
  };
  body.append(el("div", {className: "row"}, q, btn("Search", load, false)), out);
  await load();
}

async function songs(body) {
  const list = await api("/api/admin/songs");
  body.append(table(["Title", "User", "Status", "Owner", "Created", "Actions"], list.map(s => [s.title, s.email,
    s.status + (s.error_message ? ": " + s.error_message : ""), s.owner, fmt(s.created_at),
    el("div", {className: "row"},
      s.status === "done" ? btn("Play", async () => {
        const d = await api(`/api/admin/songs/${s.id}/url`); location.hash = "#library"; window.loadTrack(d.url, s.title || "Untitled", s.genre || "");
      }) : "",
      btn("Delete", async () => { if (!confirm("Delete this song?")) return; await api("/api/admin/songs/" + s.id, {method: "DELETE"}); render(); }))])));
}

async function jobs(body) {
  const list = await api("/api/admin/jobs");
  body.append(table(["Type", "User", "Status", "Progress", "Error", "Created", "Actions"], list.map(j => [j.job_type, j.email, j.status,
    j.progress + "%", j.error_message, fmt(j.created_at),
    el("div", {className: "row"}, btn("Retry", async () => { await post(`/api/admin/jobs/${j.id}/retry`); render(); }),
      j.status === "done" || j.status === "failed" ? "" : btn("Cancel", async () => { await post(`/api/admin/jobs/${j.id}/cancel`); render(); }))])));
}

async function payments(body) {
  const list = await api("/api/admin/payments");
  body.append(table(["User", "Plan", "KES", "Status", "Created", "Reference"], list.map(p => [p.email, p.plan, p.amount_kes, p.status, fmt(p.created_at), p.reference])));
}

async function storage(body) {
  const s = await api("/api/admin/storage"), mb = (b) => (b / 1048576).toFixed(1) + " MB";
  const items = [["Used", mb(s.bytes) + " (" + Math.round(s.bytes / s.limit_bytes * 100) + "% of the 1 GB free plan)"], ["Files", s.files],
    ["Songs", mb(s.by_kind.songs)], ["Uploaded sources", mb(s.by_kind.sources)], ["Voice recordings", mb(s.by_kind.voices)]];
  body.append(el("div", {className: "stats"}, ...items.map(([k, v]) => el("div", {className: "card"}, el("div", {className: "note", textContent: k}), el("b", {textContent: v})))),
    el("div", {className: "row"}, btn("Run cleanup now", async () => {
      const r = await post("/api/admin/cleanup"); say("Deleted " + r.sources + " old uploads and " + r.songs + " expired free songs."); render();
    }, false)),
    el("p", {className: "note", textContent: "Cleanup removes uploaded source files older than 2 days, and free-plan songs older than the retention days in Settings (if set). It also runs automatically every 6 hours while the server is awake."}));
}

async function settings(body) {
  const c = await api("/api/admin/settings"), inp = {};
  const num = (k, v, step = "1") => (inp[k] = el("input", {type: "number", step, value: v}));
  const form = el("div", {className: "card grid"});
  form.append(el("label", {}, "KES per 1 USD", num("rate", c.rate, "0.01")));
  form.append(el("label", {}, "Delete free-plan songs after N days (0 keeps them)", num("retention", c.free_retention_days)));
  ["weekly", "monthly"].forEach(p => form.append(el("label", {}, p + " price (USD)", num("price_" + p, c.prices[p], "0.01"))));
  ["free", "weekly", "monthly"].forEach(p => {
    const l = c.limits[p];
    form.append(el("b", {className: "full", textContent: p + " plan limits"}),
      el("label", {}, "Songs", num(p + "_songs", l.songs)), el("label", {}, "Per how many days", num(p + "_window_days", l.window_days)),
      el("label", {}, "Longest song (seconds)", num(p + "_max_seconds", l.max_seconds)),
      el("label", {className: "check"}, inp[p + "_covers"] = el("input", {type: "checkbox", checked: l.covers}), "Covers allowed"));
  });
  const g = (k) => +inp[k].value;
  form.append(el("div", {className: "full"}, btn("Save settings", async () => {
    const limits = {};
    ["free", "weekly", "monthly"].forEach(p => limits[p] = {songs: g(p + "_songs"), window_days: g(p + "_window_days"), max_seconds: g(p + "_max_seconds"), covers: inp[p + "_covers"].checked});
    await api("/api/admin/settings", {method: "PUT", body: JSON.stringify({rate: g("rate"), free_retention_days: g("retention"), prices: {weekly: g("price_weekly"), monthly: g("price_monthly")}, limits})});
    say("Settings saved.");
  }, false)));
  body.append(form);
}

async function render() {
  const body = $("#adminBody"); body.replaceChildren();
  $("#adminTabs").replaceChildren(...TABS.map(t => el("button", {className: "btn" + (t === tab ? "" : " ghost"), textContent: t, onclick: () => { tab = t; render(); }})));
  try { await ({Overview: overview, Users: users, Songs: songs, Jobs: jobs, Payments: payments, Storage: storage, Settings: settings})[tab](body); }
  catch (e) { body.textContent = e.message; }
}

async function check() {
  isAdmin = false;
  if (window.melodyApi && window.melodyApi.session()) { try { isAdmin = (await api("/api/me")).is_admin; } catch {} }
  $("#adminLink").hidden = !isAdmin;
  if (isAdmin && location.hash === "#admin") render();
}
document.addEventListener("melody:session", check);
addEventListener("hashchange", () => { if (location.hash === "#admin" && isAdmin) render(); });
check();
})();
