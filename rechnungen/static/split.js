// Distributes one transfer over several invoices (payment_split.html).
// Oldest invoice first, each up to its open amount; what is left over goes on the last chosen invoice (tip).
// An amount typed by hand stays as typed and the others adapt. The button only works when everything adds up.
document.addEventListener('DOMContentLoaded', function () {
  var form = document.getElementById('split');
  if (!form) return;
  var total = form.elements.total, sumBox = document.getElementById('sum'), go = document.getElementById('go');
  var rows = [].slice.call(form.querySelectorAll('tr[data-open]')).map(function (tr) {
    return {tr: tr, cb: tr.querySelector('input[name^=use_]'), amt: tr.querySelector('input[name^=amt_]'), hint: tr.querySelector('.hint'),
            rest: tr.querySelector('input[name^=rest_]'), open: +tr.dataset.open, num: tr.dataset.num, manual: !!tr.querySelector('input[data-manual]')};
  });
  var fixedTotal = total.readOnly, totalAuto = !fixedTotal && !total.value.trim();

  function parse(s) {                       // "1.234,50" or "30" or "30,5" -> cents (null if not a number)
    s = String(s || '').replace(/[€\s]/g, '');
    if (!s) return null;
    s = s.indexOf(',') >= 0 ? s.replace(/\./g, '').replace(',', '.') : s;
    var v = parseFloat(s);
    return isFinite(v) ? Math.round(v * 100) : null;
  }
  function fmt(c) { return (c / 100).toFixed(2).replace('.', ','); }
  function eur(c) { return fmt(c) + ' €'; }
  function norm(s) {
    return s.toLowerCase().replace(/ä/g, 'ae').replace(/ö/g, 'oe').replace(/ü/g, 'ue').replace(/ß/g, 'ss').replace(/[^a-z0-9]/g, '');
  }

  function distribute(skip) {               // skip: the field being cleared right now keeps its (empty) text until it loses focus
    var chosen = rows.filter(function (r) { return r.cb.checked; }).sort(function (a, b) { return a.num < b.num ? -1 : 1; });
    var t = parse(total.value);
    var auto = chosen.filter(function (r) { return !r.manual && r !== skip; });
    var manualSum = chosen.filter(function (r) { return r.manual; }).reduce(function (s, r) { return s + (parse(r.amt.value) || 0); }, 0);
    if (totalAuto || t === null) {          // no total typed yet: every chosen invoice gets its open amount, the total follows
      auto.forEach(function (r) { r.amt.value = fmt(r.open); });
    } else {
      var left = t - manualSum;
      auto.forEach(function (r) { var give = Math.max(Math.min(r.open, left), 0); r.amt.value = give > 0 ? fmt(give) : ''; left -= give; });
      if (left > 0 && auto.length) { var last = auto[auto.length - 1]; last.amt.value = fmt((parse(last.amt.value) || 0) + left); }
    }
    refresh();
  }

  function refresh() {
    var sum = 0, bad = false, n = 0;
    rows.forEach(function (r) {
      var on = r.cb.checked, v = parse(r.amt.value);
      r.amt.disabled = !on; r.tr.classList.toggle('off', !on);
      if (r.rest) { r.rest.disabled = !(on && v !== null && v > 0 && v < r.open); if (r.rest.disabled) r.rest.checked = false; }
      r.hint.textContent = '';
      if (!on) { if (!r.manual) r.amt.value = ''; return; }
      n++;
      if (v === null || v <= 0) { bad = true; r.hint.textContent = 'kein Betrag'; return; }
      sum += v;
      if (v > r.open) r.hint.textContent = '+ ' + eur(v - r.open) + ' mehr (Trinkgeld)';
      else if (v < r.open) r.hint.textContent = 'Rest ' + eur(r.open - v) + ' bleibt offen';
    });
    if (totalAuto && !fixedTotal) total.value = n ? fmt(sum) : '';
    var t = parse(total.value), diff = t === null ? null : t - sum;
    var ok = n > 0 && !bad && diff === 0;
    sumBox.className = 'split-sum ' + (ok ? 'ok' : 'bad');
    sumBox.textContent = n === 0 ? 'Bitte die Rechnungen ankreuzen.' :
      bad ? 'Für eine gewählte Rechnung ist kein Betrag übrig.' :
      t === null ? 'Bitte den Gesamtbetrag eintragen.' :
      diff === 0 ? 'Verteilt: ' + eur(sum) + ' von ' + eur(t) + ' ✓' :
      diff > 0 ? 'Noch ' + eur(diff) + ' zu verteilen (verteilt ' + eur(sum) + ' von ' + eur(t) + ').' :
                 eur(-diff) + ' zu viel verteilt (' + eur(sum) + ' von ' + eur(t) + ').';
    go.disabled = !ok;
  }

  rows.forEach(function (r) {
    r.cb.addEventListener('change', function () { if (!r.cb.checked) r.manual = false; distribute(); });
    r.amt.addEventListener('input', function () { r.manual = r.amt.value.trim() !== ''; distribute(r); });   // the others adapt
    r.amt.addEventListener('blur', function () { if (r.cb.checked && !r.manual) distribute(); });             // emptied: back to the automatic amount
  });
  total.addEventListener('input', function () { totalAuto = false; distribute(); });
  document.getElementById('filter').addEventListener('input', function () {
    var words = this.value.split(/\s+/).map(norm).filter(Boolean);
    rows.forEach(function (r) { r.tr.hidden = !r.cb.checked && !words.every(function (w) { return r.tr.dataset.search.indexOf(w) >= 0; }); });
  });
  form.addEventListener('submit', function (e) { if (go.disabled) e.preventDefault(); });
  if (rows.some(function (r) { return r.cb.checked && !r.manual; })) distribute(); else refresh();
});
