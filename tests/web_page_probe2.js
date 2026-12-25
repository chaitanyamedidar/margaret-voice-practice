// Verifier's second page probe. Reuses the stub browser in web_ear_probe.js.
// Run: node tests/web_page_probe2.js     Each line states the wanted behaviour; FAIL = defect.
// The stub gives every session the same id, so line F also proves the page does not rely on the id.
"use strict";
const fs = require("fs"), path = require("path");
let harness = fs.readFileSync(path.join(__dirname, "web_ear_probe.js"), "utf8").split("let failed = 0;")[0];
// Two extra switches in the stub: which reply chunk the gate holds back, and a slow /transcribe.
harness = harness.replace("if (i === 1 && w.gate)", "if (i === (w.gateAt ?? 1) && w.gate)")
  .replace("const [status, text] = Array.isArray(next)", "if (w.sttGate) await w.sttGate; const [status, text] = Array.isArray(next)");
harness = harness.replace("getUserMedia: async () =>\n      (", "getUserMedia: async () =>\n      (await globalThis.MIC_GATE, ");
const page = new Function("require", "__dirname", harness + "\nreturn page;")(require, __dirname);

let failed = 0;
const show = (name, ok, detail = "") => {
  if (!ok) failed += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (detail === "" ? "" : "  [" + detail + "]"));
};
const speakCalls = (w) => w.fetched.filter((u) => u === "/speak").length;

(async () => {
  // A: a short noise (cough, chair, key press) while Margaret is thinking
  let w = await page({ transcribe: [[200, ""]] }); w.gateAt = 0; let open = w.hold();
  await w.type("First line.");
  await w.run(150, 0.05);          // 0.15 s of noise, no words
  await w.run(1000, 0);
  await open();
  show("A  a 0.15 s noise while she is thinking does not silence her whole reply", speakCalls(w) === 2,
       `/speak calls for the reply: ${speakCalls(w)} of 2`);
  await w.run(2500, 0); await w.settle();
  show("A2 ...and after the noise turns out to be no words, the reply has been voiced", speakCalls(w) === 2,
       `speak calls ${speakCalls(w)}, hint "${w.hint()}"`);

  // B: two held lines longer than one turn: nothing may be cut from what the student said
  const calm = "Well Margaret let me tell you about my morning. ".repeat(14).trim();
  w = await page({ transcribe: [[200, "Honestly I want to die. " + calm], [200, calm]] }); open = w.hold();
  await w.type("First line."); w.app.speaking = 0;
  await w.say(600); w.app.speaking = 0; await w.say(600);
  await open();
  const sent = w.turns.slice(1).join(" ");
  show("B  self-harm words in a held line survive a second held line", sent.includes("I want to die"),
       `sent ${sent.length} chars, starts "${sent.slice(0, 30)}"`);

  // C: failure count and listening provider in a NEW conversation
  w = await page({ transcribe: [502, 502, [200, "x"]] }); await w.run(500, 0); await w.say(600);
  await w.els.end.onclick(); await w.settle(); await w.app && await w.els.start.onclick;
  const again = () => w.els.feedback.children.find((c) => c.text === "Start a new conversation").onclick();
  await again(); await w.settle(); await w.run(500, 0); await w.say(600);
  show("C  one failure in a new conversation does not count the previous conversation's failure",
       w.app.listen === "deepgram", `listen: ${w.app.listen}`);
  w = await page({ transcribe: [429, [200, "x"]] }); await w.run(500, 0); await w.say(600);
  await w.els.end.onclick(); await w.settle(); await again(); await w.settle();
  show("C2 after a 429 (per-session budget) a new conversation listens through the server again",
       w.app.listen === "deepgram", `listen: ${w.app.listen}`);

  // D: non-429 /speak failures (the stub now takes a list of statuses, the last one repeating)
  w = await page({ speakStatus: [502, 200] }); await w.type("First line."); await w.type("Second line.");
  show("D  one 502 from /speak: browser voice for that sentence only, provider tried again later",
       speakCalls(w) === 4 && w.spoken.length === 1 && w.app.voice !== "browser", `/speak calls ${speakCalls(w)}, voice now ${w.app.voice}`);
  w = await page({ speakStatus: 502 }); await w.type("First line."); await w.type("Second line.");
  const toldVoice = w.hints.filter((h) => /voice has changed/.test(h)).length;
  show("D2 two failed sentences in a row: browser voice for the rest of the session, student told once",
       speakCalls(w) === 2 && w.spoken.length === 4 && w.app.voice === "browser" && toldVoice === 1,
       `/speak calls ${speakCalls(w)}, browser voice said ${w.spoken.length}, told ${toldVoice}: "${w.els["browser-notice"].text}"`);
  await w.els.end.onclick(); await w.settle();
  await w.els.feedback.children.find((c) => c.text === "Start a new conversation").onclick(); await w.settle();
  show("D3 a new conversation starts with the provider voice again and the notice gone",
       w.app.voice === "deepgram" && w.els["browser-notice"].hidden, `voice now ${w.app.voice}`);

  // E: a line that failed while a turn was in flight, with another line already held
  w = await page({ transcribe: [[200, "Held line."], 502] }); open = w.hold();
  await w.type("First line."); w.app.speaking = 0; await w.say(600); w.app.speaking = 0; await w.say(600);
  await open();
  show("E  the 'say that again' hint for a lost line is still visible after the held line is sent",
       /say that again/.test(w.hint()), `hint: "${w.hint()}"`);

  // F: a slow transcription still out when the student presses End, then starts again
  w = await page({ transcribe: [[200, "Old conversation line."]] }); w.gateAt = 0; open = w.hold();
  let release; await w.type("First line."); w.app.speaking = 0;
  w.sttGate = new Promise((r) => { release = r; }); await w.say(600);
  await open(); await w.els.end.onclick(); await w.settle(); await again(); await w.settle();
  w.sttGate = null; release(); await w.settle(30);
  show("F  a line recorded before End is not sent into the next conversation",
       !w.turns.includes("Old conversation line."), JSON.stringify(w.turns));

  // G: retract controls (expected to pass)
  w = await page({ transcribe: [[200, "Correction."]] }); await w.type("First line.");
  await w.els.mic.onclick(); await w.settle(); await w.run(500, 0.1);
  const r = w.app.retract; await r.button.onclick(); await w.settle();
  await w.run(2200, 0); await w.settle();
  show("G  retract pressed while recording: exchange removed, the new line is then sent once",
       r.student.removed && w.turns.length === 2 && w.turns[1] === "Correction.", JSON.stringify(w.turns));
  w = await page(); await w.type("First line."); w.els.handsfree.checked = false;
  await w.els.end.onclick(); await w.settle();
  show("G2 after End no recorder is left running", w.running() === 0 && w.cleared, `running ${w.running()}`);
  w = await page({ transcribe: [429] }); await w.run(1500, 0); await w.say(600); await w.run(2000, 0.1);
  show("G3 after the switch to browser listening no recorder is left running", w.running() === 0, `running ${w.running()}`);

  // H: the permission prompt is still open when the student presses End
  let allow; globalThis.MIC_GATE = new Promise((r) => { allow = r; });
  w = await page(); await w.type("First line."); await w.els.end.onclick(); await w.settle();
  allow(); await w.settle(30); globalThis.MIC_GATE = null;
  show("H  microphone allowed only after End: it is not left open", !w.tick || w.cleared || w.trackStopped,
       `level meter running: ${!!w.tick && !w.cleared}, track stopped: ${w.trackStopped}`);

  // A3: real words said while she is thinking do silence the reply, once they are known to be words
  w = await page({ transcribe: [[200, "Wait, Margaret."]] }); w.gateAt = 0; open = w.hold();
  await w.type("First line."); await w.run(600, 0.1); await w.run(2200, 0); await w.settle();
  await open();
  show("A3 words said while she is thinking: her reply is shown, not spoken, and the line goes next",
       speakCalls(w) === 2 && w.turns[1] === "Wait, Margaret." && w.spoken.length === 0, `/speak calls ${speakCalls(w)} (both for the second reply), turns ${JSON.stringify(w.turns)}`);
  // B2: two long held lines go as two turns, in order, each within the limit
  const long = "Well Margaret let me tell you about my morning. ".repeat(14).trim();
  w = await page({ transcribe: [[200, "One. " + long], [200, "Two. " + long]] }); open = w.hold();
  await w.type("First line."); w.app.speaking = 0; await w.say(600); w.app.speaking = 0; await w.say(600);
  const waiting = w.app.held.length; await open();
  show("B2 two held lines too long to join are sent whole as two turns, in order",
       waiting === 2 && w.turns.length === 3 && w.turns[1].startsWith("One.") && w.turns[2].startsWith("Two.")
       && w.turns.every((t) => t.length <= 1200) && w.maxInFlight === 1, `held ${waiting}, turn lengths ${w.turns.map((t) => t.length)}`);
  // I: retract whose first answer was lost, then 409
  w = await page({ retractStatus: 500 }); await w.type("First line.");
  const lost = w.app.retract; await lost.button.onclick(); await w.settle();
  const realFetch = w.ctx.fetch;
  w.ctx.fetch = async (url, o) => url.endsWith("/retract")
    ? { ok: false, status: 409, statusText: "", json: async () => ({ detail: "already retracted" }) } : realFetch(url, o);
  await lost.button.onclick(); await w.settle();
  show("I  409 after a failed retract: says the line may already be out, control removed",
       /may already have been taken out/.test(w.hint()) && w.app.retract === null && lost.button.removed, `hint: "${w.hint()}"`);

  // J: the session cost line (contract section 5), built from the contract's example as a fixture
  const cost = { claude_usd: 0.0212, listen_usd: 0.0031, voice_usd: 0.0486, total_usd: 0.0729,
                 listen_seconds: 41.2, voice_chars: 1620, listen_provider: "deepgram", voice_provider: "deepgram" };
  const wanted = "This session cost about $0.07: Claude $0.021, listening $0.003 (41 s), voice $0.049 (1,620 characters).";
  const point = { text: "t", turn: 1 }, heading = { went_well: [point], to_improve: [] };
  const cards = {
    "nothing said": { message: "m", evidence: {}, kind: "too_short", cost },
    "support-only": { message: "m", evidence: {}, kind: "support_only", outcome: "o", cost },
    "feedback": { message: "m", evidence: {}, kind: "feedback", student_turns: 3, confidence: "low", cost,
                  feedback: { summary: "s", communication: heading, consent: heading, dignity: heading, one_thing_to_try: "x" } },
  };
  const costEl = (w) => w.els["session-cost"];
  const ended = async (options) => { const w = await page(options); await w.type("First line."); w.focused = null;
                                     await w.els.end.onclick(); await w.settle(); return w; };
  for (const [kind, endCard] of Object.entries(cards)) {
    w = await ended({ endCard });
    show(`J  cost line on the ${kind} end card, shown without ?debug=1, wording as in the contract`,
         costEl(w) && !costEl(w).hidden && costEl(w).text === wanted && w.els.debug === undefined, costEl(w) ? costEl(w).text : "no element");
  }
  show("J2 the cost line is not inside the card's own children and takes no keyboard focus",
       !w.els.feedback.children.includes(costEl(w)) && w.focused !== "session-cost", `focus on: ${w.focused}`);
  w = await ended({ endCard: { message: "m", evidence: {}, kind: "too_short",
    cost: { ...cost, listen_usd: 0, listen_seconds: 0, listen_provider: "browser", voice_usd: 0, voice_chars: 0, voice_provider: "browser", total_usd: 0.0212 } } });
  show("J3 browser listening and browser voice read 'in the browser, no charge'",
       costEl(w).text === "This session cost about $0.02: Claude $0.021, listening in the browser, no charge, voice in the browser, no charge.", costEl(w).text);
  w = await ended();
  show("J4 an older server with no cost: no line, the card still appears, nothing thrown",
       costEl(w).hidden && costEl(w).text === "" && w.els.feedback.hidden === false && w.app.status === "ended");
  for (const bad of [null, "0.07", [], { total_usd: "x" }, { total_usd: NaN }, { total_usd: -1 }]) {
    w = await ended({ endCard: { message: "m", evidence: {}, kind: "too_short", cost: bad } });
    show(`J5 an unusable cost (${JSON.stringify(bad)}): no line and no error`, costEl(w).hidden && w.app.status === "ended", costEl(w).text);
  }
  w = await ended({ endCard: { message: "m", evidence: {}, kind: "too_short", cost: { total_usd: 0.05 } } });
  show("J6 a cost with only a total: the total alone, no broken parts", costEl(w).text === "This session cost about $0.05.", costEl(w).text);
  w = await ended({ endCard: { message: "m", evidence: {}, kind: "too_short", cost: { ...cost, total_usd: 0.002, voice_chars: 1 } } });
  show("J7 under half a cent reads 'less than $0.01'; one character is singular",
       /^This session cost less than \$0\.01: /.test(costEl(w).text) && /\(1 character\)/.test(costEl(w).text), costEl(w).text);
  w = await ended({ endCard: cards.feedback });
  await w.els.feedback.children.find((c) => c.text === "Start a new conversation").onclick(); await w.settle();
  show("J8 a new conversation hides the previous session's cost line", costEl(w).hidden);

  // K: "you could end here" beside a lost-line hint (contract section 6)
  for (const [suggestEnd, words] of [["agreed", /seems comfortable/], ["turn_limit", /longest this practice runs/]]) {
    w = await page({ transcribe: [502], suggestEnd }); open = w.hold();
    await w.type("First line."); w.app.speaking = 0; await w.say(600);
    const before = w.hint(); await open();
    show(`K  suggest_end "${suggestEnd}" does not overwrite a lost-line hint that is still showing`,
         /say that again/.test(before) && w.hint().startsWith(before) && words.test(w.hint()) && w.app.stickyHint, `hint: "${w.hint()}"`);
  }
  w = await page({ transcribe: [[200, "Held line."], 502], suggestEnd: "agreed" }); open = w.hold();
  await w.type("First line."); w.app.speaking = 0; await w.say(600); w.app.speaking = 0; await w.say(600);
  await open();
  show("K2 two turns suggesting the end while the lost-line hint shows: hint kept, suggestion added once",
       w.turns.length === 2 && /say that again/.test(w.hint()) && w.hint().split("seems comfortable").length === 2, `hint: "${w.hint()}"`);
  await w.type("Third line.");
  show("K3 once the student's next line is typed the lost-line hint goes and the suggestion stands alone",
       /^Margaret seems comfortable/.test(w.hint()) && !w.app.stickyHint, `hint: "${w.hint()}"`);
  w = await page({ suggestEnd: "turn_limit" }); await w.type("First line.");
  show("K4 control: with no lost-line hint showing, the suggestion is shown as before",
       /^That is the longest this practice runs/.test(w.hint()), `hint: "${w.hint()}"`);

  console.log(failed ? `\n${failed} FAILED` : "\nall lines PASS");
  process.exitCode = failed ? 1 : 0;
})();
