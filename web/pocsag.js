// SPDX-License-Identifier: MIT
// Décodeur POCSAG (radiomessagerie / bipeurs, FSK 512/1200/2400 bauds) : même algorithme que
// modules-a-telecharger/decodeur_pocsag.py de SDR Modulaire (voir sa documentation).
// Chaîne : IQ → NCO sur le VFO → décimation vers ~25 kHz → discriminateur FM → récupération
// d'horloge de Gardner → bits → synchro 0x7CD215D8 → trames de 16 mots → BCH(31,21) (2 erreurs).
import { FirComplexe, NCO, passeBas } from "./dsp.js?v=20261122-cw";

export const TAUX_CANAL = 25000;
export const SYNC = 0x7CD215D8 >>> 0;
export const IDLE = 0x7A89C197 >>> 0;
export const DEBITS = [512, 1200, 2400];
const OS = 16;                                 // suréchantillons par bit
export const NUMERIQUE = "0123456789*U -)(";
export const FONCTIONS = { 0: "numérique", 1: "tonalité", 2: "tonalité", 3: "texte" };

// Fréquences POCSAG courantes (Hz) : accès rapide depuis le panneau.
export const FREQUENCES = [
  [439_987_500, "DAPNET (radioamateur, 1200 Bd)"],
  [466_025_000, "e*Message / Alphapage"],
  [466_037_500, "e*Message"],
  [466_075_000, "e*Message / Operator"],
  [466_175_000, "e*Message / TAM"],
  [466_206_200, "e*Message / Infopage"],
  [466_231_200, "e*Message"],
  [448_425_000, "POCSAG (divers)"],
];

export const mhz = f => (f / 1e6).toFixed(4).replace(".", ",");

const popcount = n => { n >>>= 0; let c = 0; while (n) { n &= n - 1; c++; } return c; };
const pariteePaire = mot => (popcount(mot >>> 16) + popcount(mot & 0xFFFF)) % 2 === 0;

// ---------------------------------------------------------------- BCH(31,21) + parité
function syndrome(mot) {
  let reg = (mot >>> 1);                        // retire le bit de parité
  for (let i = 30; i >= 10; i--) if (reg & (1 << i)) reg ^= (0x769 << (i - 10));
  return reg & 0x3FF;
}

/** Corrige un mot de 32 bits (jusqu'à 2 erreurs) ; renvoie le mot corrigé (>>>0) ou null. */
export function corriger(mot) {
  mot >>>= 0;
  if (syndrome(mot) === 0 && pariteePaire(mot)) return mot;
  for (let i = 1; i < 32; i++) {
    if (syndrome((mot ^ (1 << i)) >>> 0) === 0) {
      const c = (mot ^ (1 << i)) >>> 0;
      return pariteePaire(c) ? c : (c ^ 1) >>> 0;
    }
  }
  for (let i = 1; i < 32; i++) {
    const si = syndrome((mot ^ (1 << i)) >>> 0);
    for (let j = i + 1; j < 32; j++) {
      if (si === syndrome((1 << j) >>> 0)) {
        const c = (mot ^ (1 << i) ^ (1 << j)) >>> 0;
        return pariteePaire(c) ? c : null;
      }
    }
  }
  if (syndrome(mot) === 0) return (mot ^ 1) >>> 0;
  return null;
}

// ---------------------------------------------------------------- lecture des charges
function chiffres(bits) {
  let out = "";
  for (let k = 0; k + 3 < bits.length; k += 4) {
    const v = bits[k] | (bits[k + 1] << 1) | (bits[k + 2] << 2) | (bits[k + 3] << 3);
    out += NUMERIQUE[v];
  }
  return out.replace(new RegExp("[0 ]+$"), "");
}

function texte(bits) {
  let out = "";
  for (let k = 0; k + 6 < bits.length; k += 7) {
    let c = 0;
    for (let b = 0; b < 7; b++) c |= bits[k + b] << b;
    if (c === 0) continue;
    out += (c >= 32 && c < 127) || c === 10 || c === 13 ? String.fromCharCode(c) : "·";
  }
  return out.replace(/\r/g, "\n").replace(/\s+$/, "");
}

class Message {
  constructor(ric, fonction) { this.ric = ric; this.fonction = fonction; this.bits = []; }
  ajouter(charge20) { for (let i = 0; i < 20; i++) this.bits.push((charge20 >>> (19 - i)) & 1); }
  final() {
    const t = this.fonction === 3 ? texte(this.bits) : "";
    const num = chiffres(this.bits);
    return { ric: this.ric, fonction: this.fonction, type: FONCTIONS[this.fonction] ?? "?",
      texte: t, numerique: num, message: this.fonction === 3 ? t : num };
  }
}

// ---------------------------------------------------------------- trameur
export class Trameur {
  constructor() {
    this.reg = 0; this.synchro = false; this.inverse = false;
    this.compte = 0; this.bitcompte = 0; this.courant = null; this.messages = []; this.erreurs = 0;
  }
  _clore() {
    if (this.courant && (this.courant.bits.length || this.courant.fonction !== 3))
      this.messages.push(this.courant.final());
    this.courant = null;
  }
  _estSynchro() {
    if (popcount((this.reg ^ SYNC) >>> 0) <= 2) { this.inverse = false; return true; }
    if (popcount(((~this.reg >>> 0) ^ SYNC) >>> 0) <= 2) { this.inverse = true; return true; }
    return false;
  }
  bit(b) {
    this.reg = (((this.reg << 1) | b) >>> 0);
    if (!this.synchro) {
      if (this._estSynchro()) { this.synchro = true; this.compte = 0; this.bitcompte = 0; }
      return;
    }
    if (++this.bitcompte < 32) return;
    this.bitcompte = 0;
    const trame = this.compte >> 1;
    this.compte++;
    if (this.compte >= 16) {
      this.synchro = false;
      if (this._estSynchro()) { this.synchro = true; this.compte = 0; }
    }
    const mot = corriger((this.reg ^ (this.inverse ? 0xFFFFFFFF : 0)) >>> 0);
    if (mot === null) { this.erreurs++; return; }
    if (mot === IDLE) { this._clore(); return; }
    const flag = (mot >>> 31) & 1, charge = (mot >>> 11) & 0xFFFFF;
    if (flag === 0) {
      this._clore();
      const champ = (charge >>> 2) & 0x3FFFF, fonction = charge & 3;
      this.courant = new Message((champ << 3) | trame, fonction);
    } else if (this.courant) this.courant.ajouter(charge);
  }
}

// ---------------------------------------------------------------- horloge de Gardner
class SliceurFSK {
  constructor(sps, emettre) {
    this.pas = sps / OS; this.emettre = emettre; this.dc = null;
    this.tampon = new Float64Array(1); this.phase = 0;
    this.r = new Float64Array(0); this.i = OS; this.prev = 0;
  }
  traiter(x) {
    if (!x.length) return;
    if (this.dc === null) this.dc = x[0];
    let dc = this.dc;
    for (let k = 0; k < x.length; k++) dc += 0.0008 * (x[k] - dc);
    this.dc = dc;
    const sig = new Float64Array(this.tampon.length + x.length);
    sig.set(this.tampon); for (let k = 0; k < x.length; k++) sig[this.tampon.length + k] = x[k] - dc;
    const n = Math.floor((sig.length - 1 - this.phase) / this.pas) + 1;
    if (n <= 0) { this.tampon = sig; return; }
    const rnouv = new Float64Array(n);
    let dernier = 0;
    for (let o = 0; o < n; o++) {
      const pos = this.phase + o * this.pas, j = Math.floor(pos), f = pos - j;
      rnouv[o] = sig[j] * (1 - f) + sig[j + 1] * f; dernier = pos;
    }
    const consomme = Math.floor(dernier);
    this.phase = dernier - consomme + this.pas;
    this.tampon = sig.slice(consomme);
    const vieux = this.r;
    this.r = new Float64Array(vieux.length + n); this.r.set(vieux); this.r.set(rnouv, vieux.length);
    const r = this.r;
    const interp = pos => { const k = Math.floor(pos), f = pos - k; return r[k] * (1 - f) + r[k + 1] * f; };
    let i = this.i, prev = this.prev;
    while (i + 1 < r.length) {
      const courant = interp(i), milieu = interp(i - OS / 2), err = milieu * (prev - courant);
      this.emettre(courant >= 0 ? 1 : 0);
      prev = courant;
      i += Math.min(OS + 1, Math.max(OS - 1, OS + 0.01 * err));
    }
    const garde = Math.floor(i) - OS;
    if (garde > 0) { this.r = r.slice(garde); i -= garde; }
    this.i = i; this.prev = prev;
  }
}

class Voie {
  constructor(bauds, fs) { this.trameur = new Trameur(); this.sliceur = new SliceurFSK(fs / bauds, b => this.trameur.bit(b)); }
  traiter(fm) { this.trameur.messages = []; this.sliceur.traiter(fm); return this.trameur.messages; }
}

// ---------------------------------------------------------------- moteur IQ → messages
export class MoteurPOCSAG {
  constructor(frequence, centre, taux, bauds) {
    this.frequence = frequence; this.taux = taux;
    this.dansBande = Math.abs(frequence - centre) < 0.45 * taux;
    this.niveau = null;
    this.nco = new NCO(taux); this.nco.freq = frequence - centre;
    const d = Math.max(1, Math.floor(taux / TAUX_CANAL));
    this.fs = taux / d;
    this.dec = d > 1 ? new FirComplexe(passeBas(taux, Math.min(0.45 * this.fs, 7000), Math.min(6 * d + 1, 513) | 1), d) : null;
    this.pr = 1; this.pi = 0;
    this.voies = (bauds ? [bauds] : DEBITS).map(b => new Voie(b, this.fs));
  }
  traiter(re, im) {
    if (!this.dansBande) return [];
    let [a, b] = this.nco.melanger(re, im);
    if (this.dec) [a, b] = this.dec.traiter(a, b);
    if (a.length < 2) return [];
    const fm = new Float64Array(a.length);
    let pr = this.pr, pi = this.pi, p = 0;
    for (let k = 0; k < a.length; k++) {
      const cr = a[k], ci = b[k];
      // cr+jci multiplié par le conjugué du précédent (pr−jpi), puis angle
      const zr = cr * pr + ci * pi, zi = ci * pr - cr * pi;
      fm[k] = Math.atan2(zi, zr);
      pr = cr; pi = ci; p += cr * cr + ci * ci;
    }
    this.pr = pr; this.pi = pi;
    this.niveau = 10 * Math.log10(p / a.length + 1e-20);
    const sortie = [];
    for (const v of this.voies) for (const m of v.traiter(fm)) sortie.push(m);
    return sortie;
  }
}

export function texteMessage(m) {
  const t = (m.message || "").replace(/\n/g, " ");
  const base = `RIC ${m.ric}  [${m.type}]`;
  return t ? `${base}  ${t}` : base;
}

// ---------------------------------------------------------------- encodeur (essais seulement)
function coderMot(flag, charge) {
  let bch = (((flag & 1) << 30) | ((charge & 0xFFFFF) << 10)) >>> 0, reg = bch;
  for (let i = 30; i >= 10; i--) if (reg & (1 << i)) reg ^= (0x769 << (i - 10));
  const mot = (bch | (reg & 0x3FF)) >>> 0;
  const m1 = (mot << 1) >>> 0;
  return (m1 | (pariteePaire(m1) ? 0 : 1)) >>> 0;
}
export const coderAdresse = (ric, fonction) => coderMot(0, ((((ric >>> 3) & 0x3FFFF) << 2) | (fonction & 3)) >>> 0);
export const coderMessage = bits20 => coderMot(1, bits20 & 0xFFFFF);

/** Suite de bits (0/1) d'un ou plusieurs messages [ric, fonction, texte], pour les essais. */
export function coderFlux(messages, bauds = 1200, preambule = 576) {
  const bits = [];
  for (let i = 0; i < preambule; i++) bits.push((i & 1) ^ 1);
  for (const [ric, fonction, txt] of messages) {
    for (let i = 0; i < 32; i++) bits.push((SYNC >>> (31 - i)) & 1);
    const mots = [];
    for (let t = 0; t < (ric & 7); t++) mots.push(IDLE, IDLE);
    mots.push(coderAdresse(ric, fonction));
    const charge = [];
    if (fonction === 3) {
      for (const c of txt) { const o = c.charCodeAt(0) & 0x7F; for (let b = 0; b < 7; b++) charge.push((o >> b) & 1); }
    } else {
      for (const ch of txt) { const v = NUMERIQUE.indexOf(ch) >= 0 ? NUMERIQUE.indexOf(ch) : 2; for (let b = 0; b < 4; b++) charge.push((v >> b) & 1); }
    }
    for (let k = 0; k < charge.length; k += 20) {
      let m = 0; for (let b = 0; b < 20; b++) m = (m << 1) | (charge[k + b] ?? 0);
      mots.push(coderMessage(m >>> 0));
    }
    while (mots.length % 16 !== 0) mots.push(IDLE);
    for (const m of mots) for (let i = 0; i < 32; i++) bits.push((m >>> (31 - i)) & 1);
  }
  return bits;
}
