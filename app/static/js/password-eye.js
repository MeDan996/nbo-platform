/* Adds an eye button on the right of every password field, to show what was
   typed. Without this script the fields stay ordinary password fields. */
(function () {
  var label = document.currentScript.getAttribute("data-label");
  var svg = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor"' +
    ' stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
  var icon = svg +
    '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/>' +
    '<path class="eye-slash" d="M4 4l16 16"/></svg>';

  document.querySelectorAll("input[type=password]").forEach(function (input) {
    var box = document.createElement("div");
    box.className = "password-box";
    input.parentNode.insertBefore(box, input);
    box.appendChild(input);

    var button = document.createElement("button");
    button.type = "button";
    button.className = "password-eye";
    button.title = label;
    button.setAttribute("aria-label", label);
    button.setAttribute("aria-pressed", "false");
    button.innerHTML = icon;
    box.appendChild(button);
    // Moving the field drops the browser's autofocus, so give it back.
    if (input.autofocus) input.focus();

    function show(visible) {
      input.type = visible ? "text" : "password";
      button.setAttribute("aria-pressed", String(visible));
    }
    button.addEventListener("click", function () { show(input.type === "password"); });
    // Hide again before sending, so the browser still treats it as a password.
    if (input.form) input.form.addEventListener("submit", function () { show(false); });
  });
})();
