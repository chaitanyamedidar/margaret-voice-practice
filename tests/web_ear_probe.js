// Page probe: runs the script in web/index.html against a stub browser, offline.
// Run: node tests/web_ear_probe.js      Prints what the page actually does; no network, no providers.
// Every numbered line states the wanted behaviour and ends in PASS or FAIL; exit code 1 on any FAIL.
// What it cannot show (needs a real microphone and browser) is listed at the bottom of the output.
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");
const html = fs.readFileSync(path.join(__dirname, "..", "web", "index.html"), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];
const encode = (event) => new TextEncoder().encode(JSON.stringify(event) + "\n");

// transcribe: one status or [status, text] per call, the last one repeating.
// speakStatus: status of every /speak call, or a list with the last one repeating. retractStatus: status of /retract.
// doneStatus: the session status each turn ends with. suggestEnd: the suggest_end value each turn ends with.
// endCard: the body of the /session/{id}/end response. turnsLeft: turns_left on each done event (left out when undefined).
async function page({ transcribe = [[200, ""]], speech = true, playRejects = false, speakStatus = 200,
                      retractStatus = 200, doneStatus = "active", suggestEnd = null, turnsLeft = undefined,
                      endCard = { message: "m", evidence: {}, kind: "too_short" } } = {}) {
  const w = { now: 0, level: 0, tick: null, tickMs: 0, cleared: false, trackStopped: false, recorders: [],
              spoken: [], fetched: [], sent: [], hints: [], turns: [], inFlight: 0, maxInFlight: 0,
              gate: null, els: {}, focused: null };
  const el = (id) => {
    if (w.els[id]) return w.els[id];
    const node = { id, value: id === "accent" ? "en-GB" : "", options: [], checked: false,
      hidden: id === "hint" || id === "browser-notice", text: "",
      classList: { toggle() {}, add() {}, remove() {} }, dataset: {}, disabled: false, removed: false,
      children: [], replaceChildren() {}, append(...kids) { node.children.push(...kids); }, scrollIntoView() {},
      remove() { node.removed = true; }, focus() { w.focused = id; }, querySelector: () => el(id + "-child") };
    Object.defineProperty(node, "textContent", { get: () => node.text,
      set: (value) => { node.text = value; if (id === "hint") w.hints.push(value); } });
    return (w.els[id] = node);
  };
  class Recorder {
    constructor() { this.state = "inactive"; this.mimeType = "audio/webm"; w.recorders.push(this); }
    start() { this.state = "recording"; this.startedAt = w.now; }
    stop() {
      this.state = "inactive"; this.kept = !!this.onstop;   // a scrapped spare has no handlers left
      if (this.ondataavailable) this.ondataavailable({ data: { size: 3 } });
      if (this.onstop) this.onstop();
    }
  }
  const reply = (status, body) => ({ ok: status === 200, status, statusText: "", json: async () => body,
                                     blob: async () => ({}) });
  const window = { MediaRecorder: Recorder, speechSynthesis: {} };
  if (speech) window.SpeechRecognition = class { start() {} stop() {} abort() {} };
  const ctx = {
    window, console, location: { search: "" }, URLSearchParams, Uint8Array, Float32Array,
    TextDecoder, Math, Promise, JSON,
    navigator: { languages: ["en-GB"], mediaDevices: { getUserMedia: async () =>
      ({ getTracks: () => [{ stop() { w.trackStopped = true; } }] }) } },
    localStorage: { getItem: () => null, setItem() {} },
    document: { getElementById: el, createElement: () => el("new" + Math.random()), querySelector: () => null },
    speechSynthesis: { getVoices: () => [], cancel() {}, // the browser voice "finishes" each sentence at once
      speak: (u) => { w.spoken.push(u.text); setImmediate(() => u.onend && u.onend()); } },
    SpeechSynthesisUtterance: function (t) { this.text = t; },
    AudioContext: class {
      createAnalyser() { return { getFloatTimeDomainData: (a) => a.fill(w.level) }; }
      createMediaStreamSource() { return { connect() {} }; }
      resume() {} close() {}
    },
    MediaRecorder: Recorder, Blob: class { constructor() { this.size = 3; this.type = "audio/webm"; } },
    URL: { createObjectURL: () => "blob:x", revokeObjectURL() {} },
    // a clip that is allowed to play becomes audible at once and never ends by itself
    Audio: class { pause() {} play() {
      if (playRejects) return Promise.reject(new Error("blocked"));
      setImmediate(() => this.onplaying && this.onplaying()); return new Promise(() => {}); } },
    performance: { now: () => w.now }, setInterval: (f, ms) => { w.tick = f; w.tickMs = ms; w.cleared = false; return 1; },
    clearInterval: () => { w.cleared = true; }, setTimeout,
    fetch: async (url, options = {}) => {
      w.fetched.push(url);
      if (url === "/voice") return reply(200, { provider: "deepgram", listen: "deepgram" });
      if (url.startsWith("/transcribe")) {
        w.sent.push({ type: options.headers["Content-Type"], at: w.now });
        const next = transcribe.length > 1 ? transcribe.shift() : transcribe[0];
        const [status, text] = Array.isArray(next) ? next : [next, ""];
        return reply(status, status === 200 ? { text } : { detail: "stub" });
      }
      if (url === "/speak") {   // one status for every call, or a list with the last one repeating
        const status = Array.isArray(speakStatus) ? (speakStatus.length > 1 ? speakStatus.shift() : speakStatus[0]) : speakStatus;
        return reply(status, { detail: "voice problem" });
      }
      if (url.endsWith("/retract")) return reply(retractStatus, retractStatus === 200
        ? { status: "active", turn: 0, trust: 5 } : { detail: "nothing to retract" });
      if (url.endsWith("/end")) return reply(200, endCard);
      if (url.endsWith("/resume")) return reply(200, { status: "active" });
      if (url === "/turn/stream") {
        w.turns.push(JSON.parse(options.body).text);
        w.inFlight += 1; w.maxInFlight = Math.max(w.maxInFlight, w.inFlight);
        const n = w.turns.length;
        const lines = [encode({ type: "sentence", speaker: "margaret", text: "Reply " + n + " first." }),
                       encode({ type: "sentence", speaker: "margaret", text: "Reply " + n + " second." }),
                       encode({ type: "done", status: doneStatus, turn: 2 * n, speaker: "margaret", suggest_end: suggestEnd, turns_left: turnsLeft })];
        let i = 0;
        // With a gate set, the reply stops after its first sentence until the probe opens the gate.
        return { ok: true, status: 200, body: { getReader: () => ({ read: async () => {
          if (i === 1 && w.gate) await w.gate;
          if (i < lines.length) return { value: lines[i++], done: false };
          w.inFlight -= 1; return { value: undefined, done: true };
        } }) } };
      }
      return reply(200, { session_id: "s" });
    },
  };
  window.SpeechSynthesisUtterance = ctx.SpeechSynthesisUtterance;
  vm.createContext(ctx);
  vm.runInContext(script + "\nthis.app = app; this.speak = speak;", ctx);
  w.ctx = ctx; w.app = ctx.app;
  w.settle = async (times = 12) => { for (let i = 0; i < times; i++) await new Promise((r) => setImmediate(r)); };
  await el("start").onclick();
  await w.settle();
  // advance the page's own level meter, at whatever interval the page asked for
  w.run = async (ms, level) => { for (let t = 0; t < ms; t += w.tickMs) { w.now += w.tickMs; w.level = level; w.tick(); await w.settle(2); } };
  w.say = async (ms, level = 0.1) => { await w.run(ms, level); await w.run(2200, 0); await w.settle(); };
  w.type = async (text) => { el("typed-text").value = text; el("typed").onsubmit({ preventDefault() {} }); await w.settle(); };
  w.hold = () => { let open; w.gate = new Promise((r) => { open = r; }); return async () => { w.gate = null; open(); await w.settle(30); }; };
  w.kept = () => w.recorders.filter((r) => r.kept);
  w.running = () => w.recorders.filter((r) => r.state === "recording").length;
  w.hint = () => (w.els.hint && !w.els.hint.hidden ? w.els.hint.text : "");
  return w;
}

let failed = 0;
const show = (name, ok, detail = "") => {
  if (!ok) failed += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (detail === "" ? "" : "  [" + detail + "]"));
};

(async () => {
  console.log("--- hands-free: the start of a line and short words (problem 4) ---");
  let w = await page();
  await w.run(3000, 0); const onset = w.now; await w.say(600);
  let clip = w.kept()[0];
  show("1  the clip that is sent starts before the speech did", clip && clip.startedAt < onset && w.sent.length === 1,
       clip ? `clip began ${onset - clip.startedAt} ms before speech; sent as ${w.sent[0].type}` : "no clip");
  show("1b lead-in silence is under 1 s", clip && onset - clip.startedAt <= 1000);

  w = await page();
  await w.run(1000, 0); await w.run(200, 0.1); await w.run(2200, 0); await w.settle();
  show("2  a 200 ms word ('No') is recorded and sent", w.sent.length === 1, `clips sent: ${w.sent.length}`);

  w = await page();
  await w.run(10000, 0.01);
  show("2b 10 s of room noise, hands-free armed: nothing is sent; spare recordings stay at 2 or fewer",
       w.sent.length === 0 && w.running() <= 2, `sent ${w.sent.length}, running ${w.running()}, made and dropped ${w.recorders.length}`);

  w = await page(); w.els.handsfree.checked = false;
  await w.run(1000, 0); await w.run(1000, 0.2);
  show("2c hands-free off: nothing is recorded at all until the button is pressed", w.recorders.length === 0);

  console.log("--- talking while Margaret is thinking or answering (problem 5) ---");
  w = await page({ transcribe: [[200, "Spoken line."]] }); let open = w.hold();
  await w.type("First line.");
  const speakingBefore = w.app.speaking;
  await w.run(600, 0.2);
  show("3  talking over her while her reply is still arriving stops her voice and starts listening",
       speakingBefore > 0 && w.app.speaking === 0 && w.app.listening, `speaking ${speakingBefore} -> ${w.app.speaking}`);
  await w.run(2200, 0); await w.settle();
  show("3b that line is heard, held, and shown as waiting (not sent yet, not dropped)",
       w.app.held.length === 1 && w.turns.length === 1 && /waiting to send/.test(w.els.interim.text),
       `status: "${w.els.status.text}" / "${w.els.interim.text}"`);
  await open();
  show("3c it goes as the next turn once the first finishes; turns never overlap",
       w.turns.length === 2 && w.turns[1] === "Spoken line." && w.maxInFlight === 1,
       `turns: ${JSON.stringify(w.turns)}, most in flight: ${w.maxInFlight}`);
  show("3d the rest of the interrupted reply is shown but not spoken", !w.spoken.includes("Reply 1 second.")
       && w.fetched.filter((u) => u === "/speak").length === 3, `/speak calls: ${w.fetched.filter((u) => u === "/speak").length} (1 before the interruption, 2 for the next reply)`);

  w = await page({ transcribe: [[200, "One."], [200, "Two."]] }); open = w.hold();
  await w.type("First line."); w.app.speaking = 0;    // as if her voice had not started yet
  await w.say(300); await w.say(300);
  show("3e a second line said in the same wait is added to the held one (together under 1200 characters)",
       w.app.held.length === 1 && w.app.held[0].text === "One. Two.", JSON.stringify(w.app.held.map((h) => h.text)));
  await open();
  show("3f both go to Margaret as one turn", w.turns[1] === "One. Two.", JSON.stringify(w.turns));

  w = await page({ transcribe: [[200, "Spoken line."]], doneStatus: "paused_for_support" }); open = w.hold();
  await w.type("First line."); await w.say(600); await open();
  show("3g if the turn in flight pauses the session for support, the held line is not sent",
       w.turns.length === 1 && !w.app.held.length && w.app.status === "paused_for_support", JSON.stringify(w.turns));

  w = await page(); w.app.speaking = 1; w.app.audible = true;
  await w.run(1000, 0.1);
  show("   control: loud speech over her (reply finished arriving) interrupts", w.app.listening && w.app.speaking === 0);

  w = await page(); w.app.speaking = 1; w.app.audible = true;
  await w.run(1000, 0.035);
  show("4  UNCHANGED (problem 9, owner's choice): speech at 0.035 over her, under the 0.04 bar, does not interrupt",
       !w.app.listening);

  console.log("--- button press with a quiet voice (problem 4) ---");
  w = await page({ transcribe: [[200, "Quiet line."]] }); w.els.handsfree.checked = false;
  await w.els.mic.onclick(); await w.settle();
  await w.run(3000, 0.012); await w.run(2200, 0); await w.settle();
  show("5  button press, quiet voice (0.012) for 3 s: sent when it pauses", w.sent.length === 1 && w.turns[0] === "Quiet line.",
       `sent at ${w.sent[0] ? w.sent[0].at : "-"} ms`);
  w = await page(); w.els.handsfree.checked = false;
  await w.els.mic.onclick(); await w.settle();
  await w.run(9000, 0.004); await w.settle();
  show("5b button press, barely any sound for 9 s: clip still sent at 8 s, not thrown away", w.sent.length === 1,
       `hint: "${w.hint()}"`);

  console.log("--- /transcribe failures (problem 3, contract section 1) ---");
  w = await page({ transcribe: [502] }); await w.run(500, 0); await w.say(600);
  show("6  one 502: listening stays on the server ear, student asked to say it again",
       w.app.listen === "deepgram" && !w.trackStopped && /say that again/.test(w.hint()), `hint: "${w.hint()}"`);
  await w.say(600);
  show("6b a second 502 in a row: browser listening; microphone let go; label no longer promises interrupting",
       w.app.listen === "browser" && w.trackStopped && w.cleared && !/even while Margaret/.test(w.els["handsfree-label"].text),
       `hint: "${w.hint()}"`);
  w = await page({ transcribe: [502, [200, "Fine."], 502] }); await w.run(500, 0);
  await w.say(600); await w.say(600); await w.say(600);
  show("6c 502, success, 502: the success resets the count, still on the server ear", w.app.listen === "deepgram" && w.turns[0] === "Fine.");
  w = await page({ transcribe: [413] }); await w.run(500, 0); await w.say(600); await w.say(600);
  show("6d 413 (twice): hint to say one thing at a time, listening stays", w.app.listen === "deepgram" && /one thing at a time/.test(w.hint()),
       `hint: "${w.hint()}"`);
  for (const code of [429, 503]) {
    w = await page({ transcribe: [code] }); await w.run(500, 0); await w.say(600);
    show(`6e one ${code}: browser listening straight away`, w.app.listen === "browser", `hint: "${w.hint()}"`);
  }
  w = await page({ transcribe: [404] }); await w.run(500, 0); await w.say(600);
  const after404 = w.app.listen; await w.say(600);
  show("6f 404 is treated as 502 (stays after one, switches after two)", after404 === "deepgram" && w.app.listen === "browser");

  w = await page({ transcribe: [502], speech: false }); await w.run(500, 0); await w.say(600); await w.say(600);
  show("7  no browser recogniser after the switch: hint says to type, hands-free is switched off and disabled",
       w.els.mic.disabled && /type/.test(w.hint()) && !/browser will listen/.test(w.hint())
       && w.els.handsfree.disabled && !w.els.handsfree.checked, `hint: "${w.hint()}"`);

  w = await page(); await w.els.end.onclick(); await w.settle();
  show("8  after End: microphone tracks stopped and the level meter stopped", w.trackStopped && w.cleared);

  console.log("--- Margaret's voice (problem 10 and the refused clip) ---");
  w = await page({ playRejects: true });
  w.ctx.speak("Hello dear.", "margaret"); await w.settle();
  show("9  audio playback refused: the browser voice says that sentence", w.spoken.includes("Hello dear."));

  w = await page({ speakStatus: 429 });
  await w.type("First line."); await w.type("Second line.");
  const told = w.hints.filter((h) => /voice limit/.test(h)).length;
  show("10 /speak 429: browser voice from then on, and the student is told once",
       w.app.voice === "browser" && w.spoken.length === 4 && told === 1 && !w.els["browser-notice"].hidden,
       `browser voice said ${w.spoken.length} sentences; told ${told} time(s): "${w.els["browser-notice"].text}"`);
  w = await page({ speakStatus: 500 });
  await w.type("First line.");
  show("10b every /speak call failing (500): browser voice says each sentence; after two in a row the student is told once",
       w.spoken.length === 2 && w.app.voice === "browser" && w.hints.filter((h) => /did not answer twice/.test(h)).length === 1
       && !w.hints.some((h) => /voice limit/.test(h)), `hint: "${w.hint()}"`);
  w = await page({ speakStatus: [500, 200] });
  await w.type("First line."); await w.type("Second line.");
  show("10c one failed sentence: browser voice for that sentence only, provider voice kept, no message",
       w.spoken.length === 1 && w.app.voice === "deepgram" && w.fetched.filter((u) => u === "/speak").length === 4
       && !w.hints.some((h) => /voice/.test(h)), `browser voice said ${w.spoken.length}, /speak calls ${w.fetched.filter((u) => u === "/speak").length}`);

  console.log("--- 'That is not what I said' (problem 6, contract section 4) ---");
  w = await page(); open = w.hold();
  await w.type("First line.");
  show("11 no control while a turn is in progress", w.app.retract === null);
  await open();
  const first = w.app.retract;
  show("11b after Margaret answers: a button on the student's line, visible", first && !first.button.hidden
       && first.student.children.includes(first.button) && first.button.type === "button", first ? `"${first.button.text}"` : "");
  await w.type("Second line.");
  show("11c only the latest line has it (the older one's is removed)", first.button.removed && w.app.retract && w.app.retract !== first);
  const second = w.app.retract; w.app.speaking = 1;
  await second.button.onclick(); await w.settle();
  show("11d 200: both bubbles removed, her voice stopped, hint to say it again",
       second.student.removed && second.reply.removed && w.app.speaking === 0 && w.app.retract === null
       && /Say it again/.test(w.hint()) && w.fetched.includes("/session/s/retract"), `hint: "${w.hint()}"; focus on: ${w.focused}`);

  w = await page({ retractStatus: 409 }); await w.type("First line.");
  let last = w.app.retract; await last.button.onclick(); await w.settle();
  show("11e 409: transcript left alone, short hint, control withdrawn", !last.student.removed && !last.reply.removed
       && w.app.retract === null && /no longer be taken back/.test(w.hint()), `hint: "${w.hint()}"`);
  w = await page({ retractStatus: 500 }); await w.type("First line.");
  last = w.app.retract; await last.button.onclick(); await w.settle();
  show("11f server error: transcript left alone, hint, the button can be tried again",
       !last.student.removed && w.app.retract === last && !last.button.disabled && /could not be taken back/.test(w.hint()));
  w = await page({ doneStatus: "paused_for_support" }); await w.type("First line.");
  show("11g no control in the support pause", w.app.retract === null);
  w = await page(); await w.type("First line."); last = w.app.retract;
  await w.els.end.onclick(); await w.settle();
  show("11h no control after End", w.app.retract === null && last.button.removed);

  console.log(failed ? `\n${failed} FAILED` : "\nall lines PASS");
  console.log("Not shown by this probe (stub microphone, stub recorder): that two MediaRecorders can run on one\n"
    + "microphone stream in the real browser; that the kept clip is a playable webm the speech service accepts;\n"
    + "real loudness levels for a short or quiet word; echo of Margaret's voice starting a recording; keyboard\n"
    + "focus and the look of the button.");
  process.exitCode = failed ? 1 : 0;
})();
