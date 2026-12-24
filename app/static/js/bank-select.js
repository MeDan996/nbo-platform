/* Question bank: tick questions to open or close them for practice. */
(function () {
  "use strict";
  var form = document.getElementById("practice-form");
  if (!form) return;
  var boxes = Array.prototype.slice.call(document.querySelectorAll('input[name="question"]'));
  var all = document.getElementById("tick-all");
  var count = form.querySelector("[data-count]");
  var buttons = Array.prototype.slice.call(form.querySelectorAll("button"));

  function show() {
    var n = boxes.filter(function (b) { return b.checked; }).length;
    count.textContent = count.dataset.text.replace("{count}", n);
    buttons.forEach(function (b) { b.disabled = !n; });
    all.checked = n > 0 && n === boxes.length;
    all.indeterminate = n > 0 && n < boxes.length;
  }
  all.addEventListener("change", function () {
    boxes.forEach(function (b) { b.checked = all.checked; });
    show();
  });
  boxes.forEach(function (b) { b.addEventListener("change", show); });
  window.addEventListener("pageshow", show); // the browser may put old ticks back
  show();
})();
