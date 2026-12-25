// Verifier's third page probe. Reuses the stub browser in web_ear_probe.js.
// Run: node tests/web_page_probe3.js     Each line states the wanted behaviour; FAIL = defect.
"use strict";
const fs = require("fs"), path = require("path");
const harness = fs.readFileSync(path.join(__dirname, "web_ear_probe.js"), "utf8").split("let failed = 0;")[0];
const page = new Function("require", "__dirname", harness + "\nreturn page;")(require, __dirname);

let failed = 0;
const show = (name, ok, detail = "") => {
  if (!ok) failed += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (detail === "" ? "" : "  [" + detail + "]"));
};
const count = (w, end) => w.fetched.filter((u) => u.endsWith(end)).length;

(async () => {
  let w = await page(); await w.type("First line.");
  w.els.end.onclick(); w.els.end.onclick(); await w.settle(30);
  show("A  double click on End sends one /end", count(w, "/end") === 1, `/end calls ${count(w, "/end")}`);
  show("A2 no undo control is left after End", w.app.retract === null);

  w = await page(); let open = w.hold();
  await w.type("First line."); await w.type("Typed while busy.");
  show("B  a second submit while a turn is running is not sent", w.turns.length === 1, JSON.stringify(w.turns));
  await open();

  w = await page({ suggestEnd: "turn_limit" }); await w.type("Line at the limit.");
  show("C  at the turn limit the last reply is still spoken",
       w.fetched.filter((u) => u === "/speak").length === 2);

  // D: double click on "Carry on with the practice"; the server answers the second one 409
  w = await page({ doneStatus: "paused_for_support" }); await w.type("First line.");
  const real = w.ctx.fetch; let resumes = 0; const bubbles = [];
  w.ctx.fetch = async (url, o) => {
    if (!url.endsWith("/resume")) return real(url, o);
    resumes += 1;
    return resumes === 1 ? { ok: true, status: 200, json: async () => ({ status: "active" }) }
      : { ok: false, status: 409, statusText: "", json: async () => ({ detail: "Session is active, not paused." }) };
  };
  const append = w.els.transcript.append;
  w.els.transcript.append = (...kids) => { bubbles.push(...kids); append(...kids); };
  w.els.resume.onclick(); w.els.resume.onclick(); await w.settle(30);
  show("D  double click on 'Carry on' shows no error bubble", !bubbles.some((b) => /problem/.test(b.className)),
       `/resume calls ${resumes}`);

  // E: keyboard focus after the control that had it is hidden
  w = await page(); await w.type("First line."); w.focused = null;
  await w.els.end.onclick(); await w.settle();
  show("E  after End the keyboard focus is moved to something visible", w.focused !== null, `focus() calls: ${w.focused}`);
  w = await page({ doneStatus: "paused_for_support" }); w.focused = null; await w.type("First line.");
  show("E2 after a pause the keyboard focus is moved to the pause panel", w.focused !== null, `focus() calls: ${w.focused}`);

  // D2, E3: the other pause button, and focus when the pause closes
  w = await page({ doneStatus: "paused_for_support" }); await w.type("First line.");
  w.els["end-from-support"].onclick(); w.els["end-from-support"].onclick(); w.els.resume.onclick(); await w.settle(30);
  show("D2 double click on 'End here' (then 'Carry on') sends one /end and no /resume",
       count(w, "/end") === 1 && count(w, "/resume") === 0, `/end ${count(w, "/end")}, /resume ${count(w, "/resume")}`);
  w = await page({ doneStatus: "paused_for_support" }); await w.type("First line.");
  show("E2b the pause heading is the thing focused", w.focused === "support-heading", `focus on: ${w.focused}`);
  w.focused = null; w.els.resume.onclick(); await w.settle(30);
  show("E3 after 'Carry on' the focus is on the microphone button, which is enabled",
       w.app.status === "active" && w.focused === "mic" && !w.els.mic.disabled, `focus on: ${w.focused}`);

  // F: the turn limit (contract section 7, R3-1)
  const LIMIT = "That is the end of this practice. Press End and get feedback.";
  const locked = (w) => w.els.mic.disabled && w.els["typed-send"].disabled && w.els["typed-text"].disabled;
  w = await page({ turnsLeft: 0, suggestEnd: "turn_limit" }); w.focused = null; await w.type("Last line.");
  show("F  turns_left 0: microphone, Send and the text box are disabled; End is not", locked(w) && !w.els.end.disabled);
  show("F2 the hint is the contract's sentence, alone", w.hint() === LIMIT, `hint: "${w.hint()}"`);
  show("F3 the focus is on the End button", w.focused === "end", `focus on: ${w.focused}`);
  show("F4 the last reply is still spoken", w.fetched.filter((u) => u === "/speak").length === 2);
  const made = w.recorders.length; await w.run(1000, 0.2); await w.type("One more."); w.els.mic.onclick(); await w.settle();
  show("F5 after the limit: loud sound, a typed line and a microphone press send and record nothing",
       w.turns.length === 1 && w.sent.length === 0 && w.recorders.length === made && !w.app.listening,
       `turns ${w.turns.length}, clips ${w.sent.length}, new recordings ${w.recorders.length - made}`);
  w.els.end.onclick(); await w.settle(30); await w.ctx.startSession(); await w.settle();
  show("F6 a new conversation re-enables everything and clears the hint",
       !w.els.mic.disabled && !w.els["typed-send"].disabled && !w.els["typed-text"].disabled && w.hint() === "" && !w.app.limit);

  w = await page({ transcribe: [[200, "Spoken line."]], turnsLeft: 0 }); open = w.hold();
  await w.type("Last line."); await w.say(600);
  const wasHeld = w.app.held.length; await open();
  // Changed by contract section 8 (D1): a line already heard is no longer dropped at the limit.
  show("F7 a line held when the limit arrives is sent to the server (its distress check), once; new lines stay locked",
       wasHeld === 1 && w.turns.length === 2 && w.turns[1] === "Spoken line." && !w.app.held.length && w.maxInFlight === 1
       && w.hint().startsWith(LIMIT) && w.els.interim.text === "" && locked(w) && w.app.retract === null,
       `turns ${JSON.stringify(w.turns)}, hint: "${w.hint()}"`);

  // The server refuses the calm past-limit line: once with a 409, once with an error line in the stream.
  const refusals = {
    "a 409": { ok: false, status: 409, statusText: "", json: async () => ({ detail: "Turn limit reached" }) },
    "an error line": { ok: true, status: 200, body: { getReader: () => { let sentLine = false; return { read: async () => sentLine
      ? { value: undefined, done: true }
      : (sentLine = true, { value: new TextEncoder().encode(JSON.stringify({ type: "error", status: "active", detail: "Turn limit reached" }) + "\n"), done: false }) }; } } } };
  for (const [how, refusal] of Object.entries(refusals)) {
    w = await page({ transcribe: [[200, "Spoken line."]], turnsLeft: 0 }); open = w.hold();
    await w.type("Last line."); await w.say(600);
    const realHeld = w.ctx.fetch; const asked = []; const made7 = [];
    w.ctx.fetch = async (url, o) => {
      if (url !== "/turn/stream") return realHeld(url, o);
      asked.push(JSON.parse(o.body).text); return refusal;
    };
    const append7 = w.els.transcript.append;
    w.els.transcript.append = (...kids) => { made7.push(...kids); append7(...kids); };
    await open();
    show("F7b the held line refused with " + how + ": its bubble is removed, the hint says it was not sent, no error bubble",
         asked.length === 1 && asked[0] === "Spoken line." && made7.length === 1 && made7[0].removed
         && w.hint().startsWith(LIMIT) && /not sent/.test(w.hint()) && locked(w) && w.focused === "end",
         `asked ${JSON.stringify(asked)}, bubbles ${made7.length}, hint: "${w.hint()}"`);
  }

  w = await page({ turnsLeft: 0 }); open = w.hold();
  await w.type("Last line."); await w.run(600, 0.2);
  const recording = w.app.listening; await open();
  show("F8 a line being recorded when the limit arrives is stopped and not sent",
       recording && !w.app.listening && w.sent.length === 0 && w.turns.length === 1 && locked(w));

  w = await page(); await w.type("First line.");
  const real409 = w.ctx.fetch; const seen = [];
  w.ctx.fetch = async (url, o) => url === "/turn/stream"
    ? { ok: false, status: 409, statusText: "", json: async () => ({ detail: "Turn limit reached" }) } : real409(url, o);
  const append409 = w.els.transcript.append;
  w.els.transcript.append = (...kids) => { seen.push(...kids); append409(...kids); };
  w.focused = null; await w.type("Past the limit.");
  show("F9 a 409 'Turn limit reached': same lock and sentence, no error bubble, focus on End",
       locked(w) && w.hint().startsWith(LIMIT) && !seen.some((b) => /problem/.test(b.className)) && w.focused === "end",
       `hint: "${w.hint()}"`);
  w = await page(); await w.type("First line.");
  const realOther = w.ctx.fetch;
  w.ctx.fetch = async (url, o) => url === "/turn/stream"
    ? { ok: false, status: 409, statusText: "", json: async () => ({ detail: "Session is paused." }) } : realOther(url, o);
  await w.type("Second line.");
  show("F10 control: any other 409 does not lock the page", !w.app.limit && !w.els["typed-text"].disabled);

  for (const [label, turnsLeft] of [["missing (older server)", undefined], ["3", 3]]) {
    w = await page({ turnsLeft, suggestEnd: "turn_limit" }); await w.type("First line.");
    show(`F11 control: turns_left ${label} behaves as before`, !w.app.limit && !w.els.mic.disabled && !w.els["typed-text"].disabled
         && /longest this practice runs/.test(w.hint()), `hint: "${w.hint()}"`);
  }

  w = await page({ turnsLeft: 0, doneStatus: "paused_for_support" }); await w.type("Last line.");
  const onPause = w.focused; w.els.resume.onclick(); await w.settle(30);
  show("F12 a pause on the last turn: focus on the pause heading, then on End after 'Carry on', still locked",
       onPause === "support-heading" && w.focused === "end" && locked(w) && w.hint() === LIMIT, `focus: ${onPause} -> ${w.focused}`);

  console.log(failed ? `\n${failed} FAILED` : "\nall lines PASS");
  process.exitCode = failed ? 1 : 0;
})();
