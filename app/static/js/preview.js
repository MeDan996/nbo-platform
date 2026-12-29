/*
 * The exam page without a sitting, for people who prepare the exam (creative/exam_preview.html).
 *
 * The player (exam.js) runs as it is and knows nothing of this. Here are the two places through
 * which it could send or keep something: requests, and answers stored on the device. This file is
 * loaded after exam-store.js and before the player, and only in a preview.
 */
(function () {
  "use strict";

  var root = document.getElementById("exam-root");
  var allowed = JSON.parse(document.getElementById("exam-data").textContent).paper;
  var full = parseInt(root.dataset.remaining, 10);
  var endsAt = performance.now() + full * 1000;
  var submissions = 0;

  window.NBO_STORE = {
    name: function () { return ""; },
    collect: function () { return { answers: {}, older: {}, seconds: {}, sources: [] }; },
    write: function () { return true; },
    works: function () { return true; },
    drop: function () {}, forget: function () {}, sweep: function () {}
  };

  function answer(data) {
    return Promise.resolve(new Response(JSON.stringify(data), {
      status: 200, headers: { "Content-Type": "application/json" }
    }));
  }

  var realFetch = window.fetch;
  window.fetch = function (url, options) {
    if (url === allowed) return realFetch.call(window, url, options);

    if (/\/submit$/.test(url)) {
      /* As if there were time left: the player goes back to the questions. The clock starts again. */
      endsAt = performance.now() + full * 1000;
      var texts = {};
      texts[document.documentElement.lang] = root.dataset.previewSubmitted;
      return answer({
        seconds_remaining: full,
        notices: [{ id: "preview" + (++submissions), texts: texts }]
      });
    }
    if (/\/sync$/.test(url)) {
      var sent = JSON.parse(options.body).answers;
      return answer({
        saved: sent.map(function (item) { return item.exam_question_id; }), refused: [],
        seconds_remaining: Math.max(0, Math.ceil((endsAt - performance.now()) / 1000))
      });
    }
    return Promise.reject(new Error("preview: nothing is sent"));
  };
})();
