/* Import review: draw a figure's frame on the page picture.
   A [data-crop] button names the hidden field that takes "page,left,top,right,bottom",
   in thousandths of the page. The new picture is cut out when the form is saved. */
(function () {
  "use strict";
  var target = null, start = null, frame = null;
  var pages = document.querySelectorAll("[data-page]");

  function place(page, event) {
    var box = page.getBoundingClientRect();
    function share(at, from, size) { return Math.round(Math.min(Math.max((at - from) / size, 0), 1) * 1000); }
    return [share(event.clientX, box.left, box.width), share(event.clientY, box.top, box.height)];
  }

  function arm(button) {
    target = button;
    document.querySelectorAll("[data-crop]").forEach(function (b) {
      b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
    pages.forEach(function (page) { page.classList.toggle("is-cropping", !!button); });
    if (button && pages.length) pages[0].scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  document.querySelectorAll("[data-crop]").forEach(function (button) {
    button.addEventListener("click", function () { arm(target === button ? null : button); });
  });

  pages.forEach(function (page) {
    page.addEventListener("pointerdown", function (event) {
      if (!target) return;
      event.preventDefault();
      page.setPointerCapture(event.pointerId);
      start = place(page, event);
      if (frame) frame.remove();
      frame = document.createElement("div");
      frame.className = "crop-frame";
      page.appendChild(frame);
    });
    page.addEventListener("pointermove", function (event) {
      if (!start) return;
      var now = place(page, event);
      frame.style.left = Math.min(start[0], now[0]) / 10 + "%";
      frame.style.top = Math.min(start[1], now[1]) / 10 + "%";
      frame.style.width = Math.abs(start[0] - now[0]) / 10 + "%";
      frame.style.height = Math.abs(start[1] - now[1]) / 10 + "%";
    });
    page.addEventListener("pointerup", function (event) {
      if (!start) return;
      var end = place(page, event), from = start;
      start = null;
      if (Math.abs(from[0] - end[0]) < 10 || Math.abs(from[1] - end[1]) < 10) return; // a click, not a frame
      document.getElementById(target.dataset.crop).value = [
        page.dataset.page, Math.min(from[0], end[0]), Math.min(from[1], end[1]),
        Math.max(from[0], end[0]), Math.max(from[1], end[1])
      ].join(",");
      target.textContent = target.dataset.done;
      arm(null);
    });
    page.addEventListener("pointercancel", function () { start = null; });
  });
})();
