// SPDX-License-Identifier: MIT
// Décodeur RTTY pour SDR Web : même algorithme que le module decodeur_rtty.py de SDR Modulaire.
// audio 48 kHz → passe-bas, 8 kHz → deux filtres adaptés (mark et space : mélange à 0 Hz puis fenêtre
// de Hann d'un bit, calculés seulement aux instants gardés, 1 kHz) → enveloppes → décision avec
// correction automatique du seuil (ATC « optimale ») → front du bit de départ, moyenne sur le milieu
// de chaque bit, contrôle du bit d'arrêt → Baudot ITA2 (lettres / chiffres). Aucune dépendance.
// Contrôle d'alternance : texte affiché seulement si mark et space dominent tour à tour.
// Multicanal : jusqu'à 12 émissions décodées en même temps, une ligne chacune.

export const TAUX = 8000;                 // taux de travail (Hz)
const DECIM_BIT = 8, TAUX_BIT = TAUX / DECIM_BIT;
export const N_FFT = 8192;                // spectre : ~1 s, 0,98 Hz par case
export const F_MIN = 200, F_MAX = 3400;   // plage de recherche des tonalités (Hz audio)
const ALT_TAU = 1000;                     // alternance : moyenne sur ~1 s (échantillons à 1 kHz)
const ALT_RAPPORT = 2;                    // une tonalité « domine » si son amplitude est 2 fois l'autre
const ALT_TOTAL = 0.55, ALT_CHACUNE = 0.05;
const ALT_BASCULES = 6;                   // passages mark ↔ space par seconde, au moins (RTTY : 12 à 40)
export const MAX_CANAUX = 12;
const OUBLI_CANAL = 20;                   // s sans alternance avant de retirer une ligne
const ESSAI_CANAL = 5;                    // s pour qu'une paire trouvée dans le spectre montre une alternance

// Réglages proposés : nom, bauds, shift (Hz)
export const REGLAGES = [
  ["45,45 Bd · 170 Hz · radioamateurs", 45.45, 170],
  ["75 Bd · 170 Hz · radioamateurs", 75, 170],
  ["50 Bd · 170 Hz", 50, 170],
  ["50 Bd · 450 Hz · météo DWD (HF)", 50, 450],
  ["50 Bd · 85 Hz · météo DWD (147,3 kHz)", 50, 85],
  ["50 Bd · 850 Hz", 50, 850],
  ["75 Bd · 850 Hz", 75, 850],
];

// Code Baudot ITA2 (poids faible = premier bit reçu). Inversion lettres / chiffres : 31 et 27.
export const LTRS = 31, FIGS = 27;
export const LETTRES = ["", "E", "\n", "A", " ", "S", "I", "U", "\r", "D", "R", "J", "N", "F", "C", "K",
  "T", "Z", "L", "W", "H", "Y", "P", "Q", "O", "B", "G", null, "M", "X", "V", null];
// ITA2 ; les positions laissées libres par la norme (F, G, H) prennent les signes de l'usage américain.
export const CHIFFRES = ["", "3", "\n", "-", " ", "'", "8", "7", "\r", "", "4", "", ",", "!", ":", "(",
  "5", "+", ")", "2", "#", "6", "0", "1", "9", "?", "&", null, ".", "/", "=", null];

/** Sinus cardinal fenêtré (Hamming), gain 1 — comme passe_bas du module. */
function passeBas(coupure, taux, n) {
  const h = new Float64Array(n);
  let s = 0;
  for (let i = 0; i < n; i++) {
    const k = i - (n - 1) / 2, x = 2 * coupure / taux * k;
    h[i] = (x === 0 ? 1 : Math.sin(Math.PI * x) / (Math.PI * x)) * (0.54 - 0.46 * Math.cos(2 * Math.PI * i / (n - 1)));
    s += h[i];
  }
  return h.map(v => v / s);
}

/** Fenêtre de Hann d'un bit (np.hanning(n + 2) sans ses deux zéros), gain 1. */
function hannBit(n) {
  const N = n + 2, h = new Float64Array(n);
  let s = 0;
  for (let i = 0; i < n; i++) { h[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * (i + 1) / (N - 1)); s += h[i]; }
  return h.map(v => v / s);
}

function mediane(t) {
  const s = Float64Array.from(t).sort(), n = s.length;
  return n % 2 ? s[(n - 1) / 2] : 0.5 * (s[n / 2 - 1] + s[n / 2]);
}

/** FFT complexe en place (radix 2). */
function fft(re, im) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let b = n >> 1;
    for (; j & b; b >>= 1) j ^= b;
    j ^= b;
    if (i < j) { [re[i], re[j]] = [re[j], re[i]]; [im[i], im[j]] = [im[j], im[i]]; }
  }
  for (let taille = 2; taille <= n; taille *= 2) {
    const demi = taille / 2, a0 = -2 * Math.PI / taille;
    for (let j = 0; j < demi; j++) {
      const c = Math.cos(a0 * j), s = Math.sin(a0 * j);
      for (let i = j; i < n; i += taille) {
        const k = i + demi, tr = re[k] * c - im[k] * s, ti = re[k] * s + im[k] * c;
        re[k] = re[i] - tr; im[k] = im[i] - ti; re[i] += tr; im[i] += ti;
      }
    }
  }
}
const HANN_FFT = Float64Array.from({ length: N_FFT }, (_, i) => 0.5 - 0.5 * Math.cos(2 * Math.PI * i / (N_FFT - 1)));

/** Codes de 5 bits → texte, avec l'état lettres / chiffres. */
class Baudot {
  constructor(usos) { this.chiffres = false; this.usos = usos; }
  car(code) {
    if (code === LTRS) { this.chiffres = false; return ""; }
    if (code === FIGS) { this.chiffres = true; return ""; }
    const c = (this.chiffres ? CHIFFRES : LETTRES)[code];
    if (code === 4 && this.usos) this.chiffres = false;
    return c === "\r" ? "" : c;
  }
}

/** Mélange à 0 Hz et filtre de Hann d'une tonalité, sorties calculées seulement tous les DECIM_BIT échantillons. */
class Tonalite {
  constructor(h) { this.h = h; this.hr = new Float64Array(h.length - 1); this.hi = new Float64Array(h.length - 1); this.phase = 0; }
  /** x (8 kHz), freq (Hz), r : premier indice gardé → modules |z| aux indices r, r + 8… */
  traiter(x, freq, r) {
    const L = this.h.length, n = x.length, w = 2 * Math.PI * freq / TAUX;
    const zr = new Float64Array(L - 1 + n), zi = new Float64Array(L - 1 + n);
    zr.set(this.hr); zi.set(this.hi);
    for (let k = 0; k < n; k++) { const a = this.phase + w * k; zr[L - 1 + k] = x[k] * Math.cos(a); zi[L - 1 + k] = -x[k] * Math.sin(a); }
    this.phase = (this.phase + w * n) % (2 * Math.PI);
    const sortie = [];
    for (let i = r; i < n; i += DECIM_BIT) {
      let a = 0, b = 0;
      for (let q = 0; q < L; q++) { a += this.h[q] * zr[i + L - 1 - q]; b += this.h[q] * zi[i + L - 1 - q]; }
      sortie.push(Math.hypot(a, b));
    }
    this.hr = zr.slice(n); this.hi = zi.slice(n);
    return sortie;
  }
}

/** Audio (taux multiple de 8 kHz) → caractères. */
export class DecodeurRTTY {
  constructor(centre = 1500, bauds = 45.45, shift = 170) {
    this.centre = centre;        // milieu des deux tonalités (Hz audio)
    this.bauds = bauds;
    this.shift = shift;
    this.markHaut = true;        // USB : mark = tonalité aiguë ; LSB : grave
    this.inverse = false;
    this.usos = true;            // retour aux lettres après une espace
    this.seuilDb = 3;            // en dessous de ce rapport signal/bruit, rien n'est affiché
    this.afc = true;
    this.tauxEntree = 0;
    this.texte = [];             // caractères décodés (lus et vidés par l'interface)
    this.spectre = null;         // dB, N_FFT / 2 + 1 cases
    this.snr = null;             // dB, signal sur bruit dans la bande des tonalités
    this.caracteres = 0;
    this.erreurs = 0;            // bits d'arrêt manqués
    this.alternance = false;     // mark et space dominent tour à tour (vrai signal RTTY)
    this.specBuf = new Float64Array(N_FFT); this.specN = 0; this.dernierAfc = 0;
    this.aReconstruire = true;
  }

  regler(reglages) { Object.assign(this, reglages); this.aReconstruire = true; }

  reconstruire() {
    this.aReconstruire = false;
    this.baudot = new Baudot(this.usos);
    const h = hannBit(Math.round(TAUX / this.bauds));
    this.tm = new Tonalite(h); this.ts = new Tonalite(h);
    this.resteBit = 0;
    this.spb = TAUX_BIT / this.bauds;                 // échantillons par bit à 1 kHz
    this.env = [0, 0]; this.bruit = [0, 0]; this.amorce = false;
    this.dom = [0, 0]; this.nDom = 0; this.bascules = 0; this.cote = -1; this.alternance = false;
    this.v = []; this.base = 0; this.pos = 1;
  }

  /** [mark, space] en Hz audio. */
  frequences() {
    const haut = this.markHaut !== this.inverse, d = this.shift / 2;
    return haut ? [this.centre + d, this.centre - d] : [this.centre - d, this.centre + d];
  }

  /** Décode un bloc ; rend le même audio ramené à 8 kHz (pour la réception multicanal). */
  traiter(audio, taux) {
    if (taux !== this.tauxEntree) {
      this.tauxEntree = taux; this.facteur = Math.max(1, Math.round(taux / TAUX));
      this.aa = this.facteur > 1 ? passeBas(3600, taux, 8 * this.facteur + 1) : null;
      this.histo = new Float64Array(this.aa ? this.aa.length - 1 : 0); this.phaseAa = 0;
    }
    if (this.aReconstruire) this.reconstruire();
    let x = audio;
    if (this.aa) {                                     // passe-bas, seuls les échantillons gardés sont calculés
      const h = this.aa, L = h.length, f = this.facteur, y = new Float64Array(L - 1 + audio.length);
      y.set(this.histo); y.set(audio, L - 1);
      const sortie = [];
      let j = L - 1 + this.phaseAa;
      for (; j < y.length; j += f) { let s = 0; for (let q = 0; q < L; q++) s += h[q] * y[j - q]; sortie.push(s); }
      this.phaseAa = j - y.length;
      this.histo = y.slice(y.length - (L - 1));
      x = sortie;
    }
    if (x.length) { this.majSpectre(x); this.demoduler(x); }
    return x;
  }

  majSpectre(x) {
    const n = x.length, B = this.specBuf;
    if (n >= N_FFT) B.set(x.slice(n - N_FFT));
    else { B.copyWithin(0, n); B.set(x, N_FFT - n); }
    this.specN += n;
    if (this.specN < TAUX / 4) return;                  // 4 spectres par seconde
    this.specN = 0;
    const re = B.map((v, i) => v * HANN_FFT[i]), im = new Float64Array(N_FFT);
    fft(re, im);
    const p = new Float64Array(N_FFT / 2 + 1);
    for (let k = 0; k <= N_FFT / 2; k++) p[k] = 10 * Math.log10(re[k] * re[k] + im[k] * im[k] + 1e-12);
    if (!this.spectre) this.spectre = p;
    else for (let k = 0; k < p.length; k++) this.spectre[k] = 0.6 * this.spectre[k] + 0.4 * p[k];
    this.mesurerSnr();
    this.dernierAfc++;
    if (this.afc && this.dernierAfc >= 4 && this.snr !== null && this.snr > this.seuilDb + 4) {
      this.dernierAfc = 0;
      const f = this.chercher(this.centre, Math.max(15, 0.15 * this.shift));
      if (f !== null) this.centre += 0.5 * (f - this.centre);
    }
  }

  lineaire() { return this.spectre.map(v => 10 ** (v / 10)); }

  /** S/B des tonalités : puissance à ± ¾ de la vitesse autour de chaque tonalité, comparée au bruit
   *  qu'on y trouverait, estimé par la médiane du spectre (≈ 0 dB sur du bruit seul). */
  mesurerSnr() {
    const hz = TAUX / N_FFT, lin = this.lineaire();
    const bruit = mediane(lin.subarray(Math.floor(F_MIN / hz), Math.floor(F_MAX / hz))) / Math.LN2;
    const demi = Math.max(1, Math.round(0.75 * this.bauds / hz));
    let sig = 0;
    for (const f of this.frequences()) {
      const k = Math.round(f / hz);
      for (let i = Math.max(0, k - demi); i <= Math.min(lin.length - 1, k + demi); i++) sig += lin[i];
    }
    const n = 2 * (2 * demi + 1);
    this.snr = 10 * Math.log10(Math.max(sig / (n * bruit) - 1, 0.1));
  }

  /** Milieu (Hz) de la paire de tonalités écartées du shift la plus forte, dans toute la plage ou à
   *  ± ecart de `autour` ; null si rien ne dépasse nettement le bruit. */
  chercher(autour = null, ecart = 0) {
    if (!this.spectre) return null;
    const hz = TAUX / N_FFT, lin = this.lineaire(), N = lin.length;
    const lisse = new Float64Array(N);                  // moyenne glissante ± 4 Hz (np.convolve « same »)
    for (let k = 0; k < N; k++) { let s = 0; for (let q = -4; q <= 4; q++) if (k + q >= 0 && k + q < N) s += lin[k + q]; lisse[k] = s / 9; }
    const d = Math.round(this.shift / 2 / hz);
    let lo = Math.floor(F_MIN / hz) + d, hi = Math.floor(F_MAX / hz) - d;
    if (autour !== null) {
      const c = Math.round(autour / hz), e = Math.round(ecart / hz);
      lo = Math.max(lo, c - e); hi = Math.min(hi, c + e);
    }
    if (hi <= lo) return null;
    let meilleur = lo, max = -Infinity;
    for (let k = lo; k < hi; k++) { const s = Math.min(lisse[k - d], lisse[k + d]); if (s > max) { max = s; meilleur = k; } }
    const bruit = mediane(lisse.subarray(Math.floor(F_MIN / hz), Math.floor(F_MAX / hz)));
    if (max < 4 * bruit) return null;                    // 6 dB
    return this.affiner(lin, meilleur, d, bruit);
  }

  /** Barycentre de chaque tonalité (± ½ vitesse), au-dessus du bruit → milieu de la paire (Hz). */
  affiner(lin, k, d, bruit) {
    const hz = TAUX / N_FFT, demi = Math.max(2, Math.round(0.5 * this.bauds / hz)), milieux = [];
    for (const c of [k - d, k + d]) {
      let sp = 0, sjp = 0;
      for (let j = c - demi; j <= c + demi; j++) { const p = Math.max(lin[j] - bruit / Math.LN2, 0); sp += p; sjp += j * p; }
      milieux.push(sp > 0 ? sjp / sp : c);
    }
    return 0.5 * (milieux[0] + milieux[1]) * hz;
  }

  /** Milieux (Hz) des paires au bon écart qui dépassent nettement le bruit, de la plus forte à la plus
   *  faible, séparées d'au moins max(vitesse, shift / 2). */
  chercherTous(n = MAX_CANAUX) {
    if (!this.spectre) return [];
    const hz = TAUX / N_FFT, lin = this.lineaire(), N = lin.length;
    const lisse = new Float64Array(N);
    for (let k = 0; k < N; k++) { let s = 0; for (let q = -4; q <= 4; q++) if (k + q >= 0 && k + q < N) s += lin[k + q]; lisse[k] = s / 9; }
    const d = Math.round(this.shift / 2 / hz), lo = Math.floor(F_MIN / hz) + d, hi = Math.floor(F_MAX / hz) - d;
    if (hi <= lo + 2) return [];
    const score = k => Math.min(lisse[k - d], lisse[k + d]);
    const bruit = mediane(lisse.subarray(Math.floor(F_MIN / hz), Math.floor(F_MAX / hz)));
    const pics = [];
    for (let k = lo + 1; k < hi - 1; k++) {
      const s = score(k);
      if (s >= 4 * bruit && s >= score(k - 1) && s > score(k + 1)) pics.push([s, k]);
    }
    pics.sort((a, b) => b[0] - a[0]);
    const ecart = Math.max(this.bauds, this.shift / 2), trouves = [];
    for (const [, k] of pics) {
      const f = this.affiner(lin, k, d, bruit);
      if (trouves.every(g => Math.abs(f - g) >= ecart)) { trouves.push(f); if (trouves.length === n) break; }
    }
    return trouves;
  }

  demoduler(x) {
    const [fm, fs] = this.frequences(), r = this.resteBit;
    const am = this.tm.traiter(x, fm, r), as = this.ts.traiter(x, fs, r);
    this.resteBit = (((r - x.length) % DECIM_BIT) + DECIM_BIT) % DECIM_BIT;
    this.decider(am, as);
    this.synchroniser();
  }

  /** ATC « optimale » : crête et plancher suivis pour chaque tonalité, décision pondérée. */
  decider(am, as) {
    const spb = this.spb, att = spb / 4, desc = spb * 16, plancher = spb * 48, env = this.env, bruit = this.bruit, dom = this.dom;
    for (let i = 0; i < am.length; i++) {
      this.nDom = Math.min(this.nDom + 1, ALT_TAU);
      const mDom = am[i] > ALT_RAPPORT * as[i], sDom = as[i] > ALT_RAPPORT * am[i];
      dom[0] += (mDom - dom[0]) / this.nDom;
      dom[1] += (sDom - dom[1]) / this.nDom;
      const cote = mDom ? 0 : sDom ? 1 : -1;
      const bascule = cote >= 0 && this.cote >= 0 && cote !== this.cote;
      this.bascules += (bascule - this.bascules) / this.nDom;
      if (cote >= 0) this.cote = cote;
      const a2 = [am[i], as[i]];
      for (let j = 0; j < 2; j++) {
        const a = a2[j];
        if (!this.amorce) env[j] = bruit[j] = a;
        env[j] += (a - env[j]) / (a > env[j] ? att : desc);
        bruit[j] += (a - bruit[j]) / (a < bruit[j] ? att : plancher);
      }
      this.amorce = true;
      const mc = Math.min(Math.max(am[i], bruit[0]), env[0]) - bruit[0];
      const sc = Math.min(Math.max(as[i], bruit[1]), env[1]) - bruit[1];
      const em = env[0] - bruit[0], es = env[1] - bruit[1];
      this.v.push(mc * em - sc * es - 0.25 * (em * em - es * es));
    }
    this.alternance = this.nDom >= ALT_TAU * 0.3 && dom[0] + dom[1] > ALT_TOTAL
      && Math.min(dom[0], dom[1]) > ALT_CHACUNE && this.bascules * TAUX_BIT >= ALT_BASCULES;
  }

  /** Décision moyennée sur la moitié centrale du bit (indice absolu). */
  moyenne(centre) {
    const a = Math.max(Math.round(centre - this.spb / 4) - this.base, 0), b = Math.round(centre + this.spb / 4) - this.base + 1;
    let s = 0, n = 0;
    for (let i = a; i < b && i < this.v.length; i++) { s += this.v[i]; n++; }
    return n ? s / n : 0;
  }

  /** Cherche le front mark → space du bit de départ, puis lit le caractère au milieu de ses bits. */
  synchroniser() {
    const spb = this.spb, v = this.v, fin = this.base + v.length;
    for (;;) {
      const i0 = Math.max(Math.ceil(this.pos), this.base + 1);
      if (i0 >= fin) break;
      let i = -1;
      for (let k = i0; k < fin; k++) if (v[k - 1 - this.base] > 0 && v[k - this.base] <= 0) { i = k; break; }
      if (i < 0) { this.pos = fin - 1; break; }
      const a = v[i - 1 - this.base], b = v[i - this.base];
      const t0 = a !== b ? i - 1 + a / (a - b) : i;       // instant du passage par zéro
      if (t0 + 6.75 * spb + 1 >= fin) { this.pos = i; break; }   // caractère pas encore entier
      if (this.moyenne(t0 + 0.5 * spb) >= 0) { this.pos = i + 1; continue; }   // faux départ
      let code = 0;
      for (let k = 1; k < 6; k++) if (this.moyenne(t0 + (k + 0.5) * spb) > 0) code |= 1 << (k - 1);
      if (this.moyenne(t0 + 6.5 * spb) <= 0) { this.erreurs++; this.pos = i + 1; continue; }   // arrêt manqué
      if (this.alternance && this.snr !== null && this.snr >= this.seuilDb) {
        const c = this.baudot.car(code);
        if (c) { this.texte.push(c); this.caracteres++; }
      }
      this.pos = t0 + 6.5 * spb;
    }
    const garde = Math.floor(this.pos - 2 * spb) - this.base;   // on oublie ce qui est déjà lu
    if (garde > 0) { this.v.splice(0, garde); this.base += garde; }
  }

  lireTexte() { return this.texte.splice(0).join(""); }
}

/** Une ligne de la réception multicanal : un décodeur calé sur une paire de tonalités. */
class Canal {
  constructor(centre, modele) {
    this.decodeur = new DecodeurRTTY(centre, modele.bauds, modele.shift);
    for (const cle of ["markHaut", "inverse", "usos", "seuilDb"]) this.decodeur[cle] = modele[cle];
    this.texte = ""; this.muet = 0; this.age = 0;
    this.vu = false;              // alternance et vrais caractères vus : la ligne s'affiche
  }
  get centre() { return this.decodeur.centre; }
  get actif() { const d = this.decodeur; return d.alternance && d.snr !== null && d.snr >= d.seuilDb; }
}

/** Jusqu'à MAX_CANAUX émissions RTTY décodées en même temps (audio à 8 kHz), comme Multicanal du module. */
export class Multicanal {
  constructor(principal) { this.principal = principal; this.canaux = []; this.n = 0; this.reglages = null; }

  cle() { const p = this.principal; return [p.bauds, p.shift, p.markHaut, p.inverse, p.usos, p.seuilDb]; }

  vider() { this.canaux = []; }

  traiter(x) {
    if (!x.length) return;
    const cle = this.cle();
    if (!this.reglages || cle.some((v, i) => v !== this.reglages[i])) {
      if (this.reglages && (cle[0] !== this.reglages[0] || cle[1] !== this.reglages[1])) this.canaux = [];
      else for (const c of this.canaux) c.decodeur.regler({ markHaut: cle[2], inverse: cle[3], usos: cle[4], seuilDb: cle[5] });
      this.reglages = cle;
    }
    const duree = x.length / TAUX;
    for (const c of this.canaux) {
      const d = c.decodeur;
      d.traiter(x, TAUX);
      c.texte = (c.texte + d.lireTexte()).slice(-400);
      c.muet = d.alternance ? 0 : c.muet + duree;
      c.age += duree;
      c.vu ||= d.alternance && d.caracteres >= 4 && d.caracteres > d.erreurs;
    }
    this.n += x.length;
    if (this.n >= TAUX) { this.n = 0; this.balayer(); }   // une recherche par seconde
  }

  balayer() {
    const p = this.principal, ecart = Math.max(p.bauds, p.shift / 2), garde = [];
    const ordre = [...this.canaux].sort((a, b) => (a.vu === b.vu ? 0 : a.vu ? -1 : 1) || b.texte.length - a.texte.length || a.muet - b.muet);
    for (const c of ordre) {
      const essaiRate = !c.vu && c.age > ESSAI_CANAL;
      if (!essaiRate && c.muet < OUBLI_CANAL && garde.every(g => Math.abs(c.centre - g.centre) >= ecart)) garde.push(c);
    }
    this.canaux = garde;
    for (const f of p.chercherTous()) {
      if (this.canaux.length >= 2 * MAX_CANAUX) break;   // lignes affichées + paires à l'essai
      if (this.canaux.every(c => Math.abs(f - c.centre) >= ecart)) this.canaux.push(new Canal(f, p));
    }
    this.canaux.sort((a, b) => a.centre - b.centre);
  }

  /** [centre Hz, actif, texte] de chaque ligne, de la plus grave à la plus aiguë. */
  lignes() { return this.canaux.filter(c => c.vu).slice(0, MAX_CANAUX).map(c => [c.centre, c.actif, c.texte]); }
}
