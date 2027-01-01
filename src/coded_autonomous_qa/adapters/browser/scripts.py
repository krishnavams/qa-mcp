# ruff: noqa: E501  (embedded JavaScript)
"""JavaScript run inside the page by the direct engines (identical for Playwright and Selenium)."""

# Shared helpers: visibility, text, and the app-rendered error text that belongs to one field.
# Most real applications validate in JavaScript or on the server and render the message next to the field
# (a sibling <span class="error">, an aria-describedby/aria-errormessage element, an .invalid-feedback block)
# instead of using the browser's constraint API. ``fieldErrors`` finds that text without picking up the
# errors of neighbouring fields: a container is searched only while it holds this field alone (or one radio group).
_HELPERS = r"""
  const vis = (el) => { if (!el) return false; const s = getComputedStyle(el); const r = el.getBoundingClientRect();
    return s.visibility !== 'hidden' && s.display !== 'none' && (r.width > 0 || r.height > 0); };
  const txt = (el) => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const ERR_SEL = '.error, .errors, .field-error, .error-message, .error-text, .invalid-feedback, .form-error, .text-danger, .help-block.error, .mat-error, .ant-form-item-explain-error, [class*="error"], [role=alert]';
  const FIELD_SEL = 'input:not([type=hidden]):not([type=submit]):not([type=button]), select, textarea';
  const isErr = (e) => e.matches(ERR_SEL) || e.getAttribute('aria-live') === 'assertive';
  const refs = (el, attr) => (el.getAttribute(attr) || '').split(/\s+/).filter(Boolean).map(id => document.getElementById(id)).filter(Boolean);
  const fieldErrors = (el) => {
    const out = [];
    for (const t of refs(el, 'aria-errormessage')) if (vis(t) && txt(t)) out.push(txt(t));
    for (const t of refs(el, 'aria-describedby')) if (vis(t) && txt(t) && isErr(t)) out.push(txt(t));
    // siblings up to the next field or label — of the field itself and of a <label> wrapping it (checkboxes)
    const wrap = el.closest('label');
    for (const start of wrap ? [el, wrap] : [el]) {
      let sib = start.nextElementSibling, n = 0;
      while (sib && n < 5 && !sib.matches('input, select, textarea, label') && !sib.querySelector(FIELD_SEL)) {
        if (vis(sib) && txt(sib) && isErr(sib)) out.push(txt(sib));
        sib = sib.nextElementSibling; n++; }
    }
    let box = el.parentElement;  // containers that hold only this field (or its radio group)
    for (let i = 0; i < 3 && box && box !== document.body; i++, box = box.parentElement) {
      const others = Array.from(box.querySelectorAll(FIELD_SEL)).filter(x => x !== el && !(el.type === 'radio' && x.name === el.name));
      if (others.length) break;
      for (const e of box.querySelectorAll(ERR_SEL)) if (vis(e) && txt(e) && !e.querySelector(FIELD_SEL)) out.push(txt(e));
    }
    return Array.from(new Set(out)).slice(0, 5);
  };
"""

# Returns a ScreenObservation-shaped object from the live DOM.
OBSERVE_JS = (
    r"""
(() => {"""
    + _HELPERS
    + r"""
  const sel = (el) => el.id ? '#' + CSS.escape(el.id) : (el.name ? `[name="${el.name.replace(/"/g, '\\"')}"]` : null);
  const labelOf = (el) => {
    if (el.labels && el.labels.length) return txt(el.labels[0]).replace(/\s*\*\s*$/, '');
    const al = el.getAttribute('aria-label'); if (al) return al;
    const lb = el.getAttribute('aria-labelledby'); if (lb) { const t = document.getElementById(lb); if (t) return txt(t); }
    return null; };
  const marker = (el) => !!(el.labels && el.labels.length && /\*|required/i.test(txt(el.labels[0])));
  // Help text the page shows for a field ("8-20 characters", "Format: ABCDE1234F"): a source of business rules.
  const hintOf = (el) => refs(el, 'aria-describedby').filter(t => !isErr(t)).map(txt).filter(Boolean).join(' ').slice(0, 300) || null;
  const groupLabel = (el) => { const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend');
    return lg ? txt(lg).replace(/\s*\*\s*$/, '') : null; };
  const named = (el, ...inner) => { const al = el.getAttribute('aria-label'); if (al) return al.slice(0, 200);
    const by = refs(el, 'aria-labelledby').map(txt).filter(Boolean).join(' '); if (by) return by.slice(0, 200);
    for (const s of inner) { const t = txt(el.querySelector(s)); if (t) return t.replace(/\s*\*\s*$/, '').slice(0, 200); }
    return (el.getAttribute('name') || el.id || '').slice(0, 200) || null; };
  const formOf = (el) => { const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend');
    if (lg && txt(lg)) return txt(lg).replace(/\s*\*\s*$/, '').slice(0, 200);
    const f = el.closest('form, [role=form]'); if (f) return named(f, 'h1, h2, h3, h4');
    // forms built from plain containers: the nearest labelled group, or one introduced by its own sub-heading
    for (let b = el.parentElement, i = 0; b && i < 5 && !b.matches('body, main'); i++, b = b.parentElement) {
      if (b.matches('[role=group], [role=region], section') && (b.getAttribute('aria-label') || b.getAttribute('aria-labelledby'))) return named(b);
      const h = b.querySelector(':scope > h2, :scope > h3, :scope > h4, :scope > h5, :scope > h6');
      if (h && txt(h)) return txt(h).slice(0, 200); }
    return null; };
  const regionOf = (el) => { const r = el.closest('header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]');
    if (!r || r.closest('main, article, form, dialog')) return null;
    const t = r.getAttribute('role') || r.tagName.toLowerCase();
    return t === 'banner' || t === 'header' ? 'header' : t === 'contentinfo' || t === 'footer' ? 'footer' : 'nav'; };
  const fields = []; const seen = new Set(); const radios = new Map();
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const type = (el.tagName === 'SELECT') ? 'select' : (el.tagName === 'TEXTAREA' ? 'textarea' : (el.type || 'text'));
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
    const num = (v) => (v === '' || v === null || isNaN(Number(v))) ? null : Number(v);
    const native = (el.validationMessage && el.getAttribute('aria-invalid') === 'true') ? [el.validationMessage] : [];
    if (type === 'radio' && el.name) {  // one field per radio group, its options are the choices' labels
      let g = radios.get(el.name);
      if (!g) {
        g = { name: el.name, label: groupLabel(el), type: 'radio', required: false,
          required_marker: !!(el.closest('fieldset') && /\*|required/i.test(txt(el.closest('fieldset').querySelector('legend')))),
          min_length: null, max_length: null, min: null, max: null, pattern: null, options: [], placeholder: null,
          default_value: null, enabled: false, visible: false, selector: sel({ name: el.name }), hint: hintOf(el), validation_messages: [], form: formOf(el), region: regionOf(el) };
        radios.set(el.name, g); fields.push(g); }
      const choice = (el.labels && el.labels.length ? txt(el.labels[0]) : '') || el.value;
      if (choice) g.options.push(choice);
      if (el.checked) g.default_value = choice;
      g.required = g.required || el.required || el.getAttribute('aria-required') === 'true';
      g.enabled = g.enabled || !el.disabled; g.visible = g.visible || vis(el);
      for (const m of [...native, ...fieldErrors(el)]) if (!g.validation_messages.includes(m)) g.validation_messages.push(m);
      continue;
    }
    const name = el.name || el.id || labelOf(el) || el.placeholder; if (!name) continue;
    const key = name + '|' + type; if (seen.has(key)) continue; seen.add(key);
    const ml = el.maxLength; const mn = el.minLength;
    fields.push({ name, label: labelOf(el), type, required: el.required || el.getAttribute('aria-required') === 'true',
      required_marker: marker(el), min_length: (mn && mn > 0) ? mn : null, max_length: (ml && ml > 0 && ml < 524288) ? ml : null,
      min: num(el.getAttribute('min')), max: num(el.getAttribute('max')), pattern: el.getAttribute('pattern'),
      options: el.tagName === 'SELECT' ? Array.from(el.options).map(o => txt(o)).filter(Boolean) : [],
      placeholder: el.placeholder || null, enabled: !el.disabled, visible: vis(el), selector: sel(el), hint: hintOf(el),
      validation_messages: Array.from(new Set([...native, ...fieldErrors(el)])), form: formOf(el), region: regionOf(el) });
  }
  const controls = [];
  for (const el of document.querySelectorAll('button, a[href], input[type=submit], input[type=button], [role=button], [role=link], [role=tab], [role=menuitem]')) {
    if (!vis(el)) continue;
    const label = txt(el) || el.value || el.getAttribute('aria-label'); if (!label) continue;
    const role = el.getAttribute('role');
    const kind = role === 'tab' ? 'tab' : role === 'menuitem' ? 'menu_item' : (el.tagName === 'A' || role === 'link') ? 'link' : 'button';
    controls.push({ label: label.slice(0, 300), kind, href: el.tagName === 'A' ? el.getAttribute('href') : null,
      selector: el.id ? '#' + CSS.escape(el.id) : null, enabled: !el.disabled, form: kind === 'button' ? formOf(el) : null, region: regionOf(el) });
  }
  const messages = Array.from(document.querySelectorAll('[role=alert], [aria-live], .error, .error-message, .field-error, .invalid-feedback, .alert, .message, .toast'))
    .filter(vis).map(txt).filter(Boolean).slice(0, 30);
  const byId = (el) => el.id ? '#' + CSS.escape(el.id) : null;
  const tables = Array.from(document.querySelectorAll('table, [role=table], [role=grid]')).filter(vis).slice(0, 20)
    .map((el, i) => { const columns = Array.from(el.querySelectorAll('th, [role=columnheader]')).map(txt).filter(Boolean).slice(0, 30);
      return { el, columns, name: named(el, 'caption') || columns.join(', ').slice(0, 200) || `Table ${i + 1}` }; })
    .filter(t => t.columns.length || t.el.querySelector('caption')).map(t => ({ name: t.name, columns: t.columns, selector: byId(t.el) }));
  // dialogs are listed even while closed: they are part of the page
  const dialogs = Array.from(document.querySelectorAll('dialog, [role=dialog], [role=alertdialog]')).slice(0, 20)
    .map(el => ({ title: named(el, 'h1, h2, h3, h4, [class*="title"]'), selector: byId(el) })).filter(d => d.title);
  return { tables, dialogs, url: location.href, title: document.title, headings: Array.from(document.querySelectorAll('h1,h2,h3')).map(txt).filter(Boolean).slice(0, 20),
    fields, controls, messages: Array.from(new Set(messages)), visible_text_excerpt: txt(document.body).slice(0, 8000) };
})()
"""
)

# Takes an element, returns its validation/visibility state, including app-rendered error text for the field.
FIELD_STATE_JS = (
    r"""
(el) => {"""
    + _HELPERS
    + r"""
  const s = getComputedStyle(el); const r = el.getBoundingClientRect();
  return { tag: el.tagName.toLowerCase(), value: ('value' in el) ? String(el.value) : null,
    checked: ('checked' in el) ? !!el.checked : null,
    valid: el.validity ? el.validity.valid : null, value_missing: el.validity ? el.validity.valueMissing : null,
    validation_message: el.validationMessage || '', aria_invalid: el.getAttribute('aria-invalid'),
    error_text: fieldErrors(el),
    required: !!el.required || el.getAttribute('aria-required') === 'true', disabled: !!el.disabled,
    visible: s.visibility !== 'hidden' && s.display !== 'none' && (r.width > 0 || r.height > 0) };
}
"""
)

# The outcome of a form submission as the user sees it: every visible field's rejection signals, page-level
# alerts and banners, headings and URL. Judged in Python (BrowserAdapter._evaluate_submission).
SUBMISSION_STATE_JS = (
    r"""
(() => {"""
    + _HELPERS
    + r"""
  const fields = [];
  for (const el of document.querySelectorAll(FIELD_SEL)) {
    if (!vis(el) && el.type !== 'radio' && el.type !== 'checkbox') continue;
    const errors = fieldErrors(el);
    const label = (el.labels && el.labels.length) ? txt(el.labels[0]).replace(/\s*\*\s*$/, '') : (el.getAttribute('aria-label') || null);
    fields.push({ name: el.name || el.id || label || '', label, invalid: el.validity ? !el.validity.valid : false,
      validation_message: el.validationMessage || '', aria_invalid: el.getAttribute('aria-invalid') === 'true', errors });
  }
  const alerts = Array.from(document.querySelectorAll('[role=alert], [role=status], [aria-live], .alert, .toast, .notification, .banner, .message, .error-summary'))
    .filter(e => vis(e) && !e.querySelector(FIELD_SEL)).map(txt).filter(Boolean);
  return { url: location.href, title: document.title, fields, alerts: Array.from(new Set(alerts)).slice(0, 20),
    headings: Array.from(document.querySelectorAll('h1,h2,h3')).filter(vis).map(txt).filter(Boolean).slice(0, 10),
    text: txt(document.body).slice(0, 4000) };
})()
"""
)

BODY_TEXT_JS = "(() => (document.body ? document.body.innerText : '') )()"
