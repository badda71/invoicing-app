// Live search: a <form data-live> with a search field. While typing, the page asks the server for itself with the new
// search text and swaps the parts marked data-live-region="name" (table, "more" button, tabs ...) - no click on "Suchen" needed.
// The field itself is never replaced, so focus and cursor stay where they are.
document.addEventListener('DOMContentLoaded', function () {
  var form = document.querySelector('form[data-live]');
  if (!form) return;
  var field = form.querySelector('input[name=q]'), timer = null, running = null, seq = 0;

  function target() {
    var params = new URLSearchParams(new FormData(form));
    params.delete('csrf');
    if (!params.get('q')) params.delete('q');
    var qs = params.toString();
    return location.pathname + (qs ? '?' + qs : '');
  }

  function run() {
    clearTimeout(timer);
    if (running) running.abort();
    var url = target(), mine = ++seq;
    running = window.AbortController ? new AbortController() : {abort: function () {}};
    document.body.classList.add('searching');
    fetch(url, {headers: {'X-Requested-With': 'fetch'}, credentials: 'same-origin', signal: running.signal})
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (html) {
        if (mine !== seq) return;                                   // an even newer search is on its way
        var doc = new DOMParser().parseFromString(html, 'text/html');
        document.querySelectorAll('[data-live-region]').forEach(function (cur) {
          var fresh = doc.querySelector('[data-live-region="' + cur.dataset.liveRegion + '"]');
          if (fresh) cur.replaceWith(document.adoptNode(fresh));
        });
        history.replaceState(null, '', url);                       // reload / back keeps the search
        if (window.initMore) window.initMore();
        document.body.classList.remove('searching');
      })
      .catch(function (e) { if (e && e.name === 'AbortError') return; document.body.classList.remove('searching'); });
  }

  field.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(run, 250); });
  form.addEventListener('submit', function (e) { e.preventDefault(); run(); });   // Enter: search right away, no page reload
});
