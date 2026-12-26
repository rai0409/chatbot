// Exercise the actual UI receiver, renderer, finish and history request with a DOM double.
"use strict";
const fs = require("node:fs");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const render = require("../../webapi/static/js/render.js");
const html = fs.readFileSync("webapi/static/chat.html", "utf8");
function section(start, end) {
  const a = html.indexOf("  function " + start + "(");
  const b = html.indexOf("  function " + end + "(", a);
  assert(a >= 0 && b > a);
  return html.slice(a, b);
}
const code = new vm.Script(section("validContext", "invalidate")
  + section("saveTurn", "fmtTime") + section("setKind", "setBusy"));
const input = JSON.parse(fs.readFileSync(0, "utf8"));

async function receive(test, sizes) {
  const bytes = Buffer.from(test.wire, "base64"), turn = {}, errors = [], saved = [];
  const head = {innerHTML: "loading"}, answer = {textContent: ""}, citationsEl = {};
  const card = {
    querySelector(selector) { return {".card-head": head, ".a": answer}[selector]; },
    appendChild(e) { errors.push(e.textContent); }
  };
  let actions = 0, offset = 0, index = 0, citations;
  const reader = {
    async read() {
      if (offset >= bytes.length) {
        if (test.stop === "local") sandbox.controller.abort();
        if (test.stop) throw new DOMException("closed", test.stop === "broken" ? "NetworkError" : "AbortError");
        return {done: true};
      }
      const start = offset;
      offset += sizes[index++ % sizes.length];
      return {done: false, value: bytes.subarray(start, offset)};
    }
  };
  const sandbox = {
    ...render, TextDecoder, AbortController, DOMException, window: {AbortController},
    generation: 0, citationsEl, document: {createElement: () => ({})},
    scrollDown() {}, loadHistory() {}, attachActions() { actions++; },
    renderCitations(rows) { citations = rows; },
    async fetch(url, options) {
      if (url === "/chat/stream") return {ok: true, body: {getReader: () => reader}};
      saved.push({url, data: JSON.parse(options.body)});
      return {ok: true};
    }
  };
  code.runInNewContext(sandbox);
  await sandbox.streamChat({generation: 0}, turn, card);
  if (test.complete) {
    assert.equal(errors.length, 0);
    assert.equal(saved.length, 1);
    assert.equal(saved[0].url, "/chat/threads");
    assert(saved[0].data.answer_text === test.complete.answer_text);
    assert.deepEqual(saved[0].data.source_docs, test.complete.citations.map(c => c.source_doc));
    assert.equal(JSON.stringify(citations), JSON.stringify(test.complete.citations));
    assert.equal(actions, 1);
    assert(answer.innerHTML === render.renderAnswerHtml(test.complete.answer_text, {"1": "2"}));
  } else {
    assert.equal(errors.length, 1);
    assert.equal(errors[0].includes("停止"), test.stop === "local");
    assert.equal(saved.length, 0);
    assert.equal(actions, 0);
    assert(!turn._citations && !citations && !citationsEl.textContent);
    assert(!head.innerHTML && !answer.textContent && !answer.innerHTML);
  }
}

(async () => {
  for (const test of input) {
    for (const sizes of [[1], [4096], [3, 2, 173, 41, 4095, 7]]) await receive(test, sizes);
  }
  process.stdout.write(String(input.length * 3));
})().catch(err => { console.error(err.stack); process.exitCode = 1; });
