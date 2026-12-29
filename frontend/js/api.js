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
  if (s) { $("#whoMail").textContent = s.user.email; $("#myId").textContent = "User ID: " + s.user.id; }
  if (s) { loadSongs(); loadVoices(); loadPlan(); } else { renderSongs([]); renderVoices([]); $("#planBox").hidden = true; }
  document.dispatchEvent(new CustomEvent("melody:session"));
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
    if (s.audio_url && s.vocal_type === "Video") {
      const vid = document.createElement("video"); vid.controls = true; vid.src = s.audio_url; vid.hidden = true;
      vid.style.cssText = "width:100%;flex-basis:100%;border-radius:10px";
      const w = document.createElement("button"); w.className = "btn"; w.textContent = "Watch";
      w.onclick = () => { vid.hidden = !vid.hidden; if (vid.hidden) vid.pause(); else vid.play(); };
      const dl = document.createElement("a"); dl.className = "btn ghost"; dl.textContent = "Download"; dl.href = s.audio_url; dl.download = (s.title || "video") + ".mp4";
      card.append(w, dl, vid);
    } else if (s.audio_url && s.vocal_type === "Cleanup") {
      const p = document.createElement("button"); p.className = "btn"; p.textContent = "Play";
      p.onclick = () => window.loadTrack(s.audio_url, s.title || "Cleaned recording", "Voice cleanup");
      const dl = document.createElement("a"); dl.className = "btn ghost"; dl.textContent = "Download"; dl.href = s.audio_url; dl.download = (s.title || "cleaned") + ".mp3";
      card.append(p, dl);
    } else if (s.audio_url) {
      const p = document.createElement("button"); p.className = "btn"; p.textContent = "Play";
      p.onclick = () => window.loadTrack(s.audio_url, s.title || "Untitled", s.genre + ", " + s.language);
      card.append(p);
      const m = document.createElement("button"); m.className = "btn ghost"; m.textContent = "Add my instrument";
      m.onclick = () => openMix(s);
      card.append(m);
      const v = document.createElement("button"); v.className = "btn ghost"; v.textContent = "Make lyric video";
      v.onclick = () => openVideo(s);
      card.append(v);
      const tk = document.createElement("button"); tk.className = "btn ghost"; tk.textContent = "Talking photo";
      tk.onclick = () => openTalk(s);
      card.append(tk);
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
  try {
    const all = await api("/api/songs");
    renderSongs(all.filter(s => s.vocal_type !== "Lyrics"));
    renderLyricsList(all.filter(s => s.vocal_type === "Lyrics" && s.status === "done"));
  } catch (e) { say(e.message); }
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
    bpm: f.get("bpm") ? +f.get("bpm") : null, duration: +f.get("duration") || 180, instrumental: !!f.get("instrumental"), accept_terms: !!$("#freeTerms").checked};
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

window.melodyApi = {api, session: () => session};

async function init() {
  try {
    const c = await api("/api/config");
    if (!c.supabase_url || !c.anon_key) throw new Error("x");
    sb = supabase.createClient(c.supabase_url, c.anon_key);
  } catch (e) {
    $("#authForm").hidden = true; $("#who").hidden = false;
    $("#who").textContent = typeof supabase === "undefined"
      ? "Login could not start: the sign-in library did not load. Check your internet connection or ad blocker, then reload the page."
      : "Accounts are not configured on this server yet, or could not start (" + (e && e.message ? e.message : e) + "). Check the Supabase variables in Render.";
    return;
  }
  setSession((await sb.auth.getSession()).data.session);
  handlePaymentReturn();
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

// ---- Plans and payments ----
let region = "INTL", planInfo = null;
const money = (p) => region === "KE" ? "KES " + p.kes.toLocaleString() : "$" + p.usd + " (charged as KES " + p.kes.toLocaleString() + ")";
function renderPrices() {
  if (!planInfo) return;
  $("#pWeekly").textContent = money(planInfo.prices.weekly) + " per week";
  $("#pMonthly").textContent = money(planInfo.prices.monthly) + " per month";
}
async function loadPlan() {
  try {
    const p = planInfo = await api("/api/plan");
    $("#planBox").hidden = false;
    const use = p.used + " of " + p.limit + " songs used in the last " + p.window_days + " days.";
    $("#planLine").textContent = p.plan === "admin" ? "Plan: Admin. Unlimited songs and covers." : p.plan === "free" ? "Plan: Free. " + use + " Songs up to " + p.max_seconds + " seconds, no covers."
      : "Plan: " + p.plan + ", active until " + new Date(p.expires_at).toLocaleDateString() + ". " + use;
    if (p.plan === "free" && p.retention_days) $("#planLine").textContent += " Free-plan songs are deleted after " + p.retention_days + " days.";
    $("#freeTermsBox").hidden = p.plan !== "free";
    const adm = p.plan === "admin";  // admins never see pricing
    $("#planBox").querySelectorAll(".grid, p.note").forEach(e => e.hidden = adm || (e.classList.contains("ke") && region !== "KE"));
    $("#planBox label.ke").hidden = adm || region !== "KE";
    renderPrices();
  } catch (e) { say(e.message); }
}
async function detectRegion() {  // automatic: from the visitor's IP address, no manual choice
  try { const g = await api("/api/geo"); region = g.country === "KE" ? "KE" : "INTL"; } catch {}
  document.querySelectorAll(".ke").forEach(e => e.hidden = region !== "KE");
  document.querySelectorAll(".card-btn").forEach(e => e.textContent = region === "KE" ? "Card or bank" : "Pay with card");
  renderPrices();
}
async function pollPayment(ref, ms) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    await sleep(4000);
    const r = await api("/api/checkout/verify?reference=" + encodeURIComponent(ref));
    if (r.status === "paid") { say("Payment received. Your " + r.plan + " plan is active."); loadPlan(); return; }
    if (["failed", "abandoned", "reversed"].includes(r.gateway)) { say("The payment was not completed. Try again."); return; }
  }
  say("No confirmation yet. If you approved the payment, your plan will activate shortly.");
}
async function payMpesa(plan) {
  const phone = $("#mpPhone").value.trim();
  if (!phone) return say("Enter your M-Pesa phone number first.");
  try {
    say("Sending the M-Pesa request to your phone...");
    const d = await api("/api/checkout/mpesa", {method: "POST", body: JSON.stringify({plan, phone})});
    say("Check your phone and enter your M-Pesa PIN to pay KES " + planInfo.prices[plan].kes.toLocaleString() + ".");
    await pollPayment(d.reference, 190000);
  } catch (e) { say(e.message); }
}
document.querySelectorAll("[data-plan]").forEach(b => b.onclick = async () => {
  if (b.dataset.method === "mpesa") return payMpesa(b.dataset.plan);
  try {
    const d = await api("/api/checkout", {method: "POST", body: JSON.stringify({plan: b.dataset.plan, region})});
    location.href = d.url;
  } catch (e) { say(e.message); }
});
async function handlePaymentReturn() {
  const ref = new URLSearchParams(location.search).get("reference");
  if (!ref || !session) return;
  history.replaceState(null, "", location.pathname); location.hash = "#account";
  say("Confirming your payment...");
  try {
    for (let i = 0; i < 5; i++) {
      const r = await api("/api/checkout/verify?reference=" + encodeURIComponent(ref));
      if (r.status === "paid") { say("Payment received. Your " + r.plan + " plan is active."); loadPlan(); return; }
      await sleep(3000);
    }
    say("Payment not confirmed yet. If you were charged, your plan will activate shortly.");
  } catch (e) { say(e.message); }
}
detectRegion();

// ---- Voice Cleanup ----
[["fxWarmth", "fxWarmthV", " dB"], ["fxClarity", "fxClarityV", " dB"], ["fxBright", "fxBrightV", " dB"], ["fxRev", "fxRevV", "%"]].forEach(([i, o, unit]) => {
  const a = $("#" + i), b = $("#" + o), show = () => { b.textContent = (+a.value > 0 && unit === " dB" ? "+" : "") + a.value + unit; };
  a.oninput = show; show();
});
$("#cleanForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!session) { say("Sign in first."); location.hash = "#account"; return; }
  const file = $("#cleanFile").files[0];
  if (!file) return say("Choose a recording first.");
  if (!$("#cleanRights").checked) return say("Confirm the recording is yours or you have permission to use it.");
  const fd = new FormData();
  fd.append("file", file, file.name); fd.append("noise", $("#cleanNoise").value); fd.append("loudness", $("#cleanLufs").value);
  fd.append("language", $("#cleanLang").value); fd.append("rights", "on");
  fd.append("warmth", $("#fxWarmth").value); fd.append("clarity", $("#fxClarity").value); fd.append("bright", $("#fxBright").value);
  fd.append("deess", $("#fxDeess").value); fd.append("compress", $("#fxCompress").value);
  fd.append("reverb", $("#fxReverb").value); fd.append("reverb_amount", $("#fxRev").value);
  if ($("#cleanPreview").checked) fd.append("preview", "on");
  if ($("#cleanPauses").checked) fd.append("trim_pauses", "on");
  if ($("#cleanFillers").checked) fd.append("remove_fillers", "on");
  try {
    say("Uploading...");
    const r = await fetch("/api/cleanups", {method: "POST", headers: {Authorization: "Bearer " + session.access_token}, body: fd});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Upload failed (" + r.status + ")");
    say("Uploaded. Waiting for a worker. This can take a while for long recordings."); poll(d.job_id);
  } catch (err) { say(err.message); }
});

// ---- Talking photo (own face only) ----
let talkSong = null, talkSelfie = null, talkStream = null;
const stopCam = () => { if (talkStream) { talkStream.getTracks().forEach(t => t.stop()); talkStream = null; } $("#talkVideo").hidden = true; $("#talkSnap").hidden = true; };
function openTalk(s) {
  talkSong = s; talkSelfie = null; $("#talkPhoto").value = ""; $("#talkPrev").hidden = true; $("#talkConsent").checked = false;
  $("#talkTitle").textContent = "Talking photo for: " + (s.title || "Untitled");
  $("#talkBox").hidden = false; $("#talkBox").scrollIntoView({block: "nearest"});
}
$("#talkCancel").onclick = () => { stopCam(); $("#talkBox").hidden = true; };
$("#talkCam").onclick = async () => {
  try {
    talkStream = await navigator.mediaDevices.getUserMedia({video: {facingMode: "user"}});
    $("#talkVideo").srcObject = talkStream; $("#talkVideo").hidden = false; $("#talkSnap").hidden = false;
  } catch { say("Camera access was blocked. Allow it in your browser settings and try again."); }
};
$("#talkSnap").onclick = () => {
  const v = $("#talkVideo"), c = document.createElement("canvas");
  c.width = v.videoWidth; c.height = v.videoHeight; c.getContext("2d").drawImage(v, 0, 0);
  c.toBlob((b) => { talkSelfie = b; $("#talkPrev").src = URL.createObjectURL(b); $("#talkPrev").hidden = false; stopCam(); }, "image/jpeg", 0.92);
};
$("#talkGo").onclick = async () => {
  if (!session) return say("Sign in first.");
  const photo = $("#talkPhoto").files[0];
  if (!photo) return say("Choose a clear photo of your own face.");
  if (!talkSelfie) return say("Take a live selfie with the camera.");
  if (!$("#talkConsent").checked) return say("Confirm this is your own face.");
  const fd = new FormData();
  fd.append("photo", photo, photo.name); fd.append("selfie", talkSelfie, "selfie.jpg"); fd.append("song_id", talkSong.id);
  fd.append("clip_start", $("#talkStart").value || "0"); fd.append("consent", "on");
  try {
    say("Uploading...");
    const r = await fetch("/api/talking", {method: "POST", headers: {Authorization: "Bearer " + session.access_token}, body: fd});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Upload failed (" + r.status + ")");
    $("#talkBox").hidden = true; say("Uploaded. Waiting for the GPU worker..."); poll(d.job_id);
  } catch (e) { say(e.message); }
};

// ---- Lyric video ----
let vidSong = null;
function openVideo(s) {
  vidSong = s; $("#vidTitle").textContent = "Lyric video for: " + (s.title || "Untitled"); $("#vidLyrics").value = s.lyrics || "";
  $("#vidBox").hidden = false; $("#vidBox").scrollIntoView({block: "nearest"});
}
$("#vidCancel").onclick = () => { $("#vidBox").hidden = true; };
$("#vidGo").onclick = async () => {
  if (!session) return say("Sign in first.");
  try {
    const r = await api("/api/videos", {method: "POST", body: JSON.stringify({song_id: vidSong.id, lyrics: $("#vidLyrics").value, lyrics_start: +$("#vidStart").value || 0, align: $("#vidAlign").checked})});
    $("#vidBox").hidden = true; say("Queued. Waiting for the GPU worker..."); poll(r.job_id);
  } catch (e) { say(e.message); }
};

// ---- Lyrics Studio ----
function renderLyricsList(list) {
  const box = $("#lyricsList"); box.replaceChildren();
  for (const s of list) {
    const card = document.createElement("div"); card.className = "card row";
    const t = document.createElement("b"); t.style.flex = "1"; t.textContent = s.title;
    const o = document.createElement("button"); o.className = "btn ghost"; o.textContent = "Open";
    o.onclick = () => { $("#lyricsOut").value = s.lyrics || ""; window.scrollTo({top: 0}); };
    const d = document.createElement("button"); d.className = "btn ghost"; d.textContent = "Delete";
    d.onclick = async () => { if (!confirm("Delete these lyrics?")) return; try { await api("/api/songs/" + s.id, {method: "DELETE"}); loadSongs(); } catch (e) { say(e.message); } };
    card.append(t, o, d); box.append(card);
  }
}
$("#lyricsForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!session) { say("Sign in first."); location.hash = "#account"; return; }
  const body = {prompt: $("#lyTopic").value.trim(), genre: $("#lyGenre").value, mood: $("#lyMood").value, language: $("#lyLang").value, duration: +$("#lyLen").value};
  if (body.prompt.length < 3) return say("Tell me what the song is about.");
  try {
    const r = await api("/api/lyrics/generate", {method: "POST", body: JSON.stringify(body)});
    for (;;) {
      await sleep(3000);
      const j = await api("/api/jobs/" + r.job_id);
      if (j.status === "done") { $("#lyricsOut").value = (await api("/api/songs/" + r.song_id)).lyrics || ""; say("Lyrics ready. Edit them, then use them in Create Song."); loadSongs(); return; }
      if (j.status === "failed") return say("Writing lyrics failed: " + (j.error_message || "unknown error"));
      say(j.status === "running" ? "Writing lyrics..." : "Queued. Waiting for the GPU worker. If none is running, start the Kaggle notebook.");
    }
  } catch (err) { say(err.message); }
});
$("#lyUse").onclick = () => {
  const text = $("#lyricsOut").value.trim();
  if (!text) return say("Write or paste some lyrics first.");
  document.querySelector('#songForm [name=lyrics]').value = text; location.hash = "#create";
};

// ---- Add your own instrument ----
let mixSong = null, mixBlob = null, mixRec = null, mixChunks = [];
function openMix(s) {
  mixSong = s; mixBlob = null; $("#mixFile").value = ""; $("#mixPrev").hidden = true; $("#mixRec").textContent = "Record along with the song";
  $("#mixTitle").textContent = "Add your instrument to: " + (s.title || "Untitled");
  $("#mixBox").hidden = false; $("#mixBox").scrollIntoView({block: "nearest"});
}
$("#mixCancel").onclick = () => { $("#mixBox").hidden = true; if (mixRec && mixRec.state === "recording") mixRec.stop(); };
$("#mixRec").onclick = async () => {
  const player = document.querySelector("#audio");
  if (mixRec && mixRec.state === "recording") { mixRec.stop(); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: false, noiseSuppression: false}});
    mixRec = new MediaRecorder(stream); mixChunks = [];
    mixRec.ondataavailable = (e) => mixChunks.push(e.data);
    mixRec.onstop = () => {
      stream.getTracks().forEach(t => t.stop()); player.pause();
      mixBlob = new Blob(mixChunks, {type: mixRec.mimeType});
      $("#mixPrev").src = URL.createObjectURL(mixBlob); $("#mixPrev").hidden = false; $("#mixRec").textContent = "Record again";
    };
    window.loadTrack(mixSong.audio_url, mixSong.title || "Untitled", "recording along");  // plays the song from the start
    player.addEventListener("ended", () => { if (mixRec.state === "recording") mixRec.stop(); }, {once: true});
    mixRec.start(); $("#mixRec").textContent = "Stop recording";
  } catch { say("Microphone access was blocked. Allow it in your browser settings and try again."); }
};
$("#mixGo").onclick = async () => {
  if (!session) return say("Sign in first.");
  const file = $("#mixFile").files[0] || mixBlob;
  if (!file) return say("Upload or record your instrument first.");
  if (!$("#mixRights").checked) return say("Confirm the recording is yours or you have permission to use it.");
  const t = file.type || "", ext = t.includes("ogg") ? ".ogg" : t.includes("mp4") ? ".m4a" : ".webm";
  const fd = new FormData();
  fd.append("song_id", mixSong.id); fd.append("gain", $("#mixGain").value); fd.append("offset", $("#mixOffset").value || "0"); fd.append("rights", "on");
  fd.append("file", file, file.name || "instrument" + ext);
  try {
    say("Uploading...");
    const r = await fetch("/api/mixes", {method: "POST", headers: {Authorization: "Bearer " + session.access_token}, body: fd});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Upload failed (" + r.status + ")");
    $("#mixBox").hidden = true; say("Uploaded. Waiting for the GPU worker..."); poll(d.job_id);
  } catch (e) { say(e.message); }
};

// ---- Voice Studio ----
const PHRASES = ["The quick brown fox jumps over the lazy dog near the river.",
  "Every morning I walk to the market and buy fresh bread.",
  "Music helps me remember where I come from and where I’m going.",
  "Bright lights over the city make the evening feel alive."];
let vrec, vchunks = [], vblob = null, vtimer, vstart = 0;
function newPhrase() { $("#phrase").textContent = PHRASES[Math.floor(Math.random() * PHRASES.length)]; }
function renderVoices(list) {
  const box = $("#voiceList"), sel = $("#voiceSel");
  box.replaceChildren(); [...sel.options].slice(1).forEach(o => o.remove());
  for (const v of list) {
    const card = document.createElement("div"); card.className = "card row";
    const n = document.createElement("b"); n.style.flex = "1"; n.textContent = v.voice_name;
    const d = document.createElement("button"); d.className = "btn ghost"; d.textContent = "Delete";
    d.onclick = async () => {
      if (!confirm("Delete this voice?")) return;
      try { await api("/api/voices/" + v.id, {method: "DELETE"}); loadVoices(); } catch (e) { say(e.message); }
    };
    card.append(n, d); box.append(card);
    const o = document.createElement("option"); o.value = v.id; o.textContent = "My voice: " + v.voice_name; sel.append(o);
  }
}
async function loadVoices() { try { renderVoices(await api("/api/voices")); } catch (e) { say(e.message); } }
$("#newPhrase").onclick = newPhrase; newPhrase();
$("#vrec").onclick = async () => {
  if (vrec && vrec.state === "recording") { vrec.stop(); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({audio: true});
    vrec = new MediaRecorder(stream); vchunks = [];
    vrec.ondataavailable = (e) => vchunks.push(e.data);
    vrec.onstop = () => {
      clearTimeout(vtimer); stream.getTracks().forEach(t => t.stop());
      if (Date.now() - vstart < 8000) { vblob = null; $("#vprev").hidden = true; say("Too short. Record at least 10 seconds."); $("#vrec").textContent = "Record again"; return; }
      vblob = new Blob(vchunks, {type: vrec.mimeType});
      $("#vprev").src = URL.createObjectURL(vblob); $("#vprev").hidden = false; $("#vrec").textContent = "Record again";
    };
    vstart = Date.now(); vrec.start(); $("#vrec").textContent = "Stop recording";
    vtimer = setTimeout(() => { if (vrec.state === "recording") vrec.stop(); }, 30000);
  } catch { say("Microphone access was blocked. Allow it in your browser settings and try again."); }
};
$("#vsave").onclick = async () => {
  if (!session) { say("Sign in first."); location.hash = "#account"; return; }
  if (!vblob) return say("Record your voice first.");
  if (!$("#vconsent").checked) return say("Confirm this is your own voice.");
  const t = vblob.type || "", ext = t.includes("ogg") ? ".ogg" : t.includes("mp4") ? ".m4a" : ".webm";
  const fd = new FormData();
  fd.append("file", vblob, "voice" + ext); fd.append("voice_name", $("#vname").value.trim() || "My voice"); fd.append("consent", "on");
  try {
    const r = await fetch("/api/voices", {method: "POST", headers: {Authorization: "Bearer " + session.access_token}, body: fd});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Upload failed (" + r.status + ")");
    say("Voice saved. Choose it in AI Cover Studio."); vblob = null; $("#vprev").hidden = true; $("#vconsent").checked = false; loadVoices();
  } catch (e) { say(e.message); }
};
async function checkWorker() {
  try {
    const s = await (await fetch("/api/status")).json(), n = $("#workerNote");
    n.hidden = s.worker_online;
    if (!s.worker_online) n.textContent = "The AI worker is offline right now" + (s.queue ? " (" + s.queue + " request" + (s.queue === 1 ? "" : "s") + " waiting)" : "") + ". New requests will wait in the queue and finish when it is back.";
  } catch {}
}
checkWorker(); setInterval(checkWorker, 60000);
init();
})();
