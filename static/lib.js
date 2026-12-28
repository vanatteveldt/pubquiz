// h('p', {class: 'x', onclick: fn}, 'text', node): text is always text, never markup
export function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k in el && k !== 'list') el[k] = v;
    else el.setAttribute(k === 'class' ? 'class' : k, v);
  }
  el.append(...kids.flat().filter(k => k !== null && k !== undefined && k !== false));
  return el;
}
export const $ = id => document.getElementById(id);

// The server checks input in English; this says the same in Dutch, e.g. "Vraag 2, Antwoord: mag niet leeg zijn"
const FIELDS = {question: 'Vraag', answer: 'Antwoord', note: 'Weetje', options: 'Keuzes', image_base64: 'Afbeelding',
  spotify: 'Spotify-nummer', spotify_start: 'Afspelen vanaf', spotify_end: 'Afspelen tot', round: 'Ronde',
  title: 'Titel', description: 'Omschrijving', name: 'Naam', key: 'Sleutel', questions: 'Vragen', ids: 'Volgorde'};
function invalid(e) {
  const where = e.loc.slice(1).map((k, i, all) => typeof k === 'number' ? (all[i - 1] === 'questions' ? `${k + 1}` : '') : FIELDS[k] || k)
    .filter(Boolean).join(' ').replace(/^Vragen (\d+)/, 'Vraag $1,'), c = e.ctx || {};
  const what = {
    string_too_short: 'mag niet leeg zijn', missing: 'ontbreekt', too_short: 'minstens één nodig',
    string_too_long: `is te lang, hoogstens ${c.max_length} tekens`, too_long: `te veel, hoogstens ${c.max_length}`,
    greater_than_equal: `moet minstens ${c.ge} zijn`, less_than_equal: `mag hoogstens ${c.le} zijn`,
    int_parsing: 'moet een getal zijn', value_error: e.msg.replace(/^Value error, /, ''),
  }[e.type] || e.msg;
  return where ? `${where}: ${what}` : what;
}

export async function api(method, url, body, headers = {}) {
  const res = await fetch(url, {
    method,
    headers: body === undefined ? headers : {'Content-Type': 'application/json', ...headers},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 204) return null;
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = {detail: text}; }
  if (!res.ok) {
    const d = data.detail;
    const err = new Error(Array.isArray(d) ? d.map(invalid).join('; ') : d || `Fout ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return data;
}

export function say(el, text, bad = false) {
  el.textContent = text;
  el.className = bad ? 'msg bad' : 'msg';
}

export function readImage(file) {
  if (!file) return Promise.resolve(null);
  if (file.size > 5e6) return Promise.reject(new Error('De afbeelding is groter dan 5 MB'));
  return new Promise((ok, no) => {
    const r = new FileReader();
    r.onload = () => ok(r.result);
    r.onerror = () => no(new Error('De afbeelding kon niet worden gelezen'));
    r.readAsDataURL(file);
  });
}
export const lines = s => s.split('\n').map(x => x.trim()).filter(Boolean);

// "1:23" or "83" becomes 83 seconds; anything else is an error
export function seconds(text) {
  const t = (text || '').trim(), m = t.match(/^(?:(\d+):)?(\d+)$/);
  if (!t) return 0;
  if (!m || (m[1] && +m[2] > 59)) throw new Error(`Schrijf de tijd als minuten:seconden, zoals 1:05, niet "${t}"`);
  return (+m[1] || 0) * 60 + +m[2];
}
export const clock = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
// "from 0:45 to 1:05", "from 0:45", "to 1:05" or "whole song"
export const clip = q => [q.spotify_start && 'vanaf ' + clock(q.spotify_start), q.spotify_end && 'tot ' + clock(q.spotify_end)].filter(Boolean).join(' ') || 'hele nummer';

// Blocks split by blank lines: question lines, "- option" lines, "A: answer", "Note: fact",
// "Spotify: link [from[-to]]", e.g. "Spotify: https://open.spotify.com/track/… 0:45-1:05"
export function parseBulk(text) {
  return text.replace(/\r/g, '').split(/\n\s*\n/).filter(b => b.trim()).map((block, i) => {
    const q = {question: [], answer: '', options: [], note: '', spotify: '', spotify_start: 0, spotify_end: 0};
    for (const line of lines(block)) {
      let m;
      if ((m = line.match(/^(?:A|Answer|Antwoord):\s*(.+)/i))) q.answer = m[1];
      else if ((m = line.match(/^(?:Note|Weetje):\s*(.+)/i))) q.note = m[1];
      else if ((m = line.match(/^(?:Spotify|Music|Muziek):\s*(\S+)\s*([\d:]*)\s*(?:-\s*([\d:]+))?$/i))) [q.spotify, q.spotify_start, q.spotify_end] = [m[1], seconds(m[2]), seconds(m[3])];
      else if ((m = line.match(/^[-*•]\s+(.+)/))) q.options.push(m[1]);
      else q.question.push(line.replace(/^(?:Q|V):\s*/i, ''));
    }
    q.question = q.question.join('\n');
    if (!q.question) throw new Error(`Vraag ${i + 1} heeft geen vraagtekst`);
    if (!q.answer) throw new Error(`Vraag ${i + 1} heeft geen regel die begint met "A:"`);
    return q;
  });
}

// The pop-up for adding and editing questions. With q it edits that question; without, it adds one,
// and with bulk(questions) it also offers "Paste a list". save(fields) and bulk() throw to show an error.
// Returns {open, remove}; the add pop-up keeps what was typed when closed without saving.
const PASTE_EXAMPLE = 'Welke planeet heeft de meeste manen?\nA: Saturnus\n\nWelke band is dit?\nSpotify: https://open.spotify.com/track/… 0:45-1:05\nA: Queen\n\nWat is de hoofdstad van Australië?\nA: Canberra\nWeetje: Gekozen als compromis tussen Sydney en Melbourne';
// small pop-ups in the page instead of the browser's prompt(), confirm() and alert(), which a browser may block without a word
function popup({text, value = null, yes, no = 'Annuleren', warn = false}) {
  return new Promise(done => {
    let result = value === null ? false : null;
    const input = value !== null && h('input', {required: true, value, autocomplete: 'off'});
    const d = h('dialog', {class: 'small'}, h('form', {onsubmit: e => { e.preventDefault(); result = input ? input.value.trim() || null : true; d.close(); }},
      input ? h('label', {}, text, input) : h('p', {class: 'ask'}, text),
      h('div', {class: 'row'}, h('button', {type: 'submit', class: warn ? 'warn' : ''}, yes),
        no && h('button', {type: 'button', class: 'plain', onclick: () => d.close()}, no))));
    d.addEventListener('close', () => { d.remove(); done(result); });
    document.body.append(d); d.showModal();
    if (input) input.select(); else d.querySelector('button').focus();
  });
}
// ask: the text typed, or null when cancelled; sure: true or false; tell: when closed
export const ask = (text, value = '') => popup({text, value, yes: 'Opslaan'});
export const sure = (text, yes = 'Verwijderen') => popup({text, yes, warn: yes === 'Verwijderen'});
export const tell = text => popup({text, yes: 'OK', no: null});

const SPOTIFY = /^(?:(?:https?:\/\/)?open\.spotify\.com\/(?:intl-[a-z-]+\/)?(?:embed\/)?track\/|spotify:track:)?[A-Za-z0-9]{22}(?:[/?#].*)?$/;
export function questionDialog({q = null, where = '', save, bulk = null}) {
  const auto = {autocomplete: 'off'};
  const f = {
    question: h('textarea', {rows: 3, required: true, maxLength: 600, value: q?.question ?? ''}),
    answer: h('input', {required: true, maxLength: 400, value: q?.answer ?? '', ...auto}),
    note: h('input', {maxLength: 600, value: q?.note ?? '', ...auto}),
    // multiple choice is not offered for now: the field shows only for questions that already have options
    options: q?.options.length ? h('textarea', {rows: 3, value: q.options.join('\n')}) : null,
  };
  // the picture and the music each get a small pop-up of their own; the form only shows what is attached
  const pic = {file: null, drop: false};
  const mus = {spotify: q?.spotify ?? '', start: q?.spotify_start ?? 0, end: q?.spotify_end ?? 0};
  const media = h('div', {class: 'media'});
  // next to a written label the icon is only decoration
  const plain = el => { el.querySelector('title').remove(); el.removeAttribute('role'); el.removeAttribute('aria-label'); el.setAttribute('aria-hidden', 'true'); return el; };
  const draw = () => {
    const shown = pic.file ? URL.createObjectURL(pic.file) : q?.image && !pic.drop ? q.image : null;
    const thing = (icon, label, detail, change, remove) => h('div', {class: 'attached'}, icon,
      h('div', {class: 'what'}, h('strong', {}, label), detail && h('small', {}, detail)),
      h('button', {type: 'button', class: 'plain', onclick: change}, 'Wijzigen'),
      h('button', {type: 'button', class: 'danger', onclick: () => { remove(); draw(); }}, 'Verwijderen'));
    const add = (icon, label, open) => h('button', {type: 'button', class: 'second', onclick: open}, icon, label);
    media.replaceChildren(
      shown ? thing(h('img', {src: shown, alt: ''}), 'Afbeelding', pic.file?.name, picture.open, () => { pic.file = null; pic.drop = true; })
        : add(plain(ICONS.picture()), 'Afbeelding toevoegen', picture.open),
      mus.spotify ? thing(plain(ICONS.music()), 'Muzieknummer', clip({spotify_start: mus.start, spotify_end: mus.end}), music.open,
          () => { mus.spotify = ''; mus.start = mus.end = 0; })
        : add(plain(ICONS.music()), 'Muzieknummer toevoegen', music.open));
  };
  // a pop-up on top of this one; use() checks and keeps what was filled in, or throws to say what is wrong
  const small = (title, body, use, reset) => {
    const err = h('p', {class: 'msg', role: 'status'});
    const d = h('dialog', {class: 'small'}, h('h2', {}, title),
      h('form', {onsubmit: e => { e.preventDefault(); try { use(); d.close(); draw(); } catch (x) { say(err, x.message, true); } }},
        ...body, h('div', {class: 'row'}, h('button', {type: 'submit'}, 'Opslaan'),
          h('button', {type: 'button', class: 'plain', onclick: () => d.close()}, 'Annuleren'))), err);
    return {d, open: () => { say(err, ''); reset(); d.showModal(); }};
  };
  // a drop area: drag a picture onto it, paste one, or click it to choose a file
  let chosen = null;
  const file = h('input', {type: 'file', class: 'hide', accept: 'image/png,image/jpeg,image/gif,image/webp'});
  const preview = h('img', {class: 'preview', alt: '', hidden: true});
  const hint = h('span', {class: 'hint'});
  const zone = h('label', {class: 'drop'}, file, preview, hint, h('small', {}, 'Foto of plaatje, tot 5 MB'));
  const choose = f => { chosen = f || null; preview.hidden = !chosen; if (chosen) preview.src = URL.createObjectURL(chosen);
    hint.textContent = chosen ? 'Andere afbeelding? Sleep hem hierheen of klik' : 'Sleep een afbeelding hierheen of klik om er een te kiezen'; };
  file.onchange = () => choose(file.files[0]);
  const picture = small('Afbeelding', [zone], () => {
    if (!chosen) throw new Error('Kies eerst een afbeelding');
    if (!/^image\/(png|jpeg|gif|webp)$/.test(chosen.type)) throw new Error('Dit is geen afbeelding. Gebruik een JPG, PNG, GIF of WebP.');
    if (chosen.size > 5e6) throw new Error('De afbeelding is groter dan 5 MB');
    pic.file = chosen; pic.drop = false;
  }, () => { file.value = ''; choose(null); });
  // anywhere in this pop-up, so a picture dropped just beside the area is not opened by the browser instead
  picture.d.addEventListener('dragover', e => { e.preventDefault(); zone.classList.add('over'); });
  picture.d.addEventListener('dragleave', e => { if (!picture.d.contains(e.relatedTarget)) zone.classList.remove('over'); });
  picture.d.addEventListener('drop', e => { e.preventDefault(); zone.classList.remove('over'); if (e.dataTransfer.files[0]) choose(e.dataTransfer.files[0]); });
  picture.d.addEventListener('paste', e => { const f = [...e.clipboardData.files].find(f => f.type.startsWith('image/')); if (f) { e.preventDefault(); choose(f); } });
  const link = h('input', {maxLength: 300, placeholder: 'https://open.spotify.com/track/…', ...auto});
  const from = h('input', {placeholder: 'begin', inputMode: 'numeric', ...auto});
  const to = h('input', {placeholder: 'eind', inputMode: 'numeric', ...auto});
  const music = small('Muzieknummer', [
    h('label', {}, 'Link naar het nummer op Spotify ', h('small', {}, '(in Spotify: Delen › Link naar nummer kopiëren)'), link),
    h('div', {class: 'two'}, h('label', {}, 'Afspelen vanaf ', h('small', {}, '(optioneel, zoals 0:45)'), from),
      h('label', {}, 'Afspelen tot ', h('small', {}, '(optioneel, zoals 1:05)'), to))], () => {
    const url = link.value.trim();
    if (!SPOTIFY.test(url)) throw new Error('Dit is geen link naar een nummer op Spotify. Kies in Spotify bij het nummer: Delen › Link naar nummer kopiëren.');
    const start = seconds(from.value), end = seconds(to.value);
    if (end && end <= start) throw new Error('Het fragment moet stoppen nadat het begint');
    Object.assign(mus, {spotify: url, start, end});
  }, () => { link.value = mus.spotify; from.value = mus.start ? clock(mus.start) : ''; to.value = mus.end ? clock(mus.end) : ''; });
  draw();
  const msg = h('p', {class: 'msg', role: 'status'});
  const busy = async (form, work) => {
    const button = form.querySelector('button[type=submit]');
    button.disabled = true;
    try { await work(); box.close(); box.remove(); } catch (err) { say(msg, err.message, true); }
    button.disabled = false;
  };
  const one = h('form', {onsubmit: e => { e.preventDefault(); busy(one, async () => {
    const fields = {question: f.question.value, answer: f.answer.value, note: f.note.value,
      spotify: mus.spotify, spotify_start: mus.start, spotify_end: mus.end};
    if (f.options) fields.options = lines(f.options.value);
    const img = await readImage(pic.file);
    if (img) fields.image_base64 = img; else if (pic.drop && q?.image) fields.image_base64 = '';
    await save(fields);
  }); }},
    h('label', {}, 'Vraag', f.question), h('label', {}, 'Antwoord', f.answer),
    h('label', {}, 'Leuk weetje ', h('small', {}, '(optioneel, wordt getoond bij het antwoord)'), f.note),
    f.options && h('label', {}, 'Keuzes, één per regel ', h('small', {}, '(maak leeg voor een open vraag)'), f.options),
    media,
    h('button', {type: 'submit'}, q ? 'Wijzigingen opslaan' : 'Vraag toevoegen'));
  const list = h('textarea', {rows: 11, required: true, placeholder: PASTE_EXAMPLE});
  const paste = bulk && h('form', {hidden: true, onsubmit: e => { e.preventDefault(); busy(paste, () => bulk(parseBulk(list.value))); }},
    h('p', {}, 'Laat een lege regel tussen de vragen.'), h('label', {}, 'Vragen', list),
    h('button', {type: 'submit'}, 'Alle vragen toevoegen'));
  const tabs = bulk && [h('button', {type: 'button', class: 'plain'}, 'Eén vraag'), h('button', {type: 'button', class: 'plain'}, 'Lijst plakken')];
  const show = n => { one.hidden = n !== 0; paste.hidden = n !== 1; tabs.forEach((t, i) => { t.ariaPressed = String(i === n); }); };
  tabs?.forEach((t, i) => { t.onclick = () => show(i); });
  const heading = h('h2', {id: 'qd' + Math.random().toString(36).slice(2), style: 'flex:1 1 200px'}, q ? 'Vraag bewerken' : 'Vraag toevoegen');
  const box = h('dialog', {'aria-labelledby': heading.id},
    h('div', {class: 'row', style: 'margin-bottom:4px'}, heading, h('button', {type: 'button', class: 'plain', onclick: () => box.close()}, 'Sluiten')),
    where && h('p', {class: 'meta'}, where),
    tabs && h('div', {class: 'row tabs', style: 'margin-bottom:16px'}, tabs), one, paste, msg, picture.d, music.d);
  if (tabs) show(0);
  if (q) box.addEventListener('close', () => box.remove());  // an edit starts afresh every time
  document.body.append(box);
  return {open: () => { say(msg, ''); box.showModal(); f.question.focus(); }, remove: () => box.remove()};
}

// ---------- cards: a green spine with the play order, then the content, what it uses, and its actions ----------
const svg = (label, d) => { const el = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  el.setAttribute('viewBox', '0 0 24 24'); el.setAttribute('role', 'img'); el.setAttribute('aria-label', label);
  el.innerHTML = `<title>${label}</title>${d}`; return el; };  // d is a fixed string below, never user text
const ICONS = {
  choice: () => svg('Meerkeuze', '<circle cx="5" cy="6.5" r="1.6"/><circle cx="5" cy="12" r="1.6"/><circle cx="5" cy="17.5" r="1.6"/><path d="M10 6.5h10M10 12h10M10 17.5h10"/>'),
  picture: () => svg('Met afbeelding', '<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-5 3 3 3-4 5 6"/>'),
  music: () => svg('Met muziek', '<path d="M9 18V6l11-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>'),
};
// move(d) moves the item d places; it is left out when there is nothing to reorder
export function spine(n, count, move, what = 'Vraag') {
  return h('div', {class: 'spine'}, h('span', {class: 'num'}, String(n)),
    move && count > 1 && h('div', {class: 'moves'},
      h('button', {type: 'button', 'aria-label': `${what} ${n} omhoog`, disabled: n === 1, onclick: () => move(-1)}, '▲'),
      h('button', {type: 'button', 'aria-label': `${what} ${n} omlaag`, disabled: n === count, onclick: () => move(1)}, '▼')));
}
// edit() opens the edit pop-up; extra goes under the question, more before Edit
export function questionCard(q, i, count, {move, edit, remove, extra = [], more = []} = {}) {
  const item = h('li', {class: 'qcard'}, spine(i + 1, count, move),
    h('div', {class: 'face'},
      h('div', {class: 'body'}, h('p', {class: 'text'}, q.question), ...extra),
      (q.options.length > 0 || q.image || q.spotify) && h('span', {class: 'icons'},
        q.options.length > 0 && ICONS.choice(), q.image && ICONS.picture(), q.spotify && ICONS.music()),
      (edit || remove) && h('div', {class: 'acts'}, ...more,
        edit && h('button', {type: 'button', class: 'plain', onclick: edit}, 'Bewerken'),
        remove && h('button', {type: 'button', class: 'danger', onclick: remove}, 'Verwijderen'))));
  return item;
}
