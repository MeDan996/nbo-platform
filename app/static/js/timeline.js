/* Timeline of a sitting: says what the mark under the pointer is. The same values are in
   the tables below the chart. */
(function () {
  "use strict";
  var chart = document.querySelector(".tl");
  if (!chart) return;
  var tip = document.createElement("div");
  tip.className = "tl-tip";
  tip.hidden = true;
  document.body.appendChild(tip);

  var lit = null;

  /* The dots are small: take the closest one within a finger's reach. */
  function nearest(event) {
    var row = event.target.closest(".tl-row");
    var best = null, reach = event.pointerType === "touch" ? 18 : 9;
    if (row) row.querySelectorAll(".tl-dot").forEach(function (dot) {
      var box = dot.getBoundingClientRect();
      var far = Math.hypot(box.left + box.width / 2 - event.clientX, box.top + box.height / 2 - event.clientY);
      if (far < reach) { reach = far; best = dot; }
    });
    return best;
  }

  function show(event) {
    var mark = nearest(event) || event.target.closest("[data-tip]");
    if (lit && lit !== mark) lit.classList.remove("on");
    lit = mark;
    if (mark && mark.classList.contains("tl-dot")) mark.classList.add("on");
    tip.hidden = !mark;
    if (!mark) return;
    tip.textContent = mark.dataset.tip;
    var x = Math.min(event.clientX + 12, window.innerWidth - tip.offsetWidth - 8);
    var y = event.clientY - tip.offsetHeight - 12;
    tip.style.left = Math.max(8, x) + "px";
    tip.style.top = (y < 8 ? event.clientY + 16 : y) + "px";
  }
  chart.addEventListener("pointermove", show);
  chart.addEventListener("pointerdown", show); /* a tap on a phone */
  chart.addEventListener("pointerleave", function () { tip.hidden = true; });
  window.addEventListener("scroll", function () { tip.hidden = true; }, { passive: true, capture: true });
})();
