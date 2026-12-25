// Verifier's fourth page probe. Reuses the stub browser in web_ear_probe.js.
// Run: node tests/web_page_probe4.js     Each line states the wanted behaviour; FAIL = defect.
"use strict";
const fs = require("fs"), path = require("path");
const harness = fs.readFileSync(path.join(__dirname, "web_ear_probe.js"), "utf8").split("let failed = 0;")[0];
const page = new Function("require", "__dirname", harness + "\nreturn page;")(require, __dirname);

let failed = 0;
const show = (name, ok, detail = "") => {
  if (!ok) failed += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (detail === "" ? "" : "  [" + detail + "]"));
};
const locked = (w) => w.els.mic.disabled && w.els["typed-send"].disabled && w.els["typed-text"].disabled;
const texts = (node) => [node.text || "", ...(node.children || []).flatMap(texts)];

(async () => {
  // Retract at the turn limit: the server gives the turn back (turns_left 1), so should the page.
  let w = await page({ turnsLeft: 0 }); await w.type("Last line.");
  const offered = !!w.app.retract && !w.app.retract.button.hidden;
  if (offered) { w.focused = null; await w.app.retract.button.onclick(); await w.settle(30); }
  show("A  retract at the limit: not offered, or the controls come back so the line can be said again",
       !offered || !locked(w), `offered ${offered}, locked ${locked(w)}, limit ${w.app.limit}, hint "${w.hint()}"`);
  show("A2 retract at the limit: focus is not put on a disabled control",
       !offered || !(w.els[w.focused] && w.els[w.focused].disabled), `focus on: ${w.focused}`);

  // Speech during the last allowed turn: the server checks past-limit lines for distress.
  w = await page({ transcribe: [[200, "i want to die"]], turnsLeft: 0 });
  let open = w.hold(); await w.type("Last line."); await w.say(600);
  const held = w.app.held.length; await open();
  show("B  a distress line held during the last turn still reaches the server's distress check",
       held === 1 && w.turns.includes("i want to die"), `held ${held}, sent ${JSON.stringify(w.turns)}, hint "${w.hint()}"`);

  // Hands-free checkbox and Enter at the limit
  w = await page({ turnsLeft: 0 }); await w.type("Last line.");
  const made = w.recorders.length;
  w.els.handsfree.checked = false; await w.run(300, 0.2); w.els.handsfree.checked = true; await w.run(600, 0.2);
  show("C  ticking hands-free again at the limit records nothing",
       w.recorders.length === made && !w.app.listening && locked(w));
  await w.type("Enter at the limit.");
  show("C2 a submit at the limit sends nothing", w.turns.length === 1);

  w = await page({ turnsLeft: 0 }); await w.type("Last line.");
  await w.els.end.onclick(); await w.settle(30); w.focused = null;
  await w.ctx.startSession(); await w.settle();
  show("D  after 'Start a new conversation' the focus is on the enabled microphone",
       w.focused === "mic" && !w.els.mic.disabled, `focus on: ${w.focused}`);

  // Every written point dropped by the word limit, with a threat on record
  const none = { went_well: [], to_improve: [] };
  w = await page({ endCard: { kind: "feedback", message: "Here is how that conversation went.", student_turns: 4,
    confidence: "fair", dropped_points: 6,
    feedback: { summary: "S.", communication: none, consent: none, dignity: none, one_thing_to_try: "T." },
    evidence: { communication: { positives: {}, negatives: {} },
                consent: { positives: {}, negatives: { threatened: [1] } },
                dignity: { positives: {}, negatives: {} } } } });
  await w.type("First line."); await w.els.end.onclick(); await w.settle(30);
  const shown = texts(w.els.feedback).join(" | ");
  show("E  when every point was dropped the card does not say 'Nothing stood out' over a recorded threat",
       !/Nothing stood out/.test(shown) || /threatened/.test(shown), `dropped 6, threat shown ${/threatened/.test(shown)}`);

  // Cost line: the parts and the total
  const line = w.ctx.costLine({ total_usd: 0.0012, claude_usd: 0.0004, listen_usd: 0.0004, voice_usd: 0.0004,
                                listen_provider: "deepgram", voice_provider: "deepgram" });
  show("F  a tiny session does not list every part as $0.000 under a non-zero total",
       !/\$0\.000.*\$0\.000.*\$0\.000/.test(line), line);
  const big = w.ctx.costLine({ total_usd: 0.0729, claude_usd: 0.0212, listen_usd: 0.0031, voice_usd: 0.0486,
                               listen_provider: "deepgram", voice_provider: "deepgram" });
  show("F2 a normal session: parts at 3 places add up to the total within rounding", /about \$0\.07/.test(big)
       && /0\.021.*0\.003.*0\.049/.test(big), big);

  console.log(failed ? `\n${failed} FAILED` : "\nall lines PASS");
  process.exitCode = failed ? 1 : 0;
})();
