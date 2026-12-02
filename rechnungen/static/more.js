// Endless scrolling for the long tables: <div id="more" data-url="/zahlungen?q=x&teil=1" data-next="50" data-table="#rows">
// The server answers "?teil=1&offset=N" with only the table rows and the next offset in the header X-Next-Offset.
// window.initMore() sets it up again after live.js has replaced the table (a new search).
(function () {
  var observer = null, onScroll = null;

  function init() {
    if (observer) { observer.disconnect(); observer = null; }
    if (onScroll) { window.removeEventListener('scroll', onScroll); onScroll = null; }
    var more = document.getElementById('more');
    if (!more) return;
    var tbody = document.querySelector(more.dataset.table + ' tbody') || document.querySelector(more.dataset.table);
    var button = more.querySelector('button'), busy = false;
    function done() { more.hidden = true; }
    function load() {
      if (busy || !more.dataset.next) return;
      busy = true; button.disabled = true; button.textContent = 'Lade …';
      fetch(more.dataset.url + '&offset=' + more.dataset.next, {headers: {'X-Requested-With': 'fetch'}, credentials: 'same-origin'})
        .then(function (r) { if (!r.ok) throw new Error(r.status); var next = r.headers.get('X-Next-Offset') || ''; return r.text().then(function (t) { return [next, t]; }); })
        .then(function (res) {
          tbody.insertAdjacentHTML('beforeend', res[1]);       // after a new search these are detached elements: harmless
          more.dataset.next = res[0];
          busy = false; button.disabled = false; button.textContent = 'Weitere anzeigen';
          if (!res[0]) done(); else setTimeout(check, 50);        // still in view (big screen)? then keep loading
        })
        .catch(function () { busy = false; button.disabled = false; button.textContent = 'Weitere anzeigen (Laden fehlgeschlagen – nochmal versuchen)'; });
    }
    function check() { if (more.isConnected && more.getBoundingClientRect().top < window.innerHeight + 300) load(); }
    button.addEventListener('click', load);
    if (!more.dataset.next) return done();
    if ('IntersectionObserver' in window) {
      observer = new IntersectionObserver(function (entries) { if (entries.some(function (e) { return e.isIntersecting; })) load(); },
                                          {rootMargin: '300px'});
      observer.observe(more);
    } else {
      onScroll = check; window.addEventListener('scroll', onScroll); check();
    }
  }

  window.initMore = init;
  document.addEventListener('DOMContentLoaded', init);
})();
