if (/[?&]fait=1/.test(location.search))       // le message « enregistré » ne revient pas au rechargement
  history.replaceState(null, '', location.pathname + location.search.replace(/[?&]fait=1/, '').replace(/^&/, '?') + location.hash);
// Sans JavaScript tout marche quand même ; ici on évite juste de recharger la page.
const live = document.getElementById('live');
let shown = '', seq = 0, busy = 0, hold = 0;

async function show(res, n) {
  if (res.redirected || !(res.ok || res.status === 409)) return location.reload();
  const html = await res.text();
  if (n !== seq) return;            // une réponse plus récente est déjà affichée
  const focus = document.activeElement?.getAttribute('aria-label');
  if (html === shown) return;       // rien de neuf : on ne redessine pas
  shown = html;
  const open = live.querySelector('#autres')?.open;
  live.innerHTML = html;
  if (open && live.querySelector('#autres')) live.querySelector('#autres').open = true;
  if (focus) live.querySelector(`[aria-label="${CSS.escape(focus)}"]`)?.focus();
  hold = res.status === 409 ? Date.now() + 5000 : 0;
}

if (live) {
  live.addEventListener('submit', async e => {
    e.preventDefault();
    const data = new URLSearchParams(new FormData(e.target, e.submitter));
    const n = ++seq; busy++;
    try { await show(await fetch(e.target.action, {method: 'POST', body: data, headers: {'X-Live': '1'}}), n); }
    catch { alert('Pas de réseau. Réessaie dans un instant.'); }
    finally { busy--; }
  });
  const refresh = async () => {
    if (busy || document.hidden || Date.now() < hold) return;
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
    try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = 'Copié'; shown = ''; hold = Date.now() + 2500; }
    catch { b.textContent = 'Appuie longuement'; }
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
