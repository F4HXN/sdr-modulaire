// Identification des stations OC/PO d'après la base EiBi (horaires mondiaux des émissions).
// Le fichier « courant.csv » est servi par le miroir du site (/eibi/, rafraîchi 1×/semaine).
// Même logique que modules-a-telecharger/identification_eibi.py. Source : http://www.eibispace.de

export const LANGUES = {
  E: "anglais", F: "français", G: "allemand", S: "espagnol", A: "arabe", C: "chinois", R: "russe",
  I: "italien", P: "portugais", D: "néerlandais", TU: "turc", V: "vietnamien", Q: "persan",
  HI: "hindi", J: "japonais", K: "coréen", U: "ourdou", PO: "polonais", SW: "swahili", GR: "grec",
};

export const langue = (c) => LANGUES[c] || c;

const minutes = (hhmm) => parseInt(hhmm.slice(0, 2), 10) * 60 + parseInt(hhmm.slice(2, 4), 10);

// Lit le CSV EiBi -> Map(kHz entier -> [[début_min, fin_min, nom, langue, cible], ...]).
function lire(texte) {
  const index = new Map();
  const lignes = texte.split("\n");
  for (let i = 1; i < lignes.length; i++) {              // la 1re ligne est l'en-tête
    const c = lignes[i].split(";");
    if (c.length < 7 || !c[0] || !c[4].trim()) continue;
    const k = Math.round(parseFloat(c[0]));
    if (!Number.isFinite(k)) continue;
    const plage = c[1].trim();
    let deb = 0, fin = 1440;
    if (plage.length >= 9 && plage[4] === "-") {
      const d = minutes(plage.slice(0, 4)), f = minutes(plage.slice(5, 9));
      if (Number.isFinite(d) && Number.isFinite(f)) { deb = d; fin = f; }
    }
    if (!index.has(k)) index.set(k, []);
    index.get(k).push([deb, fin, c[4].trim(), c[5].trim(), c[6].trim()]);
  }
  return index;
}

// Télécharge et lit la base depuis le miroir du site. Renvoie une Map (vide en cas d'échec).
export async function charger() {
  const r = await fetch("/eibi/courant.csv", { cache: "default" });
  if (!r.ok) throw new Error(`EiBi : HTTP ${r.status}`);
  const buf = await r.arrayBuffer();
  const texte = new TextDecoder("iso-8859-1").decode(buf);
  return lire(texte);
}

// Station(s) émettant sur kHz à l'heure UTC : [nom, langue, cible, nbAutres] ou null.
export function station(index, khz, minUtc) {
  if (!index || index.size === 0) return null;
  const k = Math.round(khz);
  for (const ecart of [0, 1, 2]) {                         // exact d'abord, puis +/-1, +/-2 kHz
    const dks = ecart === 0 ? [0] : [ecart, -ecart];
    const trouves = [], vus = new Set();
    for (const dk of dks) for (const [deb, fin, nom, lng, cible] of index.get(k + dk) || []) {
      const actif = deb <= fin ? (minUtc >= deb && minUtc < fin) : (minUtc >= deb || minUtc < fin);
      if (actif && !vus.has(nom)) { vus.add(nom); trouves.push([nom, lng, cible]); }
    }
    if (trouves.length) { const [nom, lng, cible] = trouves[0]; return [nom, lng, cible, trouves.length - 1]; }
  }
  return null;
}

export function minutesUtc() {
  const d = new Date();
  return d.getUTCHours() * 60 + d.getUTCMinutes();
}

// Met en forme : « 📻 Nom · langue, cible (+N) ».
export function texteStation(r) {
  if (!r) return "";
  const [nom, lng, cible, autres] = r;
  const bouts = [];
  if (lng) bouts.push(langue(lng));
  if (cible) bouts.push(cible);
  let txt = "\u{1F4FB} " + nom;
  if (bouts.length) txt += "  ·  " + bouts.join(", ");
  if (autres) txt += `   (+${autres})`;
  return txt;
}
