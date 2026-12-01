// Combobox: a text field with a <datalist>; the id of the chosen entry goes into a hidden field.
//   <input type="text" data-combo="customer" list="customer-list">   <input type="hidden" id="customer" name="customer">
//   <datalist id="customer-list"><option value="Kunz, Ute (Selb)" data-id="3"></datalist>
// The text must match an entry; otherwise the field reports "Bitte aus der Liste auswählen".
var Combo = (function () {
  function parts(input) {
    return {list: document.getElementById(input.getAttribute('list')), hidden: document.getElementById(input.dataset.combo)};
  }
  function find(list, text) {
    text = text.trim().toLowerCase();
    for (var i = 0; i < list.options.length; i++) if (list.options[i].value.toLowerCase() === text) return list.options[i];
    return null;
  }
  function sync(input) {
    var p = parts(input), o = find(p.list, input.value), id = o ? o.dataset.id : '';
    var changed = p.hidden.value !== id;
    p.hidden.value = id;
    input.setCustomValidity(input.value.trim() && !id ? 'Bitte aus der Liste auswählen.' : '');
    if (changed) p.hidden.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function init(input) {
    var p = parts(input), id = p.hidden.value;
    if (id && !input.value) {                         // the server sent an id (edit form, "?customer=3", after an error)
      for (var i = 0; i < p.list.options.length; i++) if (p.list.options[i].dataset.id === id) input.value = p.list.options[i].value;
    }
    input.addEventListener('input', function () { sync(input); });
    input.addEventListener('change', function () { sync(input); });
    sync(input);
  }
  // fill the combobox with the entry that has this id; false if there is no such entry
  function set(name, id) {
    var input = document.querySelector('input[data-combo="' + name + '"]');
    if (!input) return false;
    var p = parts(input);
    for (var i = 0; i < p.list.options.length; i++) {
      if (p.list.options[i].dataset.id === String(id)) { input.value = p.list.options[i].value; sync(input); return true; }
    }
    return false;
  }
  document.addEventListener('DOMContentLoaded', function () {
    Array.prototype.forEach.call(document.querySelectorAll('input[data-combo]'), init);
  });
  return {set: set};
})();
