/* The rules of app/static/js/exam-store.js. Run by tests/test_saving.py, or: node <this file> */
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const source = fs.readFileSync(path.join(__dirname, "../app/static/js/exam-store.js"), "utf8");

class Storage {
  constructor(full) { this.map = new Map(); this.full = full; }
  get length() { return this.map.size; }
  key(i) { return [...this.map.keys()][i]; }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { if (this.full) throw new Error("full"); this.map.set(k, String(v)); }
  removeItem(k) { this.map.delete(k); }
}
function load(localStorage, script) {
  const box = { window: {}, localStorage, sessionStorage: new Storage(), document: { currentScript: script }, Date, JSON };
  if (localStorage === undefined) {
    Object.defineProperty(box, "localStorage", { get() { throw new Error("SecurityError"); } });
  }
  vm.runInNewContext(source, box);
  return box.window.NBO_STORE;
}
const NOW = Date.now(), END = NOW + 3600e3;
const item = (p, n, more) => Object.assign(
  { exam_question_id: 1, response: { 5: true }, flagged: false, seconds_spent: 9, p, n, at: NOW, seen: {} }, more);
const plain = (x) => JSON.parse(JSON.stringify(x));

const s = load(new Storage());

/* judge: what the server has, against what was kept. */
assert.equal(s.judge(item("P", 5), { page: null, seq: null }), "unsent");
assert.equal(s.judge(item("P", 5), { page: "P", seq: 4 }), "unsent");
assert.equal(s.judge(item("P", 5), { page: "P", seq: 5 }), "arrived");
assert.equal(s.judge(item("P", 5), { page: "P", seq: 6 }), "arrived");
assert.equal(s.judge(item("P", 5, { seen: { Q: 3 } }), { page: "Q", seq: 3 }), "unsent");
assert.equal(s.judge(item("P", 5, { seen: { Q: 3 } }), { page: "Q", seq: 4 }), "older");
assert.equal(s.judge(item("P", 5, { seen: { Q: 3 } }), { page: "R", seq: 1 }), "older");
assert.equal(s.judge({ p: "P", n: 5 }, { page: "R", seq: 1 }), "older");

/* later: the order known from the numbers counts more than the clock. */
const a = item("P", 5), b = item("N", 1, { seen: { P: 5 }, at: NOW - 9e6 });
assert.equal(s.later(a, b), b);
assert.equal(s.later(b, a), b);
assert.equal(s.later(item("P", 5), a).n, 5);
assert.equal(s.later(item("P", 6), a).n, 6);
const c = item("Q", 1, { at: NOW + 1 });
assert.equal(s.later(a, c), c);

/* collect: only this student's, only this attempt. */
let box = new Storage(), t = load(box);
assert.equal(t.write(7, 1, "P", END, [item("P", 2)]), true);
t.write(8, 1, "X", END, [item("X", 1)]);
t.write(7, 11, "Y", END, [item("Y", 1)]);
t.write(77, 1, "Z", END, [item("Z", 1)]);
box.setItem("nbo-answers:7:1:broken", "{");
let got = t.collect(7, 1, { 1: { page: null, seq: null } });
assert.deepEqual([got.answers[1].p, got.sources.length], ["P", 2]);
assert.deepEqual(plain(t.collect(9, 1, { 1: { page: null } })), { answers: {}, older: {}, seconds: {}, sources: [] });
assert.deepEqual(plain(t.collect(7, 1, { 2: { page: null } }).answers), {}); /* not on the paper */
got = t.collect(7, 1, { 1: { page: "Other", seq: 1 } });
assert.deepEqual([Object.keys(got.answers).length, got.older[1].p, got.seconds[1]], [0, "P", 9]);

/* Time alone never counts as an answer. */
t.write(7, 1, "T", END, [{ exam_question_id: 1, seconds_spent: 50, p: "T", n: 9, at: 0, seen: {} }]);
got = t.collect(7, 1, { 1: { page: null } });
assert.deepEqual([got.answers[1].p, got.seconds[1]], ["P", 50]);

/* drop: not what a tab has written since. */
t.write(7, 1, "P", END, [item("P", 3)]);
t.drop(got.sources);
assert.equal(box.getItem("nbo-answers:7:1:T"), null);
assert.equal(JSON.parse(box.getItem("nbo-answers:7:1:P")).items[0].n, 3);

/* Nothing left to send: no entry. */
t.write(7, 1, "P", END, []);
assert.equal(box.getItem("nbo-answers:7:1:P"), null);

/* sweep: exams of anybody that ended more than a day ago. */
t.write(5, 3, "old", NOW - 25 * 3600e3, [item("old", 1)]);
t.write(5, 4, "new", NOW - 23 * 3600e3, [item("new", 1)]);
box.setItem("nbo-answers:x", "junk");
box.setItem("something-else", "1");
t.sweep();
assert.deepEqual([...box.map.keys()].sort(),
  ["nbo-answers:5:4:new", "nbo-answers:77:1:Z", "nbo-answers:7:11:Y", "nbo-answers:8:1:X", "something-else"].sort());

/* A page about a finished sitting removes what was kept for it. */
load(box, { dataset: { user: "8", finished: "1" } });
assert.equal(box.getItem("nbo-answers:8:1:X"), null);
assert.notEqual(box.getItem("nbo-answers:77:1:Z"), null);

/* Storage that is full, or forbidden. */
const full = load(new Storage(true));
assert.deepEqual([full.works(), full.write(1, 1, "P", END, [item("P", 1)])], [false, false]);
const off = load(undefined);
off.sweep(); off.forget(1, 1); off.drop([{ key: "k", raw: "" }]);
assert.deepEqual([off.works(), off.write(1, 1, "P", END, [item("P", 1)]), off.collect(1, 1, {}).sources.length], [false, false, 0]);
console.log("ok");
