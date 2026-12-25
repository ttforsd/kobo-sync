(function () {
  // Confirmation dialogs come from data-confirm so they can be translated.
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.getAttribute("data-confirm"))) {
        event.preventDefault();
      }
    });
  });

  var lastJson = null;
  var active = new Set(["queued", "scraping", "building"]);
  var hasTaskView = document.querySelector(".task-card");

  function anyActive(books) {
    return books.some(function (b) {
      return active.has(b.status);
    });
  }

  function refresh() {
    fetch("/api/books", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (books) {
        var json = JSON.stringify(books);
        if (lastJson === null) {
          lastJson = json;
        } else if (json !== lastJson) {
          window.location.reload();
          return;
        }
        if (anyActive(books) || hasTaskView) {
          window.setTimeout(refresh, 2000);
        }
      })
      .catch(function () {
        window.setTimeout(refresh, 5000);
      });
  }

  // Only poll while something is actually queued/scraping/building, or while
  // viewing the progress page (so newly queued items appear).
  if (hasTaskView || document.querySelector(".nav-badge")) {
    window.setTimeout(refresh, 1500);
  }
})();
