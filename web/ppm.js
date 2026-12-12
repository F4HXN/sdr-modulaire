// SPDX-License-Identifier: MIT
// Correction PPM pour SDR Web : même calcul que modules-a-telecharger/correction_ppm.py de SDR Modulaire.
//  - Sur la fréquence écoutée : fréquence moyenne du canal (±7 kHz) pendant que le signal dépasse de 10 dB
//    le bruit mesuré à côté (25 à 90 kHz du VFO) ; l'écart à la fréquence affichée donne l'erreur.
//  - Test 4G : chaque symbole 4G répète sa fin à son début (préfixe cyclique) ; la rotation de phase entre
//    les deux, séparés de 128 échantillons à 1,92 MS/s (1/15000 s), donne l'écart, à 15 kHz près.
//    Plusieurs relais à des fréquences différentes lèvent ce repli. Rien n'est décodé.
// Sans DOM : s'essaie sous Node (tests/test_correction_ppm_web.py compare avec la version Python).

import { FirComplexe, NCO, passeBas, FFT } from "./dsp.js?v=20261122-cw";

// ------------------------------------------------------------------ test 4G
export const FS_4G = 1_920_000;                               // 128 échantillons = 1/15000 s
export const FREQS_4G = [816e6, 783e6, 796e6, 806e6, 768e6];  // centres des canaux 4G (France)
export const BLOC_4G = FS_4G / 20;                            // 50 ms = 100 créneaux de 0,5 ms
export const DUREE_4G = 1.0;                                  // s d'écoute par fréquence
const ACCORD = 0.6;                                           // ppm : écart maxi entre deux mesures retenues

// Début des préfixes cycliques dans un créneau de 960 échantillons : 7 symboles, préfixe de 10 puis 9 éch.
const MASQUE = (() => {
  const pos = []; let p = 0;
  for (let k = 0; k < 7; k++) { const n = k === 0 ? 10 : 9; for (let i = 0; i < n; i++) pos.push(p + i); p += n + 128; }
  return pos;
})();

/** [écart en Hz, qualité, constance] du signal 4G (re, im à 1,92 MS/s) ; constance ~1 = 4G bien reçue. */
export function mesure4g(re, im) {
  const N = re.length;
  if (N < BLOC_4G + 128) return [0, 0, 0];
  let mr = 0, mi = 0;
  for (let k = 0; k < N; k++) { mr += re[k]; mi += im[k]; }
  mr /= N; mi /= N;
  const xr = new Float64Array(N), xi = new Float64Array(N);
  for (let k = 0; k < N; k++) { xr[k] = re[k] - mr; xi[k] = im[k] - mi; }
  let sr = 0, si = 0, a = 0, c = 0, n = 0;
  const rr = new Float64Array(960), ri = new Float64Array(960);
  for (let i = 0; i + BLOC_4G + 128 <= N; i += BLOC_4G) {
    rr.fill(0); ri.fill(0);
    let e = 0;
    for (let k = 0; k < BLOC_4G; k++) {                       // v·conj(u), replié sur un créneau de 960
      const ur = xr[i + k], ui = xi[i + k], vr = xr[i + 128 + k], vi = xi[i + 128 + k], j = k % 960;
      rr[j] += vr * ur + vi * ui; ri[j] += vi * ur - vr * ui;
      e += ur * ur + ui * ui;
    }
    let moyr = 0, moyi = 0;
    for (let j = 0; j < 960; j++) { moyr += rr[j]; moyi += ri[j]; }
    moyr /= 960; moyi /= 960;
    for (let j = 0; j < 960; j++) { rr[j] -= moyr; ri[j] -= moyi; }     // une porteuse fixe s'ajoute partout
    let meilleur = -1, zr = 0, zi = 0;                        // corrélation circulaire avec les préfixes
    for (let j = 0; j < 960; j++) {
      let tr = 0, ti = 0;
      for (const p of MASQUE) { const q = (p + j) % 960; tr += rr[q]; ti += ri[q]; }
      const m = tr * tr + ti * ti;
      if (m > meilleur) { meilleur = m; zr = tr; zi = ti; }
    }
    e = e / BLOC_4G * 6400 + 1e-12;
    const az = Math.hypot(zr, zi) / e;
    sr += zr / e; si += zi / e; a += az; c += az; n++;
  }
  if (!n) return [0, 0, 0];
  return [Math.atan2(si, sr) * FS_4G / (2 * Math.PI * 128), c / n, Math.hypot(sr, si) / a];
}

export const bonne4g = (q, k) => q > 0.06 && k > 0.9;

/** Erreur de la clé (liste de valeurs en ppm qui s'accordent) d'après les écarts 4G {fréquence: écart en Hz}.
 *  Chaque relais propose trois valeurs (écart, ±15 kHz) ; seule la bonne hypothèse met les relais d'accord.
 *  Groupe gardé : un relais au plus par fréquence, le plus nombreux, puis le plus serré, puis le moins replié. */
export function resoudre(mesures, ppm) {
  const cands = [];
  for (const [f, d] of mesures) for (const k of [-1, 0, 1]) cands.push([f, k, ppm - (d + k * 15_000) / f * 1e6]);
  let meilleur = [], cle = null;
  for (const [, , v] of cands) {
    const parF = new Map();
    for (const [f, k, w] of cands) {
      if (Math.abs(w - v) <= ACCORD / 2 && (!parF.has(f) || Math.abs(w - v) < Math.abs(parF.get(f)[1] - v))) parF.set(f, [k, w]);
    }
    const vals = [...parF.values()].map(x => x[1]);
    const c = [vals.length, -(Math.max(...vals) - Math.min(...vals)), -[...parF.values()].reduce((s, x) => s + Math.abs(x[0]), 0)];
    const mieux = cle === null || c[0] > cle[0] || (c[0] === cle[0] && (c[1] > cle[1] || (c[1] === cle[1] && c[2] > cle[2])));
    if (mieux) { meilleur = vals; cle = c; }
  }
  return meilleur;
}

export const mediane = v => { const s = [...v].sort((a, b) => a - b), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
export const fmtPpm = (x, d = 2) => (x >= 0 ? "+" : "") + x.toFixed(d).replace(".", ",");

// ------------------------------------------------------------------ mesure sur la fréquence écoutée
export const TAUX_PPM = 48_000;
const INTER = 240_000;

export class MesureEcart {
  constructor() { this.cle = ""; this.reinitialiser(); }
  reinitialiser() { this.sr = 0; this.si = 0; this.poids = 0; this.duree = 0; this.t = 0; this.snr = null; }

  /** Bloc IQ (re, im au taux de la clé), fréquence écoutée f, correction actuelle ppm. Faux si f hors de la bande. */
  traiter(re, im, centre, taux, f, ppm, maintenant = 0) {
    if (Math.abs(f - centre) + 8_000 >= 0.42 * taux) { this.bande = null; return false; }
    if (!this.bande || this.bande !== `${centre}/${taux}`) {
      this.bande = `${centre}/${taux}`;
      const d1 = Math.round(taux / INTER), d2 = INTER / TAUX_PPM;
      this.nco = new NCO(taux);
      this.etage1 = new FirComplexe(passeBas(taux, 0.42 * INTER, d1 * 8 + 1), d1);
      this.etage2 = new FirComplexe(passeBas(INTER, 8_000, d2 * 40 + 1), d2);   // plat jusqu'à ~6 kHz
      this.pr = 0; this.pi = 0;
      this.fft = this.fft || new FFT(1024);
    }
    const cle = `${Math.round(f)}/${ppm}`;
    if (cle !== this.cle) { this.cle = cle; this.reinitialiser(); }   // autre fréquence ou autre ppm : on recommence
    this.nco.freq = f - centre;
    const [yr, yi] = this.etage1.traiter(...this.nco.melanger(re, im));
    const [zr, zi] = this.etage2.traiter(yr, yi);
    const n = 1024;
    if (yr.length < n || !zr.length) return true;
    // densité spectrale à 240 kHz : canal (|f| < 6 kHz) contre bruit à côté (25 à 90 kHz, médiane)
    const psd = new Float64Array(n);
    let blocs = 0;
    for (let d = 0; d + n <= yr.length; d += n, blocs++) {
      const db = this.fft.spectre(yr, yi, d);
      for (let i = 0; i < n; i++) psd[i] += 10 ** (db[i] / 10);
    }
    let canal = 0, nc = 0; const loin = [];
    for (let i = 0; i < n; i++) {
      const fr = Math.abs((i - n / 2) * INTER / n), p = psd[i] / blocs;
      if (fr < 6_000) { canal += p; nc++; } else if (fr > 25_000 && fr < Math.min(90_000, 0.42 * INTER)) loin.push(p);
    }
    canal /= nc;
    const bruit = loin.length ? mediane(loin) : canal;
    const snr = 10 * Math.log10(canal / Math.max(bruit, 1e-30));
    this.snr = snr;
    if (snr > 10) {
      let ar = 0, ai = 0, p = 0, pr = this.pr, pi = this.pi;
      for (let k = 0; k < zr.length; k++) {
        const a = zr[k], b = zi[k];
        ar += a * pr + b * pi; ai += b * pr - a * pi;          // z[k]·conj(z[k-1])
        p += a * a + b * b; pr = a; pi = b;
      }
      p = p / zr.length + 1e-30;
      this.sr = this.sr * 0.97 + ar / p; this.si = this.si * 0.97 + ai / p;
      this.poids = this.poids * 0.97 + zr.length;
      this.duree += zr.length / TAUX_PPM;
      this.t = maintenant;
    }
    this.pr = zr[zr.length - 1]; this.pi = zi[zi.length - 1];
    return true;
  }

  /** [écart en Hz, secondes de signal], ou null tant qu'il n'y a pas 1 s de signal. */
  ecart() {
    if (this.duree < 1 || (this.sr === 0 && this.si === 0)) return null;
    return [Math.atan2(this.si, this.sr) * TAUX_PPM / (2 * Math.PI), this.duree];
  }
}
