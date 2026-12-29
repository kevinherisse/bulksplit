// Clair ou sombre : le choix fait sur cet appareil, sinon celui du téléphone.
// Chargé avant l'affichage, pour éviter un éclair blanc à l'ouverture.
function paint() {
  let t = '';
  try { t = localStorage.getItem('theme'); } catch { /* stockage bloqué */ }
  document.documentElement.classList.toggle('dark', t ? t === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches);
}
paint();
document.documentElement.classList.add('js');      // le bouton ne se montre que s'il peut marcher
