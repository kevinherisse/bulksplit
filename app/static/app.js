if (/[?&]fait=1/.test(location.search))       // le message « enregistré » ne revient pas au rechargement
  history.replaceState(null, '', location.pathname + location.search.replace(/[?&]fait=1/, '').replace(/^&/, '?') + location.hash);
// Sans JavaScript tout marche quand même ; ici on évite juste de recharger la page.
const live = document.getElementById('live');
let shown = '', seq = 0, busy = 0, hold = 0;
let saving = Promise.resolve();   // la dernière quantité écrite à la main, tant qu'elle n'est pas enregistrée
let press = null, lift;           // un doigt est posé : on ne redessine pas sous lui, l'appui serait perdu
addEventListener('pointerdown', () => { lift?.(); press = new Promise(r => { lift = r; setTimeout(r, 1500); }); });
for (const end of ['pointerup', 'pointercancel']) addEventListener(end, () => setTimeout(() => { lift?.(); press = null; }));
const typing = () => { const e = document.activeElement; return e?.matches('.typed input') ? e : null; };

// Le produit touché, sinon le premier visible, ne bouge pas d'un pixel quand la page est redessinée.
let touched = '';
addEventListener('pointerdown', e => { touched = e.target.closest?.('.prod')?.id || ''; });
// Un lot vient d'être complété, par soi ou par quelqu'un d'autre : on le fête deux secondes, même si la page est redessinée.
const cheers = new Map();
const lots = () => new Map([...live.querySelectorAll('.prod')].map(el => [el.id, +el.dataset.done]));
function cheer(before) {
  const now = performance.now();
  for (const el of live.querySelectorAll('.prod')) {
    const done = +el.dataset.done, was = before.get(el.id) ?? done;
    if (done > was) cheers.set(el.id, now); else if (done < was) cheers.delete(el.id);
    const since = now - (cheers.get(el.id) ?? -Infinity);
    el.classList.toggle('cheer', since < 2000);
    if (since < 2000) el.style.setProperty('--t', `${-since}ms`);
  }
}
function still(draw) {
  const before = lots();
  const seen = el => { const r = el?.getBoundingClientRect(); return r && r.bottom > 64 && r.top < innerHeight; };
  const el = [document.getElementById(touched), document.activeElement?.closest('.prod'), ...live.querySelectorAll('.prod')].find(seen);
  const id = el?.id, top = el?.getBoundingClientRect().top;
  draw();
  cheer(before);
  const moved = id && document.getElementById(id) ? document.getElementById(id).getBoundingClientRect().top - top : 0;
  if (Math.abs(moved) > 1) scrollBy({top: moved, behavior: 'instant'});
}

// Quelqu'un écrit dans un champ : on met à jour tout ce qui l'entoure, sans toucher à ce champ.
function around(html, field) {
  const next = document.createElement('template');
  next.innerHTML = html;
  document.getElementById('avis')?.remove();
  for (const el of next.content.querySelectorAll('.prod, #ma-part, #total, #avis')) {
    const old = document.getElementById(el.id);
    if (old) { if (!old.contains(field)) old.replaceWith(el); }
    else if (el.id === 'avis') live.prepend(el);
    else live.append(el);
  }
  shown = '';                     // tout sera redessiné quand il aura fini
}

async function show(res, n) {
  if (res.redirected || !(res.ok || res.status === 409)) return location.reload();
  const html = await res.text();
  if (press) await press;
  if (n !== seq) return;            // une réponse plus récente est déjà affichée
  const field = typing();
  if (!field && html === shown) return;       // rien de neuf : on ne redessine pas
  hold = html.includes('id="avis"') ? Date.now() + 5000 : 0;
  if (field) return still(() => around(html, field));
  const focus = document.activeElement?.getAttribute('aria-label');
  shown = html;
  const open = [...live.querySelectorAll('details[id]')].filter(d => d.open).map(d => d.id);
  still(() => { live.innerHTML = html; });
  for (const id of open) { const d = document.getElementById(id); if (d) d.open = true; }
  if (focus) live.querySelector(`[aria-label="${CSS.escape(focus)}"]`)?.focus({preventScroll: true});
}

if (live) {
  live.addEventListener('submit', async e => {
    e.preventDefault();
    const field = e.target.elements.qty;     // absent quand on appuie sur + ou −
    const send = {method: 'POST', body: new URLSearchParams(new FormData(e.target, e.submitter)), headers: {'X-Live': '1'}};
    const n = ++seq, reply = saving.then(() => fetch(e.target.action, send)); busy++;
    if (field) { shown = ''; saving = reply.catch(() => {}); }
    try { await show(await reply, n); }
    catch { if (field) field.value = field.defaultValue; alert('Pas de réseau. Réessaie dans un instant.'); }
    finally { busy--; }
  });
  live.addEventListener('focusin', e => { if (e.target.matches('.typed input')) e.target.select(); });
  live.addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.matches('.typed input')) { e.preventDefault(); e.target.blur(); } });
  // Enregistré dès qu'on quitte le champ. Vidé sans rien écrire : on remet la quantité d'avant.
  live.addEventListener('focusout', e => {
    const i = e.target;
    if (!i.isConnected || !i.matches('.typed input')) return;
    if (!i.value.trim()) i.value = i.defaultValue;
    if (i.value !== i.defaultValue) i.form.requestSubmit(); else refresh();
  });
  const refresh = async () => {
    if (busy || typing() || document.hidden || Date.now() < hold) return;
    const n = ++seq;
    try { await show(await fetch('/vue?c=' + (live.dataset.c || 0)), n); } catch { /* prochain essai dans 3 s */ }
  };
  setInterval(refresh, 3000);
  document.addEventListener('visibilitychange', refresh);
  live.addEventListener('click', async e => {
    const pay = e.target.closest('[data-copy-ref]');
    if (pay) navigator.clipboard?.writeText(pay.dataset.copyRef).catch(() => {});  // et le lien s'ouvre
    const b = e.target.closest('[data-copy]');
    if (!b) return;
    try { await navigator.clipboard.writeText(b.dataset.copy); b.classList.add('done'); b.setAttribute('aria-label', 'Copié'); shown = ''; hold = Date.now() + 2500; }
    catch { b.removeAttribute('data-size'); b.textContent = 'Appuie longuement'; }
  });
}
document.addEventListener('submit', e => {
  if (e.target.dataset.confirm && !confirm(e.target.dataset.confirm)) e.preventDefault();
});
document.addEventListener('click', async e => {
  const b = e.target.closest('[data-share]');
  if (!b) return;
  const text = b.dataset.share;
  try {
    if (navigator.share) return await navigator.share({text});
    await navigator.clipboard.writeText(text); b.textContent = b.dataset.done || 'Invitation copiée';
  } catch (err) { if (err.name !== 'AbortError') prompt('Copie ce message :', text); }
});
document.addEventListener('click', e => {
  const b = e.target.closest('[data-add-format]');
  if (!b) return;
  const row = b.previousElementSibling.cloneNode(true);
  row.querySelectorAll('input').forEach(i => { i.value = ''; });
  b.before(row); row.querySelector('input').focus();
});
// Nouvelle campagne : ajouter ou retirer un produit.
let nextRow = 100;
document.addEventListener('click', e => {
  if (e.target.closest('[data-drop-row]')) return e.target.closest('[data-row]').remove();
  const b = e.target.closest('[data-add-row]');
  if (!b) return;
  const rows = b.form.querySelector('[data-rows]');
  const model = b.form.querySelector('[data-row-model]').innerHTML.replaceAll('__i__', nextRow++);
  rows.insertAdjacentHTML('beforeend', model);
  rows.lastElementChild.querySelector('[data-look=name]').focus();
});
// Nouveau produit : emoji et couleur proposés d'après le nom, tant qu'on n'y a pas touché.
document.addEventListener('input', e => {
  const box = e.target.closest('[data-guess]'), what = e.target.dataset.look;
  if (!box || !what) return;
  if (what !== 'name') { box.dataset[what] = '1'; return; }
  clearTimeout(box.timer);
  box.timer = setTimeout(async () => {
    const r = await fetch('/admin/apparence?nom=' + encodeURIComponent(e.target.value)).catch(() => null);
    if (!r || !r.ok || r.redirected) return;
    const look = await r.json();
    for (const k of ['emoji', 'color']) if (!box.dataset[k]) box.querySelector(`[data-look=${k}]`).value = look[k];
  }, 250);
});
// SMS : insère l'information à l'endroit du curseur.
document.addEventListener('click', e => {
  const b = e.target.closest('[data-insert]');
  if (!b) return;
  const t = b.form.elements.text;
  t.setRangeText(b.dataset.insert, t.selectionStart, t.selectionEnd, 'end');
  t.focus();
});
// Copie directe, sans passer par le menu de partage.
document.addEventListener('click', async e => {
  const b = e.target.closest('[data-clip]');
  if (!b) return;
  try { await navigator.clipboard.writeText(b.dataset.clip); b.textContent = 'Copié'; }
  catch { prompt('Copie ce texte :', b.dataset.clip); }
});
// SMS un par un : noté dès que l'appli de messages s'ouvre, avec retour possible.
const sends = document.getElementById('envois');
const note = (li, undo) => fetch('/admin/envoye', {method: 'POST', keepalive: true,
  body: new URLSearchParams({ref: li.dataset.ref, annuler: undo ? '1' : ''})}).then(r => { if (!r.ok || r.redirected) throw 0; });
if (sends) sends.addEventListener('click', e => {
  const link = e.target.closest('[data-sms]'), undo = e.target.closest('[data-unsent]');
  if (!link && !undo) return;
  const li = e.target.closest('li'), state = li.querySelector('[data-state]');
  const done = on => {
    li.querySelector('[data-unsent]').hidden = !on;
    li.querySelector('[data-sms]').textContent = on ? 'Rouvrir' : 'Écrire';
    state.textContent = on ? 'Noté comme envoyé' : 'À envoyer';
  };
  note(li, undo).then(() => done(!undo)).catch(() => { state.textContent = "Pas noté : vérifie ta connexion, puis recommence."; });
});
// On arrive directement au bon endroit ; le défilement doux ne sert qu'ensuite, quand on touche un lien.
addEventListener('load',()=>setTimeout(()=>document.documentElement.classList.add('ready'),300));
// Menu du téléphone : se ferme en touchant à côté, avec Échap, en choisissant une page, ou au retour en arrière.
const volet = document.querySelector('.volet');
if (volet) {
  addEventListener('keydown', e => { if (e.key === 'Escape' && volet.open) { volet.open = false; volet.firstElementChild.focus(); } });
  addEventListener('click', e => {
    if (!volet.open) return;
    const inside = volet.contains(e.target);
    if (!inside) { e.preventDefault(); e.stopPropagation(); }      // l'appui à côté referme, sans rien déclencher dessous
    if (!inside || e.target.closest('a')) volet.open = false;
  }, true);
  addEventListener('pageshow', () => { volet.open = false; });
}
// Clair ou sombre, d'un appui. Revenir au réglage du téléphone, c'est de nouveau le suivre tout seul.
const system = matchMedia('(prefers-color-scheme: dark)');
document.querySelector('.theme')?.addEventListener('click', () => {
  const dark = !document.documentElement.classList.contains('dark');
  try { if (dark === system.matches) localStorage.removeItem('theme'); else localStorage.setItem('theme', dark ? 'dark' : 'light'); paint(); }
  catch { document.documentElement.classList.toggle('dark', dark); }       // stockage bloqué : au moins pour cette page
});
system.addEventListener('change', paint);
addEventListener('storage', paint);
addEventListener('pageshow', e => { if (e.persisted) paint(); });
