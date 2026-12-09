// Accounts, song jobs and library. Talks to the same-origin API and Supabase Auth.
(() => {
const $ = (s) => document.querySelector(s);
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
let sb = null, session = null;

async function api(path, opts = {}) {
  const headers = {"Content-Type": "application/json", ...(session ? {Authorization: "Bearer " + session.access_token} : {})};
  const r = await fetch(path, {...opts, headers});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Request failed (" + r.status + ")");
  return d;
}

function setSession(s) {
  session = s;
  $("#authForm").hidden = !!s; $("#who").hidden = !s;
  if (s) $("#whoMail").textContent = s.user.email;
  if (s) loadSongs(); else renderSongs([]);
}

function renderSongs(songs) {
  const box = $("#songList"); box.replaceChildren();
  if (!songs.length) {
    box.innerHTML = '<div class="card empty"><p>No saved songs yet. Sign in and create a song.</p></div>'; return;
  }
  for (const s of songs) {
    const card = document.createElement("div"); card.className = "card row";
    const t = document.createElement("div"); t.style.flex = "1";
    const b = document.createElement("b"); b.textContent = s.title || "Untitled";
    const m = document.createElement("div"); m.className = "note";
    m.textContent = [s.genre, s.language, s.vocal_type].filter(Boolean).join(", ") + " | " + s.status + (s.error_message ? ": " + s.error_message : "");
    t.append(b, m); card.append(t);
    if (s.audio_url) {
      const p = document.createElement("button"); p.className = "btn"; p.textContent = "Play";
      p.onclick = () => window.loadTrack(s.audio_url, s.title || "Untitled", s.genre + ", " + s.language);
      card.append(p);
    }
    const d = document.createElement("button"); d.className = "btn ghost"; d.textContent = "Delete";
    d.onclick = async () => {
      if (!confirm("Delete this song?")) return;
      try { await api("/api/songs/" + s.id, {method: "DELETE"}); loadSongs(); } catch (e) { say(e.message); }
    };
    card.append(d); box.append(card);
  }
}

async function loadSongs() {
  try { renderSongs(await api("/api/songs")); } catch (e) { say(e.message); }
}

async function poll(id) {
  try {
    for (;;) {
      await sleep(4000);
      const j = await api("/api/jobs/" + id);
      if (j.status === "done") { say("Song ready. Find it in My Music Library."); loadSongs(); return; }
      if (j.status === "failed") { say("Generation failed: " + (j.error_message || "unknown error")); loadSongs(); return; }
      say(j.status === "running" ? "Generating... " + j.progress + "%" : "Queued. Waiting for the GPU worker. If none is running, start the Colab notebook.");
    }
  } catch (e) { say(e.message); }
}

window.melody = {generate: async (f) => {
  if (!session) { say("Sign in first, then generate your song."); location.hash = "#account"; return; }
  const body = {title: f.get("title") || "Untitled", prompt: f.get("prompt"), lyrics: f.get("lyrics"),
    genre: f.get("genre"), language: f.get("language"), vocal_type: f.get("vocal"), mood: f.get("mood"),
    bpm: f.get("bpm") ? +f.get("bpm") : null, duration: +f.get("duration") || 180, instrumental: !!f.get("instrumental")};
  try { const r = await api("/api/generate", {method: "POST", body: JSON.stringify(body)}); say("Queued. Waiting for the GPU worker..."); poll(r.job_id); }
  catch (e) { say(e.message); }
},
cover: async (fd) => {
  if (!session) { say("Sign in first, then create your cover."); location.hash = "#account"; return; }
  try {
    say("Uploading...");
    const r = await fetch("/api/covers", {method: "POST", headers: {Authorization: "Bearer " + session.access_token}, body: fd});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Upload failed (" + r.status + ")");
    say("Uploaded. Waiting for the GPU worker..."); poll(d.job_id);
  } catch (e) { say(e.message); }
}};

async function init() {
  try {
    const c = await api("/api/config");
    if (!c.supabase_url || !c.anon_key) throw new Error("x");
    sb = supabase.createClient(c.supabase_url, c.anon_key);
  } catch { $("#authForm").hidden = true; $("#who").hidden = false; $("#who").textContent = "Accounts are not configured on this server yet. Add the Supabase variables in Render."; return; }
  setSession((await sb.auth.getSession()).data.session);
  sb.auth.onAuthStateChange((ev, s) => {
    setSession(s);
    if (ev === "PASSWORD_RECOVERY") { const p = prompt("New password (8+ characters)"); if (p) sb.auth.updateUser({password: p}).then(({error}) => say(error ? error.message : "Password updated.")); }
  });
}
const creds = () => ({email: $("#email").value.trim(), password: $("#pass").value});
$("#authForm").addEventListener("submit", async (e) => {
  e.preventDefault(); const {error} = await sb.auth.signInWithPassword(creds()); if (error) say(error.message);
});
$("#signUp").onclick = async () => {
  const {error} = await sb.auth.signUp(creds()); say(error ? error.message : "Account created. Check your email to confirm it, then log in.");
};
$("#reset").onclick = async () => {
  const {email} = creds(); if (!email) return say("Enter your email first.");
  const {error} = await sb.auth.resetPasswordForEmail(email, {redirectTo: location.origin}); say(error ? error.message : "Password reset email sent.");
};
$("#signOut").onclick = () => sb.auth.signOut();
init();
})();
