// Bulk add: sends photos one at a time and appends the returned rows to the preview.
(function () {
  var box = document.getElementById("bulk-photos");
  var form = document.getElementById("bulk-form");
  if (!box || !form) return;
  var input = document.getElementById("bulk-photo-input");
  var start = document.getElementById("bulk-photo-start");
  var progress = document.getElementById("bulk-photo-progress");
  var errors = document.getElementById("bulk-photo-errors");
  var rows = document.getElementById("bulk-rows");
  var save = document.getElementById("bulk-save");
  var count = document.getElementById("bulk-count");
  var queue = [];
  var busy = false;

  function refresh() {
    var picked = rows.querySelectorAll("[data-bulk-pick]:checked").length;
    count.textContent = "(" + picked + ")";
    save.disabled = busy || picked === 0;
    start.disabled = busy || queue.length === 0;
    input.disabled = busy;
  }

  function fill(text, values) {
    return text.replace(/\[(\w+)\]/g, function (_, name) { return values[name]; });
  }

  function report(text) {
    var item = document.createElement("li");
    item.textContent = text;
    errors.appendChild(item);
  }

  async function run() {
    var total = queue.length;
    var done = 0;
    busy = true;
    errors.textContent = "";
    refresh();
    while (queue.length) {
      var file = queue[0];
      progress.textContent = fill(box.dataset.reading, { n: done + 1, total: total });
      var body = new FormData();
      body.append("photo", file);
      try {
        var response = await fetch("/books/bulk/photo", { method: "POST", body: body });
        var text = await response.text();
        if (response.ok) {
          rows.insertAdjacentHTML("beforeend", text);
          form.hidden = false;
        } else if (response.status === 400) {
          report(file.name + ": " + text);
        } else {
          // The model is not available: keep the remaining photos for another try.
          report(response.status === 503 ? text : box.dataset.failed);
          break;
        }
      } catch (error) {
        report(box.dataset.failed);
        break;
      }
      queue.shift();
      done += 1;
      refresh();
    }
    busy = false;
    progress.textContent = fill(box.dataset.done, { n: done, total: total });
    if (!queue.length) input.value = "";
    refresh();
  }

  input.addEventListener("change", function () {
    queue = Array.prototype.slice.call(input.files || []);
    refresh();
  });
  start.addEventListener("click", run);
  form.addEventListener("change", refresh);
  form.addEventListener("submit", function () { save.disabled = true; });
  window.addEventListener("pageshow", refresh);
  refresh();
})();
