// Melody AI frontend. Set API_URL once the FastAPI backend exists (Phase 2).
const API_URL = location.origin; // frontend and API are served by the same Render service
const $ = (s) => document.querySelector(s);
const banner = $("#banner");

function say(msg) { banner.textContent = msg; banner.hidden = false; banner.scrollIntoView({block: "nearest"}); }
function needBackend(feature) {
  say(feature + " is not available yet: its AI model is not connected, so nothing was generated.");
}

// Router
const views = [...document.querySelectorAll(".view")];
function route() {
  const id = (location.hash || "#home").slice(1);
  const target = views.some(v => v.id === id) ? id : "home";
  views.forEach(v => v.hidden = v.id !== target);
  document.querySelectorAll("#nav a").forEach(a => a.classList.toggle("on", a.hash === "#" + target));
  banner.hidden = true;
  $("#side").classList.remove("open");
  if (target === "library") drawWave();
}
addEventListener("hashchange", route); route();
$("#menu").onclick = () => $("#side").classList.toggle("open");

// Backend status
if (API_URL) {
  fetch(API_URL + "/health").then(r => r.ok ? 0 : Promise.reject()).then(() => {
    $("#conn span").textContent = "Backend connected"; $("#conn i").style.background = "var(--ok)";
  }).catch(() => { $("#conn span").textContent = "Backend unreachable"; });
}

// Forms validate, then refuse honestly when no backend is connected.
$("#songForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  if (!f.get("prompt").trim() && !f.get("lyrics").trim()) return say("Add a song description or lyrics first.");
  if (!API_URL) return needBackend("Song generation");
  return window.melody.generate(f);
});
$("#coverForm").addEventListener("submit", (e) => {
  e.preventDefault();
  if (!$("#coverFile").files.length) return say("Choose a song file first.");
  if (!$("#rights").checked) return say("Confirm you have the rights to the audio and the voice before continuing.");
  needBackend("AI covers");
});
$("#lyricsForm").addEventListener("submit", (e) => { e.preventDefault(); needBackend("Lyrics generation"); });
$("#artForm").addEventListener("submit", (e) => { e.preventDefault(); needBackend("Artwork generation"); });

// Browser voice recording (local preview only; upload comes with the backend)
let rec, chunks = [];
$("#recBtn").onclick = async () => {
  const btn = $("#recBtn"), msg = $("#recMsg");
  if (rec && rec.state === "recording") { rec.stop(); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({audio: true});
    rec = new MediaRecorder(stream); chunks = [];
    rec.ondataavailable = (e) => chunks.push(e.data);
    rec.onstop = () => {
      stream.getTracks().forEach(t => t.stop());
      msg.textContent = "Recorded: ";
      const a = document.createElement("audio");
      a.controls = true; a.src = URL.createObjectURL(new Blob(chunks, {type: rec.mimeType}));
      msg.appendChild(a); btn.textContent = "Record again";
    };
    rec.start(); btn.textContent = "Stop recording"; msg.textContent = "Recording...";
  } catch { say("Microphone access was blocked. Allow it in your browser settings and try again."); }
};

// Player
const audio = $("#audio"), seek = $("#seek"), playBtn = $("#play"), wave = $("#wave");
const fmt = (s) => isFinite(s) ? Math.floor(s / 60) + ":" + String(Math.floor(s % 60)).padStart(2, "0") : "0:00";
audio.volume = .8;
playBtn.onclick = () => { if (!audio.src) return say("Open an audio file first."); audio.paused ? audio.play() : audio.pause(); };
audio.onplay = () => playBtn.textContent = "Pause";
audio.onpause = () => playBtn.textContent = "Play";
audio.onloadedmetadata = () => $("#dur").textContent = fmt(audio.duration);
audio.ontimeupdate = () => { $("#cur").textContent = fmt(audio.currentTime); seek.value = audio.duration ? audio.currentTime / audio.duration * 1000 : 0; drawWave(); };
seek.oninput = () => { if (audio.duration) audio.currentTime = seek.value / 1000 * audio.duration; };
$("#vol").oninput = (e) => audio.volume = e.target.value / 100;

let peaks = [];
function drawWave() {
  if (!wave.clientWidth) return;
  const w = wave.width = wave.clientWidth * devicePixelRatio, h = wave.height = 56 * devicePixelRatio, x = wave.getContext("2d");
  const n = peaks.length || 1, bw = w / n, prog = audio.duration ? audio.currentTime / audio.duration : 0;
  const css = getComputedStyle(document.documentElement);
  peaks.forEach((p, i) => {
    x.fillStyle = i / n < prog ? css.getPropertyValue("--v") : css.getPropertyValue("--line");
    const bh = Math.max(2, p * h); x.fillRect(i * bw + 1, (h - bh) / 2, Math.max(1, bw - 2), bh);
  });
}
$("#localFile").onchange = async (e) => {
  const file = e.target.files[0]; if (!file) return;
  const url = URL.createObjectURL(file);
  audio.src = url; $("#pTitle").textContent = file.name.replace(/\.[^.]+$/, ""); $("#pMeta").textContent = "Local file";
  const dl = $("#dl"); dl.href = url; dl.download = file.name; dl.hidden = false;
  try {
    const buf = await new AudioContext().decodeAudioData(await file.arrayBuffer());
    const d = buf.getChannelData(0), n = 120, step = Math.floor(d.length / n);
    peaks = Array.from({length: n}, (_, i) => { let m = 0; for (let j = 0; j < step; j += 200) m = Math.max(m, Math.abs(d[i * step + j] || 0)); return m; });
    drawWave();
  } catch { peaks = []; }
};
addEventListener("resize", drawWave);

window.loadTrack = (url, title, meta) => {
  audio.src = url; peaks = []; drawWave();
  $("#pTitle").textContent = title; $("#pMeta").textContent = meta;
  const dl = $("#dl"); dl.href = url; dl.download = title + ((url.split("?")[0].match(/\.\w+$/) || [".mp3"])[0]); dl.hidden = false;
  audio.play();
};
