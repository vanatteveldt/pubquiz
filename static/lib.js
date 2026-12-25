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
    const err = new Error(Array.isArray(d) ? d.map(e => `${e.loc.slice(1).join(' ')}: ${e.msg}`).join('; ') : d || `Error ${res.status}`);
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
  if (file.size > 5e6) return Promise.reject(new Error('The picture is larger than 5 MB'));
  return new Promise((ok, no) => {
    const r = new FileReader();
    r.onload = () => ok(r.result);
    r.onerror = () => no(new Error('Could not read the picture'));
    r.readAsDataURL(file);
  });
}
export const lines = s => s.split('\n').map(x => x.trim()).filter(Boolean);

// Blocks split by blank lines: question lines, "- option" lines, "A: answer", "Note: fact"
export function parseBulk(text) {
  return text.replace(/\r/g, '').split(/\n\s*\n/).filter(b => b.trim()).map((block, i) => {
    const q = {question: [], answer: '', options: [], note: ''};
    for (const line of lines(block)) {
      let m;
      if ((m = line.match(/^(?:A|Answer|Antwoord):\s*(.+)/i))) q.answer = m[1];
      else if ((m = line.match(/^(?:Note|Weetje):\s*(.+)/i))) q.note = m[1];
      else if ((m = line.match(/^[-*•]\s+(.+)/))) q.options.push(m[1]);
      else q.question.push(line.replace(/^(?:Q|V):\s*/i, ''));
    }
    q.question = q.question.join('\n');
    if (!q.question) throw new Error(`Question ${i + 1} has no question text`);
    if (!q.answer) throw new Error(`Question ${i + 1} has no line starting with "A:"`);
    return q;
  });
}

export function questionEditor(q, save, cancel) {
  const f = {
    question: h('textarea', {rows: 3, value: q.question, required: true, maxLength: 600}),
    answer: h('input', {value: q.answer, required: true, maxLength: 400}),
    options: h('textarea', {rows: 3, value: q.options.join('\n')}),
    note: h('input', {value: q.note, maxLength: 600}),
    image: h('input', {type: 'file', accept: 'image/png,image/jpeg,image/gif,image/webp'}),
  };
  const drop = h('input', {type: 'checkbox', style: 'display:inline;width:auto;min-height:0;margin:0 8px 0 0'});
  const msg = h('p', {class: 'msg', role: 'status'});
  return h('form', {onsubmit: async e => {
    e.preventDefault();
    try {
      const patch = {question: f.question.value, answer: f.answer.value, options: lines(f.options.value), note: f.note.value};
      const img = await readImage(f.image.files[0]);
      if (img) patch.image_base64 = img; else if (drop.checked) patch.image_base64 = '';
      await save(patch);
    } catch (err) { say(msg, err.message, true); }
  }},
    h('label', {}, 'Question', f.question), h('label', {}, 'Answer', f.answer),
    h('label', {}, 'Options, one per line ', h('small', {}, '(leave empty for an open question)'), f.options),
    h('label', {}, 'Fun fact', f.note), h('label', {}, q.image ? 'Replace picture' : 'Picture', f.image),
    q.image && h('label', {}, drop, 'Remove the picture'),
    h('div', {class: 'row'}, h('button', {}, 'Save'), h('button', {type: 'button', class: 'plain', onclick: cancel}, 'Cancel')), msg);
}
