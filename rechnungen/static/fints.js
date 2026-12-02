// Bankabruf: Hinweis „Verbindung zur Bank …“ während einer langen Anfrage, und die Bankensuche beim Einrichten.
(function () {
  var busy = document.getElementById('fints-busy');
  document.querySelectorAll('form.busy-form').forEach(function (f) {
    f.addEventListener('submit', function () {
      if (busy) busy.hidden = false;
      var b = f.querySelector('button:not(.secondary)');
      if (b) setTimeout(function () { b.disabled = true; }, 0);       // erst nach dem Absenden, damit nichts verloren geht
    });
  });
  // wer zurück-navigiert, soll keinen hängenden Hinweis sehen
  window.addEventListener('pageshow', function (e) {
    if (e.persisted && busy) { busy.hidden = true; document.querySelectorAll('form.busy-form button').forEach(function (b) { b.disabled = false; }); }
  });

  var q = document.getElementById('fsearch');
  if (!q) return;
  var res = document.getElementById('fres'), st = document.getElementById('fstat'),
      nm = document.getElementById('fname'), blz = document.getElementById('fblz'), url = document.getElementById('furl'),
      tip = st.textContent, timer = 0, seq = 0, auto = '';
  function say(t) { st.textContent = t; }
  function fill(r, msg) {
    if (!nm.value || nm.value === auto) { nm.value = r.name; auto = r.name; }
    blz.value = r.blz; url.value = r.url; res.hidden = true; res.innerHTML = '';
    say(msg || ('Gefunden: ' + r.name + ' (Bankleitzahl ' + r.blz + '). Die Adresse wurde eingetragen.'));
  }
  function show(rows) {
    res.innerHTML = '';
    rows.forEach(function (r) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'secondary';
      b.textContent = r.name + (r.city ? ', ' + r.city : '') + ' · ' + r.blz;
      b.addEventListener('click', function () { fill(r); });
      res.appendChild(b);
    });
    res.hidden = !rows.length;
  }
  function search() {
    var v = q.value.trim(), my = ++seq;
    if (v.length < 2) { res.hidden = true; say(tip); return; }
    fetch(q.dataset.url + '?q=' + encodeURIComponent(v), { headers: { Accept: 'application/json' } })
      .then(function (r) { if (!r.ok) throw 0; return r.json(); })
      .then(function (d) {
        if (my !== seq) return;
        var rows = d.rows || [];
        if (!rows.length) { show([]); say('Keine Bank gefunden. Prüfen Sie die Schreibweise oder tragen Sie Bankleitzahl und Adresse selbst ein.'); return; }
        if (d.exact && rows.length === 1) { fill(rows[0]); return; }
        show(rows); say('Wählen Sie Ihre Bank aus der Liste. Mit Ihrer IBAN wird die Bankleitzahl genau gefunden.');
      })
      .catch(function () { if (my === seq) say('Die Suche ist gerade nicht verfügbar. Tragen Sie Bankleitzahl und Adresse selbst ein.'); });
  }
  q.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(search, 250); });
  q.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); clearTimeout(timer); search(); } });
})();
