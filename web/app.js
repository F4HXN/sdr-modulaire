// SPDX-License-Identifier: MIT
// SDR Web : récepteur SDR dans le navigateur (WebUSB), version web de SDR Modulaire.

import { Chaine, FFT, octetsVersIQ, TAUX, MODES, LARGEURS, TAUX_AUDIO } from "./dsp.js?v=20261122-cw";
import { CleRtlSdr } from "./rtlsdr.js?v=20261211-faq";
import { SourceSimulation } from "./simulation.js?v=20261122-niveau";
import { MODULES, CorrectionPPM } from "./modules.js?v=20261219-rtty-multi";

const $ = s => document.querySelector(s);
const PAS = [1, 10, 100, 1000, 2500, 5000, 6250, 8330, 10000, 12500, 25000, 100000, 1000000];
const TAILLE_FFT = 2048;

// ---------------------------------------------------------------- réglages persistants
const DEFAUT = { centre: 145_300_000, decalage: 200_000, taux: 960000, mode: "NFM", largeurs: {}, gain: null, ppm: 0,
  agc: true, direct: 0, convertisseur: 0, squelch: -120, volume: 0.5, pas: 12500, moyennage: 0.6, min: -100, max: -20, zoom: 0, modules: ["S-mètre"] };
const R = Object.assign({}, DEFAUT, JSON.parse(localStorage.getItem("sdr-web") || "{}"));
// Modules renommés : repris sous leur nouveau nom, avec leurs réglages (clés sdr-web/<nom>/…).
const ANCIENS_NOMS = {};
R.modules = R.modules.map(n => ANCIENS_NOMS[n] ?? n);
for (const [ancien, nouveau] of Object.entries(ANCIENS_NOMS)) {
  for (const cle of Object.keys(localStorage)) {
    if (!cle.startsWith(`sdr-web/${ancien}/`)) continue;
    const neuve = `sdr-web/${nouveau}/` + cle.slice(`sdr-web/${ancien}/`.length);
    if (localStorage.getItem(neuve) === null) localStorage.setItem(neuve, localStorage.getItem(cle));
    localStorage.removeItem(cle);
  }
}
const sauver = () => localStorage.setItem("sdr-web", JSON.stringify(R));
addEventListener("beforeunload", sauver);
const frequence = () => R.centre + R.decalage;
/** Modes du récepteur : ceux de la démodulation. */
const MODES_RECEPTEUR = [...MODES];
const demodulation = m => m;
if (!MODES_RECEPTEUR.includes(R.mode)) R.mode = "NFM";   // mode retenu qui n'existe plus
const largeur = () => R.largeurs[R.mode] || LARGEURS[demodulation(R.mode)];

// ---------------------------------------------------------------- bus des modules
const abonnes = { niveau: new Set(), audio: new Set(), iq: new Set(), vfo: new Set(), fm: new Set() };
function publier(sujet, ...args) {
  for (const f of [...abonnes[sujet]]) {
    try { f(...args); } catch (e) { console.error(e); const m = f.module; if (m === outilPpm) { fermerOutilPpm(); statut(`Mesure de l'erreur de la clé arrêtée après une erreur : ${e.message}`); } else if (m) { retirerModule(m.nom); statut(`Module « ${m.nom} » retiré après une erreur : ${e.message}`); } }
  }
}

// ---------------------------------------------------------------- moteur
let source = null, chaine = null, fft = null, audio = null, sortie = null, minuterie = null;
let modulesRemis = false;   // vrai une fois les modules de la dernière visite remis (voir la fin du fichier)
const etatDC = { dr: 0, di: 0 };
let moyenne = null, dernierSpectre = null;

// Zoom en fréquence : R.zoom = largeur affichée en Hz (0 = toute la bande). La FFT grandit avec le zoom
// (jusqu'à 65 536 points) pour garder le détail ; on n'affiche que la fenêtre [vue.a, vue.b] (Hz, par rapport
// au centre de la clé). La vue reste fixe pendant l'accord et se recentre si le VFO approche de son bord.
const ZOOMS = [0, 1_000_000, 500_000, 200_000, 100_000, 50_000, 20_000];
const vue = { a: 0, b: 0, centre: 0, surSignal: false };   // surSignal : canal choisi, « Toute la bande » centrée sur le VFO
function tailleFFT(bloc) {
  if (!R.zoom || R.zoom >= R.taux) return TAILLE_FFT;
  let n = TAILLE_FFT; const voulu = TAILLE_FFT * R.taux / R.zoom;
  while (n < voulu && n * 2 <= Math.min(65536, bloc)) n *= 2;
  return n;
}
function majVue(recentrer = false) {
  const large = !R.zoom || R.zoom >= R.taux, l = large ? R.taux : R.zoom, demi = R.taux / 2 - l / 2;
  const avant = vue.centre;
  if (large) vue.centre = vue.surSignal ? DECALAGE_VFO * R.taux : 0;
  else if (recentrer || R.decalage < vue.a + 0.1 * l || R.decalage > vue.b - 0.1 * l) vue.centre = Math.max(-demi, Math.min(demi, R.decalage));
  vue.a = vue.centre - l / 2; vue.b = vue.centre + l / 2;
  return vue.centre !== avant;
}

// Confirmation d'ouverture de la clé : au premier bloc d'échantillons reçu, ou erreur au bout de 3 s.
let attenteEchantillons = null;
const nomCle = () => { const i = source?.infos?.() || {}; return [i.modele || "clé RTL-SDR", i.tuner && `tuner ${i.tuner}`].filter(Boolean).join(", "); };
// Saturation : part des échantillons bruts à 0 ou 255 (la clé écrête), comptée en continu.
const SEUIL_SATURATION = 1e-4;            // au-delà de 0,01 % d'échantillons écrêtés, le gain est trop fort
const compteSat = { n: 0, sat: 0 }, mesureSat = { n: 0, sat: 0 };
let tauxSat = 0;
// Débit réellement reçu de la clé, comparé au taux demandé (diagnostic : échantillons perdus en USB).
const debit = { octets: 0, historique: [], debut: 0 };
setInterval(() => {
  debit.historique.push([performance.now(), debit.octets]);
  if (debit.historique.length > 6) debit.historique.shift();
}, 1000);
function debitRecu() {
  const h = debit.historique; if (h.length < 2 || !source) return null;
  const [t0, o0] = h[0], [t1, o1] = h[h.length - 1];
  return t1 > t0 ? (o1 - o0) / 2 / ((t1 - t0) / 1000) / R.taux : null;
}
function traiterBloc(octets) {
  debit.octets += octets.length;
  if (attenteEchantillons) {
    debit.debut = performance.now();
    clearTimeout(attenteEchantillons); attenteEchantillons = null; statut(`✓ Clé ouverte, réception en cours : ${nomCle()}.`); $("#statut").className = "ok";
    setTimeout(echelleAuto, 1500);        // niveaux du spectre et de la chute d'eau calés sur ce que reçoit la clé
  }
  let s = 0;
  for (let k = 0; k < octets.length; k++) { const v = octets[k]; if (v === 0 || v === 255) s++; }
  compteSat.n += octets.length; compteSat.sat += s; mesureSat.n += octets.length; mesureSat.sat += s;
  const [ir, ii] = octetsVersIQ(octets, etatDC);
  const nFFT = tailleFFT(ir.length);
  if (!fft || fft.n !== nFFT) { fft = new FFT(nFFT); moyenne = null; }
  if (ir.length >= fft.n) {
    const db = fft.spectre(ir, ii, 0);
    if (fft.n !== TAILLE_FFT) {          // même plancher de bruit à l'écran quelle que soit la taille de la FFT
      const k = 10 * Math.log10(fft.n / TAILLE_FFT); for (let i = 0; i < db.length; i++) db[i] += k;
    }
    if (!moyenne || moyenne.length !== db.length) moyenne = db;
    else { const a = R.moyennage; for (let k = 0; k < db.length; k++) moyenne[k] = a * moyenne[k] + (1 - a) * db[k]; }
    dernierSpectre = moyenne;
  }
  if (abonnes.iq.size) publier("iq", ir, ii, R.centre, R.taux);
  chaine.agcActif = R.agc; chaine.squelch = R.squelch;
  const surMultiplex = abonnes.fm.size ? multiplex => {
    const resultat = {};
    publier("fm", multiplex, resultat);
    return resultat.stereo;
  } : null;
  const a = chaine.traiter(ir, ii, R.decalage, surMultiplex);
  publier("niveau", chaine.niveau, chaine.modulation);
  publier("audio", a, TAUX_AUDIO);
  if (sortie && !sonCoupe.size) {
    const canaux = (chaine.stereo || [a]).map(canal => Float32Array.from(canal, x => x * R.volume));
    sortie.port.postMessage(canaux, canaux.map(canal => canal.buffer));
  }
}

async function demarrerAudio() {
  if (!audio) {
    audio = new AudioContext({ sampleRate: TAUX_AUDIO });
    await audio.audioWorklet.addModule("sdr-web/audio.js?v=20261121-fm-stereo");
    sortie = new AudioWorkletNode(audio, "sortie-sdr", { outputChannelCount: [2] });
    sortie.connect(audio.destination);
  }
  if (audio.state === "suspended") await audio.resume();
}

// usb : clé déjà autorisée (relance sans redemander) ; objet : source fournie par un module (fichier IQ)
async function demarrer(type, usb = null, objet = null) {
  await arreter();
  try {
    await demarrerAudio();
    source = type === "fichier" ? objet : type === "cle" ? (usb ? new CleRtlSdr(usb) : await CleRtlSdr.choisir()) : new SourceSimulation();
    statut(type === "cle" ? "Ouverture de la clé…" : type === "fichier" ? `Relecture : ${objet.fichier?.name ?? objet.nom}` : "Source simulée");
    await source.ouvrir(R.taux, R.centre + R.convertisseur);
    if (source.reglerDirect && R.direct) await source.reglerDirect(R.direct);
    if (source.reglerPpm) await source.reglerPpm(R.ppm);
    if (source.reglerGain && R.gain !== null) await source.reglerGain(R.gain);
  } catch (e) {
    const cle = type === "cle" && source;
    if (cle?.tuner) signalerPresence({ ev: "refus", t: cle.tuner, k: typeCle(cle) });   // tuner non géré
    source = null; majEtat();
    if (e.name === "NotFoundError") statut("Aucune clé choisie.");
    else erreur(cle ? `✗ La clé n'a pas pu être ouverte : ${e.message}` : e.message);
    return;
  }
  chaine = new Chaine(R.taux); chaine.regler(demodulation(R.mode), largeur());
  fft = new FFT(TAILLE_FFT); moyenne = null;
  const bloc = R.taux / 20;   // 50 ms
  if (source instanceof SourceSimulation) minuterie = setInterval(() => traiterBloc(source.lire(bloc)), 50);
  else if (type === "fichier") {
    source.surErreur = e => { erreur("Relecture interrompue : " + e.message); arreter(); };
    source.demarrerLecture(Math.ceil((bloc * 2) / 512) * 512, traiterBloc);
  } else {
    source.surErreur = e => { erreur("Lecture interrompue : " + e.message); arreter(); };
    statut(`Clé ouverte (${nomCle()}), en attente des échantillons…`);
    clearTimeout(attenteEchantillons);
    attenteEchantillons = setTimeout(() => {
      attenteEchantillons = null;
      erreur("✗ La clé est ouverte mais n'envoie aucun échantillon : débranchez-la, rebranchez-la puis cliquez à nouveau sur « Connecter la clé ».");
    }, 3000);
    source.demarrerLecture(Math.ceil((bloc * 2) / 512) * 512, traiterBloc);
  }
  afficherMateriel(); majEtat(); majVfo();
  if (source instanceof CleRtlSdr) signalerPresence({ ev: "branche" });
}

async function arreter() {
  clearInterval(minuterie); minuterie = null;
  clearTimeout(attenteEchantillons); attenteEchantillons = null;
  const s = source; source = null;
  effacerSpectre();
  if (s) await s.fermer();
  majEtat();
}

let enAccord = Promise.resolve();
function accorderCentre(c) {      // les réglages de la clé passent l'un après l'autre
  R.centre = c;   // fréquence affichée ; la clé, elle, reçoit c + décalage du convertisseur
  if (source?.reglerFrequence) enAccord = enAccord.then(() => source?.reglerFrequence(c + R.convertisseur)).catch(e => erreur(e.message));
  else source?.regler?.(c);
  effacerSpectre();
}

// ---------------------------------------------------------------- accord
// Le VFO est placé à 10 % de la bande à droite du centre de la clé : il évite le pic de la composante continue.
const DECALAGE_VFO = 0.1;
/** Canal choisi (mémoire) : signal au milieu du spectre et de la chute d'eau. La clé est accordée pour que le
 *  VFO tombe à sa place habituelle (DECALAGE_VFO), et la vue « Toute la bande » est décalée d'autant
 *  (la bande de droite, hors réception, reste sombre) ; avec un zoom, la vue est recentrée sur le VFO. */
function centrerSignal() {
  const f = frequence();
  if (!source?.centreFixe && Math.abs(R.decalage - DECALAGE_VFO * R.taux) > 1) { accorderCentre(f - R.taux * DECALAGE_VFO); R.decalage = f - R.centre; majVfo(); }
  vue.surSignal = !source?.centreFixe;
  if (majVue(true)) effacerChute();
}
function reglerFrequence(f, recentrer = true) {
  const [a, b] = source?.centreFixe   // relecture d'un fichier : centre imposé, le VFO reste dans la bande enregistrée
    ? [R.centre + R.convertisseur - R.taux * 0.46, R.centre + R.convertisseur + R.taux * 0.46]
    : source?.plage || [22e6, 1100e6];   // plage de la clé, ramenée à l'affichage
  if (source?.centreFixe) recentrer = false;
  const mini = Math.max(0, a - R.convertisseur), maxi = b - R.convertisseur;
  f = Math.round(Math.max(mini, Math.min(maxi, f)));
  const marge = R.taux * 0.4;
  if (recentrer && Math.abs(f - R.centre) > marge) accorderCentre(f - R.taux * DECALAGE_VFO);
  R.decalage = f - R.centre;
  majVfo();
}
function reglerMode(m) {
  if (!MODES_RECEPTEUR.includes(m)) return;
  R.mode = m; $("#mode").value = m; $("#largeur").value = largeur();
  chaine?.regler(demodulation(R.mode), largeur()); majVfo();
}
const pas = n => reglerFrequence(Math.round(frequence() / R.pas) * R.pas + n * R.pas);

async function accorderReception(f, mode, taux, gain) {
  await enAccord.catch(() => {});
  const ancienneSource = source;
  if (ancienneSource?.centreFixe) {
    if (R.taux < taux || Math.abs(f - R.centre) > R.taux * 0.3) {
      erreur("Cette relecture IQ ne couvre pas la fréquence et le débit demandés.");
      return false;
    }
    reglerMode(mode);
    reglerFrequence(f, false);
    return true;
  }
  const centre = f - taux / 10;
  const plage = ancienneSource?.plageTuner;
  if (plage && (centre < plage[0] || centre > plage[1])) {
    erreur("Cette fréquence est hors de la plage du tuner.");
    return false;
  }
  if (ancienneSource && R.taux === taux && !R.direct && !R.convertisseur &&
      R.centre === centre && frequence() === f && R.gain === gain) {
    reglerMode(mode);
    return true;
  }
  Object.assign(R, { centre, decalage: f - centre, taux, gain, direct: 0, convertisseur: 0 });
  $("#taux").value = taux;
  $("#hf").value = "0";
  $("#conv").value = "0";
  $("#gain-auto").checked = gain === null;
  remplirZoom();
  reglerMode(mode);
  if (!ancienneSource) {
    statut(`Réglé sur ${f / 1e6} MHz. Branchez la clé puis cliquez sur « Connecter la clé ».`);
    return true;
  }
  // La source redémarre avec ses nouveaux réglages, sans repasser par la fréquence HF précédente.
  await demarrer(ancienneSource instanceof SourceSimulation ? "sim" : "cle", ancienneSource.usb);
  return !!source;
}

// ---------------------------------------------------------------- annonces vocales
const boutonAnnonces = $("#b-annonces");
const AudioAnnonces = window.AudioContext || window.webkitAudioContext;
const voix = window.speechSynthesis;
const prononciations = [
  [/\bADS[ -]?B\b/gi, "a dé esse bé"],
  [/\bFT([48])\b/gi, (_, chiffre) => `effe té ${chiffre === "8" ? "huit" : "quatre"}`],
  [/\bCQ\b/g, "cé ku"],
  [/\bUTC\b/g, "u té cé"],
  [/\bVit\.(?=\s*\()/gi, "Vitesse"],
  [/\bAlt\.(?=\s*\()/gi, "Altitude"],
  [/\bADS[ -]?C\b/gi, "a dé esse cé"],
  [/\bMHz\b/g, "mégahertz"],
  [/\bkHz\b/g, "kilohertz"],
  [/\bHz\b/g, "hertz"],
  [/\bdB(?:FS)?\b/gi, "décibels"],
  [/\bNM\b/g, "milles nautiques"],
  [/\bft\b/g, "pieds"],
  [/\bkt\b/g, "nœuds"],
];
let voixSiteActive = false, annoncesAuto = false, dernierAccordAnnonce, audioAnnonces, banqueAnnonces;
const annoncesAutomatiques = () => voixSiteActive && annoncesAuto;
let lectureAnnonce = null;
const fileAnnonces = [];

function chargerAnnonces() {
  audioAnnonces ??= new AudioAnnonces();
  const reprise = audioAnnonces.resume();
  banqueAnnonces ??= Promise.all([
    fetch("/sdr-web/annonces/fr-adsb-metrique.json").then(rep => {
      if (!rep.ok) throw new Error("Index audio indisponible");
      return rep.json();
    }),
    fetch("/sdr-web/annonces/fr-adsb-metrique.mp3").then(rep => {
      if (!rep.ok) throw new Error("Voix française indisponible");
      return rep.arrayBuffer();
    }).then(octets => audioAnnonces.decodeAudioData(octets)),
  ]).catch(e => { banqueAnnonces = undefined; throw e; });
  return Promise.all([reprise, banqueAnnonces]).then(([, banque]) => banque);
}

function actualiserLectureModules() {
  document.querySelectorAll(".lire-module").forEach(actualiserBoutonLecture);
}

function actualiserBoutonLecture(bouton) {
  bouton.disabled = !voixSiteActive;
  bouton.parentElement.hidden = !voixSiteActive;
}

function actualiserAnnoncesAutomatiques() {
  const active = annoncesAutomatiques();
  boutonAnnonces.setAttribute("aria-pressed", String(active));
  boutonAnnonces.textContent = active ? "🔊" : "🔇";
  boutonAnnonces.title = active ? "Couper les annonces automatiques" : "Activer les annonces automatiques";
  if (!active) {
    for (let i = fileAnnonces.length - 1; i >= 0; i--) {
      if (!fileAnnonces[i].info && !fileAnnonces[i].module) fileAnnonces.splice(i, 1);
    }
    if (lectureAnnonce && !lectureAnnonce.info && !lectureAnnonce.module) interrompreAnnonce();
    dernierAccordAnnonce = undefined;
    lancerAnnonce();
    return;
  }
  // Sur une nouvelle page, le navigateur peut attendre un premier geste avant de jouer un son.
  if (AudioAnnonces) {
    try {
      chargerAnnonces().then(() => lancerAnnonce()).catch(erreurAnnonces);
    } catch (e) { erreurAnnonces(e); }
  }
}

function reglerSynthese(active) {
  voixSiteActive = active;
  boutonAnnonces.hidden = !active;
  actualiserLectureModules();
  for (const module of actifs.values()) module.actualiserVoix?.(active);
  if (!active) {
    annoncesAuto = false;
    fileAnnonces.length = 0;
    interrompreAnnonce();
  }
  actualiserAnnoncesAutomatiques();
}

function erreurAnnonces(e) {
  if (!annoncesAutomatiques()) return;
  banqueAnnonces = undefined;
  for (let i = fileAnnonces.length - 1; i >= 0; i--) {
    if (fileAnnonces[i].type !== "donnees") fileAnnonces.splice(i, 1);
  }
  if (lectureAnnonce?.type === "accord" || lectureAnnonce?.type === "module") interrompreAnnonce();
  dernierAccordAnnonce = undefined;
  lancerAnnonce();
  erreur(`Annonces vocales indisponibles : ${e.message}`);
}

boutonAnnonces.disabled = !AudioAnnonces;
boutonAnnonces.onclick = () => {
  if (!voixSiteActive) return;
  annoncesAuto = !annoncesAuto;
  actualiserAnnoncesAutomatiques();
};
document.addEventListener("synthese-vocale", e => reglerSynthese(e.detail));

function interrompreAnnonce() {
  const lecture = lectureAnnonce;
  lectureAnnonce = null;
  if (lecture) lecture.arreter?.();
}

async function lancerAnnonce() {
  if (!voixSiteActive || lectureAnnonce || (!fileAnnonces.length && (!annoncesAutomatiques() || !banqueAnnonces))) return;
  const lecture = fileAnnonces.shift() || { type: "accord" };
  if (lecture.type === "accord" && dernierAccordAnnonce === `${Math.round(frequence())}:${R.mode}`) return;
  lectureAnnonce = lecture;
  const suite = () => {
    if (lectureAnnonce !== lecture) return;
    lectureAnnonce = null;
    lancerAnnonce();
  };
  try {
    if (lecture.type === "donnees") {
      await lireTexteModule(lecture, suite);
      return;
    }
    const [index, audio] = await banqueAnnonces;
    if (lectureAnnonce !== lecture) return;
    let cles = lecture.cles;
    if (lecture.type === "accord") {
      const f = Math.round(frequence());
      cles = [...String(f), R.mode];
      dernierAccordAnnonce = `${f}:${R.mode}`;
    }
    let debut = audioAnnonces.currentTime + .02;
    const sources = cles.filter(cle => Object.hasOwn(index, cle)).map(cle => {
      const [position, duree] = index[cle];
      const source = audioAnnonces.createBufferSource();
      source.buffer = audio;
      source.connect(audioAnnonces.destination);
      source.start(debut, position, duree);
      debut += duree;
      return source;
    });
    lecture.arreter = () => sources.forEach(source => source.stop());
    if (sources.length) sources.at(-1).onended = suite;
    else suite();
  } catch (e) {
    if (lectureAnnonce !== lecture) return;
    if (lecture.type === "donnees") {
      if (lecture.info) lecture.info.textContent = "Lecture vocale momentanément indisponible.";
      suite();
    } else if (lecture.module) suite();
    else erreurAnnonces(e);
  }
}

function annoncerAccord() {
  if (dernierAccordAnnonce === `${Math.round(frequence())}:${R.mode}`) return;
  if (lectureAnnonce?.type === "accord" && lectureAnnonce.arreter) interrompreAnnonce();
  lancerAnnonce();
}

function ajouterAnnonce(lecture) {
  fileAnnonces.push(lecture);
  if (lectureAnnonce?.type === "accord") {
    dernierAccordAnnonce = undefined;
    interrompreAnnonce();
  }
  lancerAnnonce();
}

function annoncerModule(nom, etat) {
  if (banqueAnnonces) ajouterAnnonce({ type: "module", cles: ["module", nom, etat] });
}

function mesuresVocalesAvion(avion) {
  return {
    identifiant: (avion.indicatif || avion.icao).toUpperCase().replace(/[^A-Z0-9]/g, ""),
    altitude: Number.isFinite(avion.altitude) ? Math.round(avion.altitude * 0.3048) : null,
    vitesse: Number.isFinite(avion.vitesse) ? Math.round(avion.vitesse * 1.852) : null,
  };
}

function texteVocalAvion(avion) {
  const { identifiant, altitude, vitesse } = mesuresVocalesAvion(avion);
  return [
    `${avion.indicatif ? "Vol" : "Code de l’avion"} : ${epelerMessageRadio(identifiant)}`,
    altitude === null ? "" : `Altitude : ${altitude} mètres`,
    vitesse === null ? "" : `Vitesse : ${vitesse} kilomètres par heure`,
  ];
}

function annoncerAvion(module, avion) {
  if (!voixSiteActive || !banqueAnnonces) return;
  const { identifiant, altitude, vitesse } = mesuresVocalesAvion(avion);
  const cles = ["avion", ...Array.from(identifiant, caractere => /[A-Z]/.test(caractere) ? `lettre-${caractere}` : caractere)];
  if (altitude !== null) {
    cles.push("altitude", ...(altitude < 0 ? ["moins"] : []), ...String(Math.abs(altitude)), "metres");
  }
  if (vitesse !== null) cles.push("vitesse", ...String(vitesse), "kilometres-heure");
  ajouterAnnonce({ type: "trafic", cles, module });
}

function arreterAnnoncesModule(module) {
  for (let i = fileAnnonces.length - 1; i >= 0; i--) {
    if (fileAnnonces[i].module === module) fileAnnonces.splice(i, 1);
  }
  if (lectureAnnonce?.module === module) {
    interrompreAnnonce();
    lancerAnnonce();
  }
}

function voixFrancaiseLocale() {
  const francaises = voix?.getVoices().filter(v => v.localService && /^fr(?:[-_]|$)/i.test(v.lang)) || [];
  return francaises.find(v => v.lang.toLowerCase() === "fr-fr") || francaises[0];
}

const alphabetOtan = [
  "Alfa", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel", "India",
  "Juliett", "Kilo", "Lima", "Mike", "November", "Oscar", "Papa", "Quebec", "Romeo",
  "Sierra", "Tango", "Uniform", "Victor", "Whiskey", "X-ray", "Yankee", "Zulu",
];
const chiffresParles = ["zéro", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf"];
const signesParles = { "+": "plus", "-": "moins", "/": "barre oblique" };

function epelerMessageRadio(message) {
  return message.toUpperCase().trim().split(/\s+/).map(mot => {
    if (mot === "73") return "soixante-treize";
    if (mot === "RR73") return "Romeo Romeo soixante-treize";
    return [...mot].map(caractere => {
      if (/[A-Z]/.test(caractere)) return alphabetOtan[caractere.charCodeAt(0) - 65];
      if (/\d/.test(caractere)) return chiffresParles[Number(caractere)];
      return signesParles[caractere] ?? caractere;
    }).join(" ");
  }).join(", ");
}

function texteJournalVocal(journal) {
  if (journal.dataset.voixCw === "otan") return epelerMessageRadio(journal.innerText);
  const lignesFt = journal.querySelectorAll("[data-message-ft]");
  if (lignesFt.length) {
    return Array.from(lignesFt, ligne =>
      `${ligne.dataset.enteteFt}. ${epelerMessageRadio(ligne.dataset.messageFt)}`,
    ).join(". ");
  }
  return journal.innerText.split(/\n+/).map(ligne => ligne.trim()).filter(Boolean).join(". ");
}

function texteVisibleModule(panneau) {
  const textes = new Set();
  const dialogue = panneau.closest("dialog");
  const selecteur = 'h1, h2, h3, h4, p, li, dt, dd, label, [role="status"], [role="log"], .petit, output, tbody tr, pre, canvas[title]';
  const avionChoisi = panneau.dataset.voixAvion === "selection" ? panneau.querySelector("tbody tr.choisi") : null;
  const elements = avionChoisi ? [avionChoisi] : panneau.querySelectorAll(selecteur);
  for (const elt of elements) {
    if (elt.closest("dialog") !== dialogue || elt.closest(".voix-module, .voix-ignorer") || !elt.getClientRects().length) continue;
    if (panneau.contains(elt.parentElement.closest(selecteur))) continue;
    let texte = elt.dataset.voixTexte ?? elt.innerText ?? "";
    if (elt.matches('[role="log"]')) texte = texteJournalVocal(elt);
    if (elt.matches("canvas")) texte = elt.title;
    if (elt.matches("tr")) {
      const entetes = elt.closest("table").tHead?.rows[0]?.cells;
      texte = Array.from(elt.cells, (cellule, i) => {
        if (cellule.dataset.voixTexte !== undefined) return cellule.dataset.voixTexte;
        const valeur = cellule.innerText.trim();
        const entete = entetes?.[i];
        if (entete?.classList.contains("voix-ignorer")) return "";
        const nom = entete?.innerText.trim();
        return nom && valeur ? `${nom} : ${valeur}` : valeur;
      }).filter(Boolean).join(", ");
    }
    if (elt.matches("label")) {
      const champ = elt.control;
      if (champ?.matches("input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=password])")) {
        texte += ` ${champ.value}`;
      } else if (champ?.matches("select")) {
        texte += ` ${champ.selectedOptions[0]?.textContent || ""}`;
      }
    }
    const valeur = texte.replace(/\s+/g, " ").trim();
    if (valeur) textes.add(valeur);
  }
  return [...textes].join(". ");
}

async function lireTexteModule(lecture, suite) {
  const dialogue = lecture.panneau.closest("dialog");
  if (!lecture.panneau.isConnected || (dialogue && !dialogue.open)) { suite(); return; }
  const donnees = texteVisibleModule(lecture.panneau) || "Aucune donnée à lire pour le moment.";
  const texte = prononciations.reduce((phrase, [mot, francais]) => phrase.replace(mot, francais), donnees);
  // Les longues listes sont lues en plusieurs annonces courtes.
  const morceaux = texte.match(/.{1,200}(?:\s|$)|.{1,200}/gu) || [];
  if (lecture.reprise) {
    const requete = new AbortController();
    let source;
    lecture.arreter = () => {
      requete.abort();
      source?.stop();
    };
    await lecture.reprise;
    for (const morceau of morceaux) {
      if (lectureAnnonce !== lecture) return;
      const rep = await fetch("/sdr-web/voix-module", {
        method: "POST", headers: { "Content-Type": "text/plain; charset=utf-8" },
        body: morceau.trim(), signal: requete.signal,
      });
      if (!rep.ok) throw new Error("Voix indisponible");
      const son = await audioAnnonces.decodeAudioData(await rep.arrayBuffer());
      if (lectureAnnonce !== lecture) return;
      await new Promise(fin => {
        source = audioAnnonces.createBufferSource();
        source.buffer = son;
        source.connect(audioAnnonces.destination);
        source.onended = fin;
        source.start();
      });
      source = null;
    }
    suite();
    return;
  }
  let position = 0;
  const lireSuite = () => {
    if (lectureAnnonce !== lecture) return;
    const morceau = morceaux[position++];
    if (!morceau) { suite(); return; }
    const annonce = new SpeechSynthesisUtterance(morceau);
    annonce.voice = lecture.selection;
    annonce.lang = lecture.selection.lang;
    annonce.onend = lireSuite;
    annonce.onerror = suite;
    voix.speak(annonce);
  };
  lecture.arreter = () => voix.cancel();
  lireSuite();
}

function annoncerDonnees(panneau, info) {
  const manuel = !!info;
  if (!voixSiteActive || (!manuel && !annoncesAutomatiques())) return;
  if (manuel && lectureAnnonce?.type === "donnees" && lectureAnnonce.panneau === panneau) {
    interrompreAnnonce();
    lancerAnnonce();
    return;
  }
  const selection = window.SpeechSynthesisUtterance && voixFrancaiseLocale();
  const lecture = { type: "donnees", panneau, info, selection };
  if (!selection) {
    if (!manuel) return;
    if (!AudioAnnonces) {
      info.textContent = "Ce navigateur ne permet pas la lecture audio.";
      return;
    }
    try {
      audioAnnonces ??= new AudioAnnonces();
      lecture.reprise = audioAnnonces.resume();
      lecture.reprise.catch(() => {}); // L’erreur est affichée quand la lecture commence.
    } catch (e) {
      info.textContent = "La lecture audio est indisponible.";
      return;
    }
  }
  if (manuel) {
    if (lectureAnnonce?.type !== "module") interrompreAnnonce();
    fileAnnonces.unshift(lecture);
    lancerAnnonce();
  } else ajouterAnnonce(lecture);
}

function boutonLectureModule(panneau) {
  const actions = document.createElement("span");
  actions.className = "voix-module";
  const bouton = document.createElement("button");
  bouton.type = "button";
  bouton.className = "lire-module";
  bouton.textContent = "🔊";
  bouton.setAttribute("aria-label", "Lire le contenu en français");
  bouton.title = "Lire ou arrêter la lecture en français";
  const info = document.createElement("span");
  info.setAttribute("role", "status");
  bouton.onclick = () => {
    info.textContent = "";
    annoncerDonnees(panneau, info);
  };
  if (panneau.tagName === "DIALOG") panneau.addEventListener("close", () => {
    for (let i = fileAnnonces.length - 1; i >= 0; i--) {
      if (fileAnnonces[i].panneau === panneau) fileAnnonces.splice(i, 1);
    }
    if (lectureAnnonce?.panneau === panneau) {
      interrompreAnnonce();
      lancerAnnonce();
    }
  });
  actions.append(bouton, info);
  actualiserBoutonLecture(bouton);
  return actions;
}

// ---------------------------------------------------------------- interface : afficheur
function majVfo() {
  const f = frequence(), txt = String(Math.round(f)).padStart(10, "0");
  const chiffres = $("#chiffres"); chiffres.replaceChildren();
  let debut = true;
  txt.split("").forEach((c, i) => {
    const poids = 10 ** (9 - i);
    if (c !== "0") debut = false;
    const s = document.createElement("span"); s.textContent = c; s.dataset.poids = poids;
    if (debut && poids > 1e6) s.className = "eteint";
    chiffres.append(s);
    if (i === 0 || i === 3 || i === 6) { const p = document.createElement("i"); p.textContent = "."; chiffres.append(p); }
  });
  document.title = `${(f / 1e6).toFixed(4)} MHz ${R.mode} · SDR Web`;
  if (annoncesAutomatiques()) annoncerAccord();
  publier("vfo", f, R.mode);
}
$("#chiffres").addEventListener("wheel", e => {
  const p = Number(e.target.dataset?.poids); if (!p) return;
  e.preventDefault(); reglerFrequence(frequence() + (e.deltaY < 0 ? p : -p));
}, { passive: false });

// Boutons ▲ ▼ : un pas par clic ; maintenus, ils répètent.
for (const [id, n] of [["#f-haut", 1], ["#f-bas", -1]]) {
  const b = $(id); let attente, repetition;
  const stop = () => { clearTimeout(attente); clearInterval(repetition); };
  b.addEventListener("pointerdown", e => {
    if (e.button !== 0) return;
    e.preventDefault(); stop(); pas(n);
    attente = setTimeout(() => { repetition = setInterval(() => pas(n), 80); }, 400);
  });
  for (const ev of ["pointerup", "pointerleave", "pointercancel"]) b.addEventListener(ev, stop);
  b.addEventListener("click", e => { if (e.detail === 0) pas(n); });   // clavier (Entrée, Espace)
}

// Saisie au clavier : clic sur l'afficheur, ou un chiffre tapé n'importe où sur la page.
// En MHz par défaut (145.5 ou 145,5) ; suffixes k, M, G acceptés ; un grand nombre sans suffixe est en Hz.
const saisie = $("#saisie-freq");
function lireFrequence(texte) {
  const m = texte.trim().replace(",", ".").replace(/\s+/g, "").match(/^(\d+(?:\.\d*)?|\.\d+)([kmg])?(?:hz)?$/i);
  if (!m) return null;
  const v = parseFloat(m[1]), u = m[2]?.toLowerCase();
  const f = u === "k" ? v * 1e3 : u === "m" ? v * 1e6 : u === "g" ? v * 1e9 : v >= 1e5 ? v : v * 1e6;
  return f > 0 && f < 10e9 ? Math.round(f) : null;
}
function ouvrirSaisie(debut) {
  if (!saisie.hidden) return;
  saisie.value = debut ?? (frequence() / 1e6).toFixed(4).replace(/\.?0+$/, "");
  $("#chiffres").hidden = true; saisie.hidden = false; $("#unite").textContent = "MHz";
  saisie.focus();
  if (debut === undefined) saisie.select(); else saisie.setSelectionRange(saisie.value.length, saisie.value.length);
}
function fermerSaisie(valider) {
  if (saisie.hidden) return;
  const f = valider ? lireFrequence(saisie.value) : null;
  if (valider && f === null && saisie.value.trim()) { saisie.style.borderBottomColor = "#ff7a7a"; return; }
  saisie.hidden = true; saisie.style.borderBottomColor = ""; $("#chiffres").hidden = false; $("#unite").textContent = "Hz";
  if (f !== null) reglerFrequence(f);
}
saisie.addEventListener("input", () => { saisie.style.borderBottomColor = ""; });
saisie.addEventListener("keydown", e => {
  if (e.key === "Enter") { e.preventDefault(); fermerSaisie(true); }
  else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); fermerSaisie(false); }
});
saisie.addEventListener("blur", () => { if (!saisie.hidden) { saisie.hidden = true; saisie.style.borderBottomColor = ""; $("#chiffres").hidden = false; $("#unite").textContent = "Hz"; } });
$("#chiffres").addEventListener("click", () => ouvrirSaisie());

// ---------------------------------------------------------------- interface : réglages
function remplir(sel, valeurs, texte, actuelle) {
  sel.replaceChildren(...valeurs.map(v => { const o = new Option(texte(v), v); o.selected = v === actuelle; return o; }));
}
remplir($("#mode"), MODES_RECEPTEUR, m => m, R.mode);
remplir($("#pas"), PAS, p => p >= 1e6 ? `${p / 1e6} MHz` : p >= 1000 ? `${p / 1000} kHz` : `${p} Hz`, R.pas);
remplir($("#taux"), TAUX, t => `${(t / 1e6).toFixed(3)} MS/s`, R.taux);
$("#mode").onchange = e => reglerMode(e.target.value);
$("#pas").onchange = e => { R.pas = Number(e.target.value); };
$("#taux").onchange = async e => {
  if (source?.centreFixe) { e.target.value = R.taux; statut("Le taux est celui de l'enregistrement pendant la relecture."); return; }
  R.taux = Number(e.target.value); remplirZoom(); if (source) await demarrer(source instanceof SourceSimulation ? "sim" : "cle", source.usb); };
$("#largeur").value = largeur();
$("#largeur").onchange = e => { R.largeurs[R.mode] = Number(e.target.value); chaine?.regler(demodulation(R.mode), largeur()); };
// Entrée HF : échantillonnage direct (branche Q de la Blog V3) ; décalage d'un convertisseur HF
$("#hf").value = String(R.direct);
$("#hf").onchange = e => {
  R.direct = Number(e.target.value); sauver();
  if (!source?.reglerDirect) return;
  enAccord = enAccord.then(async () => {
    await source.reglerDirect(R.direct);
    afficherMateriel(); majGain();
    const [a, b] = source.plage, f = frequence() + R.convertisseur;
    // hors de la nouvelle plage : 7,1 MHz en HF, 145,5 MHz en retour sur le tuner
    if (f < a || f > b) { reglerMode(R.direct ? "LSB" : "NFM"); reglerFrequence((R.direct ? 7_100_000 : 145_500_000) - R.convertisseur); }
    else accorderCentre(R.centre);
  }).catch(err => erreur(err.message));
};
$("#conv").value = R.convertisseur / 1e6;
$("#conv").onchange = e => { R.convertisseur = Math.round((Number(e.target.value) || 0) * 1e6); sauver(); accorderCentre(R.centre); };
$("#ppm").value = R.ppm;
$("#ppm").onchange = e => { R.ppm = Number(e.target.value) || 0; sauver(); if (source?.reglerPpm) enAccord = enAccord.then(() => source.reglerPpm(R.ppm)); };
$("#agc").checked = R.agc; $("#agc").onchange = e => { R.agc = e.target.checked; };
$("#squelch").value = R.squelch; $("#squelch").oninput = e => { R.squelch = Number(e.target.value); $("#squelch-val").textContent = R.squelch <= -120 ? "ouvert" : `${R.squelch} dBFS`; };
$("#squelch").oninput({ target: $("#squelch") });
$("#volume").value = R.volume; $("#volume").oninput = e => { R.volume = Number(e.target.value); };
$("#moyennage").value = R.moyennage; $("#moyennage").oninput = e => { R.moyennage = Number(e.target.value); };
function remplirZoom() {     // largeurs plus petites que la bande reçue seulement
  const z = ZOOMS.filter(v => v === 0 || v < R.taux);
  if (!z.includes(R.zoom)) R.zoom = 0;
  remplir($("#zoom"), z, v => v === 0 ? "Toute la bande" : v >= 1e6 ? `${v / 1e6} MHz` : `${v / 1e3} kHz`, R.zoom);
}
remplirZoom();
$("#zoom").onchange = e => { R.zoom = Number(e.target.value); vue.surSignal = false; majVue(true); effacerChute(); moyenne = null; };
$("#gain-auto").checked = R.gain === null;
function majGain() {
  const auto = $("#gain-auto").checked, g = source?.gains?.() || [];
  $("#gain").disabled = auto || !g.length; $("#gain").max = Math.max(0, g.length - 1);
  const i = R.gain === null ? g.length - 1 : Math.max(0, g.findIndex(x => x >= R.gain));
  $("#gain").value = i; $("#gain-val").textContent = auto ? "auto" : g.length ? `${g[i].toLocaleString("fr-FR")} dB` : "—";
}
const appliquerGain = () => {
  const g = source?.gains?.() || [];
  R.gain = $("#gain-auto").checked || !g.length ? null : g[Number($("#gain").value)];
  majGain();
  if (source?.reglerGain) enAccord = enAccord.then(() => source.reglerGain(R.gain)).catch(e => erreur(e.message));
};
$("#gain-auto").onchange = appliquerGain; $("#gain").oninput = appliquerGain;
/** Niveaux visés pour le spectre et la chute d'eau : bas sous le plancher de bruit, haut au-dessus du plus fort signal. */
function cibleEchelle() {
  const t = [...dernierSpectre].sort((a, b) => a - b);
  const min = Math.round(t[Math.floor(t.length * 0.2)] - 8);
  return [min, Math.round(Math.max(t[Math.floor(t.length * 0.999)] + 5, min + 30))];
}
function echelleAuto() {
  if (!dernierSpectre) return;
  [R.min, R.max] = cibleEchelle();
}
// Échelle automatique en continu : chaque seconde, les niveaux suivent ce que reçoit la clé (changement de
// fréquence, de gain, signal qui apparaît). Écart de moins de 3 dB ignoré, et la moitié du chemin à chaque
// pas, pour que les couleurs de la chute d'eau ne sautent pas.
setInterval(() => {
  if (!source || !dernierSpectre) return;
  const [min, max] = cibleEchelle(), suivre = (v, c) => Math.abs(c - v) < 3 ? v : Math.round(v + (c - v) / 2);
  R.min = suivre(R.min, min); R.max = Math.max(suivre(R.max, max), R.min + 30);
}, 1000);

// Saturation affichée sous le gain (rouge au-delà de 0,05 %), mise à jour deux fois par seconde.
function majSaturation() {
  const e = $("#gain-sat"), fort = tauxSat > 5 * SEUIL_SATURATION;
  e.textContent = !source || tauxSat < SEUIL_SATURATION ? "" : `saturation ${(100 * tauxSat).toLocaleString("fr-FR", { maximumFractionDigits: 2 })} %`;
  e.classList.toggle("alerte", fort);
  e.title = fort ? "La clé écrête : baissez le gain RF ou cliquez sur « Ajuster »." : "";
}
setInterval(() => {
  if (compteSat.n) { tauxSat = compteSat.sat / compteSat.n; compteSat.n = compteSat.sat = 0; }
  else if (!source) tauxSat = 0;
  majSaturation();
}, 500);

/** Cherche, par dichotomie sur les paliers du tuner, le gain le plus fort qui ne fait pas saturer la clé. */
let ajustement = false;
async function ajusterGain() {
  const g = source?.gains?.() || [];
  if (!source?.reglerGain || !g.length) { erreur("Connectez d'abord la clé : le gain se règle sur ce qu'elle reçoit."); return; }
  if (ajustement) return;
  ajustement = true; $("#gain-ajuster").disabled = true;
  const attendre = ms => new Promise(r => setTimeout(r, ms));
  const mesurer = async i => {
    $("#gain-auto").checked = false; $("#gain").value = i; appliquerGain();
    statut(`Ajustement du gain : essai à ${g[i]} dB…`);
    await enAccord; await attendre(250);                 // les échantillons d'avant le changement sont passés
    mesureSat.n = mesureSat.sat = 0; await attendre(450);
    return mesureSat.n ? mesureSat.sat / mesureSat.n : 0;
  };
  try {
    let choisi, note = "";
    if (await mesurer(g.length - 1) <= SEUIL_SATURATION) { choisi = g.length - 1; note = " (gain maximal : aucune saturation)"; }
    else if (await mesurer(0) > SEUIL_SATURATION) { choisi = 0; note = " : la clé sature même au gain minimal, un émetteur très proche ou très fort est dans la bande"; }
    else {
      let bas = 0, haut = g.length - 2;                  // bas : sans saturation ; au-dessus de haut : saturation
      while (bas < haut) { const m = Math.ceil((bas + haut) / 2); if (await mesurer(m) <= SEUIL_SATURATION) bas = m; else haut = m - 1; }
      choisi = bas;
    }
    $("#gain-auto").checked = false; $("#gain").value = choisi; appliquerGain();
    await enAccord; await attendre(900);
    echelleAuto();
    statut(`✓ Gain ajusté : ${g[choisi].toLocaleString("fr-FR")} dB, le plus fort sans saturation${note}. Niveaux du spectre recalés.`);
    $("#statut").className = choisi === 0 && note ? "erreur" : "ok";
  } catch (e) { erreur(`Ajustement du gain interrompu : ${e.message}`); }
  finally { ajustement = false; $("#gain-ajuster").disabled = false; }
}
$("#gain-ajuster").onclick = ajusterGain;
$("#b-cle").onclick = () => demarrer("cle");
$("#b-arret").onclick = () => arreter();

// Plein écran (utile sur tablette, dans l'appli Android SDR Web) : masque les barres du navigateur et du système.
{
  const b = $("#b-plein"), racine = document.documentElement;
  if (document.fullscreenEnabled && racine.requestFullscreen) {
    b.hidden = false;
    b.onclick = () => (document.fullscreenElement ? document.exitFullscreen() : racine.requestFullscreen({ navigationUI: "hide" })).catch(() => {});
    document.addEventListener("fullscreenchange", () => {
      const plein = !!document.fullscreenElement;
      b.setAttribute("aria-label", plein ? "Quitter le plein écran" : "Plein écran");
      b.title = plein ? "Quitter le plein écran (Échap)" : "Plein écran : masque les barres du navigateur et du système (Échap pour sortir)";
      b.setAttribute("aria-pressed", plein);
    });
  }
}
addEventListener("keydown", e => {
  if (e.defaultPrevented || e.target.closest("input, select, textarea, dialog")) return;
  if (/^[0-9.,]$/.test(e.key) && !e.ctrlKey && !e.altKey && !e.metaKey) { e.preventDefault(); ouvrirSaisie(e.key === "," ? "." : e.key); return; }
  const n = { ArrowUp: 1, ArrowDown: -1, ArrowRight: 1, ArrowLeft: -1, PageUp: 10, PageDown: -10 }[e.key];
  if (n) { e.preventDefault(); pas(n); }
});

function majEtat() {
  const actif = !!source;
  $("#b-arret").disabled = !actif;
  $("#etat").textContent = actif ? `${source.nom} en fonction` : "arrêté";
  $("#etat").className = actif ? "marche" : "";
  const cle = actif && source instanceof CleRtlSdr;   // une vraie clé est ouverte
  $("#b-cle").classList.toggle("connecte", cle);
  $("#b-cle").textContent = cle ? "✓ Clé connectée" : "🔌 Connecter la clé";
  $("#b-cle").title = cle ? "Clé RTL-SDR ouverte et en réception (cliquer pour en choisir une autre)" : "";
  majGain();
}
function afficherMateriel() {
  const i = source?.infos?.() || {};
  $("#materiel").innerHTML = source ? `<b>${i.modele || "—"}</b><br>${i.tuner ? "Tuner " + i.tuner : ""}${i.serie ? " · n° " + i.serie : ""}<br>${i.couverture ? "Couverture " + i.couverture : ""}` : "—";
}
function statut(t) { $("#statut").textContent = t; $("#statut").className = ""; }
function erreur(t) { $("#statut").textContent = t; $("#statut").className = "erreur"; }

// ---------------------------------------------------------------- spectre et chute d'eau
const cs = $("#spectre"), cw = $("#chute"), xs = cs.getContext("2d"), xw = cw.getContext("2d");
function effacerSpectre() {
  moyenne = dernierSpectre = null;
  effacerChute();
}
function effacerChute() { xw.clearRect(0, 0, cw.width, cw.height); }

const separateur = document.createElement("div");
Object.assign(separateur.style, {
  background: "linear-gradient(to bottom, #101a2b 3px, #48a6bb 3px 5px, #101a2b 5px)",
});
separateur.setAttribute("aria-hidden", "true");
separateur.removeAttribute("role"); separateur.removeAttribute("tabindex");

const ecran = cs.parentElement;
// La taille des bitmaps ne doit pas déterminer la hauteur de la grille.
ecran.style.contain = "size";
const hauteurSeparateur = 8;
cs.after(separateur);
for (const canvas of [cs, cw]) {
  Object.assign(canvas.style, { minWidth: "0", minHeight: "0", contain: "size" });
}
// Spectre et chute d'eau à parts égales (50/50), sans réglage.
ecran.style.gridTemplateRows = `minmax(0, 1fr) ${hauteurSeparateur}px minmax(0, 1fr)`;
// Hauteur du récepteur : son bas s'arrête au bas de la colonne des réglages (dernier réglage, « Moyenne ») ; la colonne des modules peut être plus longue sans l'agrandir. Sur petit écran (colonnes
// empilées), hauteur fixe.
const empile = matchMedia("(max-width: 1080px)"), colReglages = ecran.previousElementSibling;
function calerEcran() {
  ecran.style.alignSelf = "start";
  ecran.style.minHeight = "0";
  if (empile.matches) { ecran.style.height = "440px"; return; }
  const h = Math.round(colReglages.lastElementChild.getBoundingClientRect().bottom - ecran.getBoundingClientRect().top);
  ecran.style.height = `${Math.max(320, h)}px`;
}
calerEcran();
new ResizeObserver(calerEcran).observe(colReglages);
empile.addEventListener("change", calerEcran);
addEventListener("resize", calerEcran);
const LUT = (() => {   // palette froide → chaude
  const pts = [[0, [8, 10, 30]], [0.3, [20, 60, 160]], [0.55, [0, 200, 230]], [0.75, [250, 220, 60]], [1, [255, 60, 40]]];
  const t = new Uint8ClampedArray(256 * 3);
  for (let i = 0; i < 256; i++) {
    const x = i / 255; let j = 0; while (j < pts.length - 2 && x > pts[j + 1][0]) j++;
    const [x0, c0] = pts[j], [x1, c1] = pts[j + 1], u = (x - x0) / (x1 - x0);
    for (let c = 0; c < 3; c++) t[i * 3 + c] = c0[c] + (c1[c] - c0[c]) * u;
  }
  return t;
})();
function dimensionner() {
  const r = devicePixelRatio || 1;
  for (const c of [cs, cw]) {
    const w = Math.round(c.clientWidth * r), h = Math.round(c.clientHeight * r);
    if (c.width === w && c.height === h) continue;
    // Conserve les lignes récentes quand seule la hauteur du waterfall change.
    const lignes = Math.min(h, c.height);
    const historique = c === cw && c.width === w && w > 0 && lignes > 0
      ? xw.getImageData(0, 0, w, lignes) : null;
    c.width = w;
    c.height = h;
    if (historique) xw.putImageData(historique, 0, 0);
  }
}
function dessiner() {
  requestAnimationFrame(dessiner);
  dimensionner();
  const W = cs.width, H = cs.height, r = devicePixelRatio || 1;
  xs.fillStyle = "#070d18"; xs.fillRect(0, 0, W, H);
  // grille et graduations
  xs.font = `${10 * r}px 'Share Tech Mono', monospace`; xs.fillStyle = "#6f8aa0"; xs.strokeStyle = "rgba(0,229,255,.08)"; xs.lineWidth = 1;
  for (let db = Math.ceil(R.min / 10) * 10; db <= R.max; db += 10) {
    const y = H - (db - R.min) / (R.max - R.min) * H; xs.beginPath(); xs.moveTo(0, y); xs.lineTo(W, y); xs.stroke(); xs.fillText(`${db}`, 4 * r, y - 2 * r);
  }
  if (majVue()) effacerChute();
  const l = vue.b - vue.a, xDe = f => (f - vue.a) / l * W;        // f : Hz par rapport au centre de la clé
  const pasGrad = [1e3, 2e3, 5e3, 10e3, 20e3, 25e3, 50e3, 100e3, 250e3, 500e3].find(p => l / p <= 10) || 1e6;
  for (let f = Math.ceil((R.centre + vue.a) / pasGrad) * pasGrad; f < R.centre + vue.b; f += pasGrad) {
    const x = xDe(f - R.centre); xs.beginPath(); xs.moveTo(x, 0); xs.lineTo(x, H); xs.stroke();
    const dec = f % 1e6 === 0 ? 0 : f % 1e5 === 0 ? 1 : f % 1e4 === 0 ? 2 : f % 1e3 === 0 ? 3 : 4;
    xs.fillText((f / 1e6).toFixed(dec), x + 3 * r, H - 4 * r);
  }
  // bande du canal et VFO
  const xv = xDe(R.decalage), lb = largeur() / l * W;
  const [b0, b1] = R.mode === "USB" ? [0, lb] : R.mode === "LSB" ? [-lb, 0] : [-lb / 2, lb / 2];
  xs.fillStyle = "rgba(255,255,255,.08)"; xs.fillRect(xv + b0, 0, Math.max(1, b1 - b0), H);
  xs.strokeStyle = "#ff5252"; xs.beginPath(); xs.moveTo(xv, 0); xs.lineTo(xv, H); xs.stroke();
  if (!dernierSpectre || !source) return;
  const s = dernierSpectre, n = s.length;
  // courbe (max par colonne de pixels)
  xs.strokeStyle = "#4fc3f7"; xs.lineWidth = 1.2 * r; xs.beginPath();
  const ligne = new Float32Array(W), caseDe = f => Math.floor((f / R.taux + 0.5) * n);
  for (let x = 0; x < W; x++) {
    const a0 = caseDe(vue.a + x / W * l), a = Math.max(0, a0), b = a0 >= n ? a : Math.min(n, Math.max(a + 1, caseDe(vue.a + (x + 1) / W * l))); let m = -200;
    for (let k = a; k < b; k++) if (s[k] > m) m = s[k];
    ligne[x] = m;
    const y = H - (m - R.min) / (R.max - R.min) * H;
    x ? xs.lineTo(x, y) : xs.moveTo(x, y);
  }
  xs.stroke();
  // chute d'eau : décale d'une ligne vers le bas et dessine la nouvelle en haut
  const Wc = cw.width;
  xw.drawImage(cw, 0, 0, Wc, cw.height - 1, 0, 1, Wc, cw.height - 1);
  const img = xw.createImageData(Wc, 1);
  for (let x = 0; x < Wc; x++) {
    const v = ligne[Math.min(W - 1, Math.floor(x * W / Wc))];
    const i = Math.max(0, Math.min(255, Math.round((v - R.min) / (R.max - R.min) * 255))) * 3;
    img.data[x * 4] = LUT[i]; img.data[x * 4 + 1] = LUT[i + 1]; img.data[x * 4 + 2] = LUT[i + 2]; img.data[x * 4 + 3] = 255;
  }
  xw.putImageData(img, 0, 0);
}
for (const c of [cs, cw]) {
  c.addEventListener("click", e => {
    const rect = c.getBoundingClientRect();
    const position = (e.clientX - rect.left) / rect.width;
    reglerFrequence(R.centre + vue.a + position * (vue.b - vue.a), false);
  });
  c.addEventListener("wheel", e => { e.preventDefault(); pas(e.deltaY < 0 ? 1 : -1); }, { passive: false });
}

// ---------------------------------------------------------------- modules
const actifs = new Map();
const sonCoupe = new Set();      // modules qui coupent le son du récepteur
const contexte = module => ({
  abonner(sujet, f) { f.module = module; abonnes[sujet].add(f); module._abos.push([sujet, f]); },
  frequence, mode: () => R.mode, reglerFrequence, reglerMode, centrerSignal,
  boutonLectureModule: module.constructor.lectureVocale === false ? undefined : boutonLectureModule,
  accorderReception,
  voixActive: () => voixSiteActive,
  preparerAnnonces: chargerAnnonces,
  annoncerAvion: avion => annoncerAvion(module, avion),
  texteVocalAvion,
  arreterAnnonces: () => arreterAnnoncesModule(module),
  /** Canal affiché à côté de la fréquence (ex. « CH 03/12 · Appel FM 2 m ») ; null l'efface. */
  afficherCanal(texte) { const c = $("#canal"); c.textContent = c.title = texte || ""; c.hidden = !texte; },
  taux: () => R.taux,
  gains: () => source?.gains?.() || [],
  gain: () => R.gain,         // dB, ou null en gain automatique du tuner
  ppm: () => R.ppm,           // correction de fréquence de la clé (ppm entiers)
  /** Coupe (oui) ou rétablit le son du récepteur ; coupé tant qu'un module le demande. */
  couperSon(oui) { if (oui) sonCoupe.add(module); else sonCoupe.delete(module); },
  reglerPpm(v) {
    R.ppm = Math.max(-200, Math.min(200, Math.round(v))); $("#ppm").value = R.ppm; sauver();
    if (source?.reglerPpm) enAccord = enAccord.then(() => source.reglerPpm(R.ppm)).catch(e => erreur(e.message));
  },
  reglerGain(g) {             // g en dB, ou null pour le gain automatique
    const liste = source?.gains?.() || [];
    if (g !== null && !liste.length) return;
    $("#gain-auto").checked = g === null;
    if (g !== null) $("#gain").value = liste.reduce((m, x, i) => Math.abs(x - g) < Math.abs(liste[m] - g) ? i : m, 0);
    appliquerGain();
  },
  async reglerTaux(t) {
    if (!TAUX.includes(t) || t === R.taux || source?.centreFixe) return;
    R.taux = t; $("#taux").value = t; remplirZoom();
    if (source) await demarrer(source instanceof SourceSimulation ? "sim" : "cle", source.usb);
  },
  /** Remplace la source par un objet du module (relecture d'un fichier IQ : taux et centre imposés). */
  async rejouer(objet) {
    if (!TAUX.includes(objet.taux)) throw new Error(`taux de ${objet.taux / 1e6} MS/s non pris en charge (${TAUX.map(t => t / 1e6).join(", ")} MS/s)`);
    const avant = frequence();
    R.taux = objet.taux; $("#taux").value = objet.taux; remplirZoom();
    R.centre = objet.centre;
    R.decalage = Math.abs(avant - R.centre) < 0.4 * R.taux ? avant - R.centre : 0.1 * R.taux;
    await demarrer("fichier", null, objet);
    reglerFrequence(frequence(), false);
    return source === objet;
  },
  source: () => source,
  arreterSource: () => arreter(),
  /** Un autre module actif (ou null), et l'activation d'un module par son nom (renvoie le module). */
  module: nom => actifs.get(nom) ?? null,
  activerModule: nom => { activerModule(nom); return actifs.get(nom) ?? null; },
  lire(cle, defaut) { try { return JSON.parse(localStorage.getItem(`sdr-web/${module.nom}/${cle}`)) ?? defaut; } catch { return defaut; } },
  ecrire(cle, v) { localStorage.setItem(`sdr-web/${module.nom}/${cle}`, JSON.stringify(v)); },
});
let restauration = false;   // modules remis au chargement de la page : le mode retenu est gardé
function activerModule(nom) {
  const Classe = MODULES.find(m => m.nom === nom); if (!Classe || actifs.has(nom)) return;
  const m = new Classe(); m.nom = nom; m._abos = []; m.ctx = contexte(m);
  let panneau;
  try {
    m.demarrer?.();
    panneau = m.creerPanneau?.();
    if (panneau) {
      const boite = document.createElement("section"); boite.className = "panneau-module";
      const h = document.createElement("h3"); h.textContent = nom;
      const x = document.createElement("button"); x.type = "button"; x.textContent = "×"; x.title = "Retirer le module"; x.onclick = () => retirerModule(nom);
      const actions = document.createElement("span"); actions.className = "module-actions";
      const lecture = m.ctx.boutonLectureModule?.(panneau);
      if (lecture) actions.append(lecture);
      // Agrandir : icône dans l'en-tête, à côté de la croix ; le bouton du module (caché par le CSS) fait le travail.
      const agrandirModule = panneau.querySelector(".cw-agrandir, .capteurs-agrandir");
      if (agrandirModule) {
        const g = document.createElement("button"); g.type = "button"; g.className = "module-agrandir";
        g.title = "Agrandir dans une fenêtre"; g.setAttribute("aria-label", `Agrandir ${nom} dans une fenêtre`); g.setAttribute("aria-haspopup", "dialog");
        g.innerHTML = '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 2h4v4M6 14H2v-4M14 2 9 7M2 14l5-5"/></svg>';
        g.onclick = () => agrandirModule.click();
        actions.append(g);
      }
      actions.append(x);
      h.append(actions); boite.append(h, panneau); $("#panneaux").append(boite); m._boite = boite;
      rendreDeplacable(boite, h);
    }
    actifs.set(nom, m);
  } catch (e) { console.error(e); erreur(`Le module « ${nom} » n'a pas pu démarrer : ${e.message}`); for (const [s, f] of m._abos) abonnes[s].delete(f); sonCoupe.delete(m); }
  R.modules = [...actifs.keys()]; listeModules(); presenceBientot();
  if (annoncesAutomatiques() && actifs.has(nom)) {
    annoncerModule(nom, "active");
    if (panneau) annoncerDonnees(panneau);
  }
}
// Ordre des modules : on attrape la barre de titre et on glisse vers le haut ou le bas (souris, stylet, doigt) ;
// au clavier, Alt + ↑ / ↓ depuis un bouton de la barre. L'ordre est retenu (R.modules).
function ordreModulesDepuisPage() {
  const ordre = [...$("#panneaux").children].map(b => [...actifs].find(([, m]) => m._boite === b)?.[0]).filter(Boolean);
  for (const nom of actifs.keys()) if (!ordre.includes(nom)) ordre.push(nom);   // modules sans panneau
  const copie = new Map(actifs); actifs.clear();
  for (const nom of ordre) actifs.set(nom, copie.get(nom));
  R.modules = [...actifs.keys()]; sauver();
}
function rendreDeplacable(boite, h) {
  h.title = "Glisser pour déplacer le module (Alt + ↑ / ↓ au clavier)";
  let glisse = null;
  h.addEventListener("pointerdown", e => {
    if (e.button !== 0 || e.target.closest("button, input, select, a")) return;
    glisse = { id: e.pointerId, y0: e.clientY, parti: false };
    // suivi sur toute la page : déplacer le panneau dans la page ferait perdre setPointerCapture
    addEventListener("pointermove", deplacer); addEventListener("pointerup", finir); addEventListener("pointercancel", finir);
  });
  const deplacer = e => {
    if (!glisse || e.pointerId !== glisse.id) return;
    if (!glisse.parti) {
      if (Math.abs(e.clientY - glisse.y0) < 5) return;
      glisse.parti = true; boite.classList.add("deplace"); document.body.classList.add("deplace-module");
    }
    e.preventDefault();
    const col = $("#panneaux"), autres = [...col.children].filter(b => b !== boite);
    const avant = autres.find(b => { const r = b.getBoundingClientRect(); return e.clientY < r.top + r.height / 2; }) ?? null;
    if (boite.nextElementSibling !== avant || (avant === null && col.lastElementChild !== boite)) col.insertBefore(boite, avant);
    // page qui défile près des bords de la fenêtre
    if (e.clientY < 60) scrollBy(0, -12); else if (e.clientY > innerHeight - 60) scrollBy(0, 12);
  };
  const finir = e => {
    if (!glisse || e.pointerId !== glisse.id) return;
    const parti = glisse.parti; glisse = null;
    removeEventListener("pointermove", deplacer); removeEventListener("pointerup", finir); removeEventListener("pointercancel", finir);
    boite.classList.remove("deplace"); document.body.classList.remove("deplace-module");
    if (parti) ordreModulesDepuisPage();
  };
  h.addEventListener("keydown", e => {
    if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
    e.preventDefault();
    const voisin = e.key === "ArrowUp" ? boite.previousElementSibling : boite.nextElementSibling;
    if (!voisin) return;
    const focus = document.activeElement;
    if (e.key === "ArrowUp") voisin.before(boite); else voisin.after(boite);
    focus?.focus({ preventScroll: true }); boite.scrollIntoView({ block: "nearest" });
    ordreModulesDepuisPage();
  });
}
function retirerModule(nom) {
  const m = actifs.get(nom); if (!m) return;
  for (const [s, f] of m._abos) abonnes[s].delete(f);
  try { m.arreter?.(); } catch (e) { console.error(e); }
  sonCoupe.delete(m);
  if (lectureAnnonce?.type === "donnees" && m._boite?.contains(lectureAnnonce.panneau)) interrompreAnnonce();
  m._boite?.remove(); actifs.delete(nom);
  R.modules = [...actifs.keys()]; listeModules(); presenceBientot();
  if (annoncesAutomatiques()) annoncerModule(nom, "ferme");
}
// La liste est mise à jour sur place (jamais remplacée) : elle garde le focus, et le navigateur ne défile pas.
function listeModules() {
  let choix = $("#choix-module");
  if (!choix) {
    choix = document.createElement("select"); choix.id = "choix-module"; choix.setAttribute("aria-label", "Ajouter ou retirer un module");
    const aide = document.createElement("small"); aide.textContent = "Un module coché ✓ est actif ; le choisir à nouveau le retire.";
    choix.onchange = () => {
      const nom = choix.value, x = scrollX, y = scrollY;   // la page reste où elle est
      actifs.has(nom) ? retirerModule(nom) : activerModule(nom);
      const garder = () => { if (scrollX !== x || scrollY !== y) scrollTo(x, y); };
      garder(); requestAnimationFrame(garder);
    };
    $("#modules").replaceChildren(choix, aide);
  }
  const titre = new Option(actifs.size ? `${actifs.size} module${actifs.size > 1 ? "s" : ""} actif${actifs.size > 1 ? "s" : ""} — ajouter…` : "Ajouter un module…", "");
  titre.disabled = true; titre.selected = true;
  choix.replaceChildren(titre, ...MODULES.map(M => {
    const o = new Option(`${actifs.has(M.nom) ? "✓ " : "\u2003"}${M.nom}`, M.nom);
    o.title = M.description + (actifs.has(M.nom) ? " (choisir pour le retirer)" : ""); return o;
  }));
  choix.value = "";
}

// ---------------------------------------------------------------- mesure de la correction ppm (menu de gauche)
// L'ancien module « Correction PPM » vit dans le volet repliable sous le champ « Correction ppm » : il ne tourne
// (abonné aux IQ) que pendant que le volet est ouvert ; le fermer arrête aussi un test 4G et rétablit les réglages.
let outilPpm = null;
function ouvrirOutilPpm() {
  if (outilPpm) return;
  const m = new CorrectionPPM(); m.nom = CorrectionPPM.nom; m._abos = []; m.ctx = contexte(m);
  try {
    m.demarrer(); $("#ppm-mesure").replaceChildren(m.creerPanneau()); outilPpm = m;
    $("#ppm-mesure").scrollIntoView({ block: "nearest", behavior: "smooth" });   // en bas de la colonne : on le montre
  }
  catch (e) { console.error(e); for (const [s, f] of m._abos) abonnes[s].delete(f); erreur(`Mesure de l'erreur de la clé impossible : ${e.message}`); $("#ppm-outil").open = false; }
}
function fermerOutilPpm() {
  const m = outilPpm; if (!m) return;
  outilPpm = null;
  for (const [s, f] of m._abos) abonnes[s].delete(f);
  try { m.arreter(); } catch (e) { console.error(e); }
  $("#ppm-mesure").replaceChildren();
  $("#ppm-outil").open = false;
}
$("#ppm-outil").addEventListener("toggle", e => e.target.open ? ouvrirOutilPpm() : fermerOutilPpm());

// ---------------------------------------------------------------- démarrage de la page
const compatible = "usb" in navigator;
$("#b-cle").disabled = !compatible;
if (!compatible) erreur("Ce navigateur ne gère pas WebUSB : la clé ne peut pas être utilisée. Essayez Chrome, Edge ou Opera sur ordinateur ou Android.");
else statut("Branchez la clé puis cliquez sur « Connecter la clé ».");
reglerMode(R.mode);
majVfo(); majEtat(); listeModules();
restauration = true; [...R.modules].forEach(activerModule); restauration = false;
modulesRemis = true;
if ($(".menu-voix")?.getAttribute("aria-pressed") === "true") reglerSynthese(true);
requestAnimationFrame(dessiner);
// Présence : toutes les 30 s, un numéro tiré au hasard à l'ouverture de la page (gardé en mémoire,
// rien n'est stocké dans le navigateur), si une clé est en réception, son tuner et son type (identifiant
// USB, fabricant et produit, jamais le numéro de série) et les modules ouverts. Un signal part aussi tout
// de suite quand une clé est ouverte (ev=branche) ou refusée faute de tuner géré (ev=refus).
// Sert seulement aux statistiques anonymes de SDR Web (stats/presence.py du serveur, page /visites/sdr-web.html).
function typeCle(s) {
  const u = s?.usb; if (!u) return "";
  const id = [u.vendorId, u.productId].map(n => n.toString(16).padStart(4, "0")).join(":");
  return `${id} ${s.fabricant ?? u.manufacturerName ?? ""} ${s.modele ?? u.productName ?? ""}`.replace(/\s+/g, " ").trim().slice(0, 80);
}
function signalerPresence({ fin = false, ev = "", t = null, k = null } = {}) {
  signalerPresence.id ??= crypto.getRandomValues(new Uint32Array(2)).reduce((s, x) => s + x.toString(36).padStart(7, "0"), "");
  const enCle = source instanceof CleRtlSdr;
  const p = new URLSearchParams({ s: signalerPresence.id, cle: enCle ? 1 : 0 });
  if (fin) p.set("fin", 1);
  const tuner = t ?? (enCle ? source.tuner : "");
  if (tuner) p.set("t", tuner);
  const type = k ?? (enCle ? typeCle(source) : "");
  if (type) p.set("k", type);
  if (R.modules?.length) p.set("m", R.modules.join("|").slice(0, 600));
  if (ev) p.set("ev", ev);
  const url = "/sdr-web/presence?" + p.toString().replace(/\+/g, "%20");
  if (fin) navigator.sendBeacon?.(url); else fetch(url, { cache: "no-store", keepalive: true }).catch(() => {});
}
let attentePresence = null;
function presenceBientot() {      // après un changement de modules (regroupe les changements rapprochés)
  if (restauration) return;
  clearTimeout(attentePresence); attentePresence = setTimeout(() => signalerPresence(), 3000);
}
signalerPresence(); setInterval(signalerPresence, 30000);
addEventListener("pagehide", () => signalerPresence({ fin: true }));
navigator.usb?.addEventListener("disconnect", e => { if (source?.usb === e.device) { erreur("La clé a été débranchée."); source = null; majEtat(); } });

// ---------------------------------------------------------------- diagnostic joint au signalement
const arrondi = (x, n = 1) => Number.isFinite(x) ? +x.toFixed(n) : null;
function rapportDiagnostic() {
  const i = source?.infos?.() || {};
  const type = !source ? "aucune" : source instanceof CleRtlSdr ? "clé" : source instanceof SourceSimulation ? "simulation" : "fichier";
  let bruit = null, crete = null;
  if (dernierSpectre) {
    const valeurs = [...dernierSpectre].sort((a, b) => a - b);
    bruit = valeurs[Math.floor(valeurs.length * 0.2)]; crete = valeurs.at(-1);
  }
  const modules = {};
  for (const [nom, m] of actifs) {
    try { modules[nom] = m.diagnostic?.() ?? null; }
    catch { modules[nom] = null; }
  }
  const dr = debitRecu();
  return {
    v: "20261126-signalement", date: new Date().toISOString(),
    navigateur: navigator.userAgent.slice(0, 256), plateforme: navigator.userAgentData?.platform ?? null,
    webusb: !!navigator.usb,
    source: { type, modele: i.modele ?? null, fabricant: i.fabricant ?? null, tuner: i.tuner ?? null,
      couverture: i.couverture ?? null, paliers: i.gains?.length ?? null },
    reglages: { centre: R.centre, vfo: frequence(), taux: R.taux, mode: R.mode, largeur: largeur(), gain: R.gain,
      ppm: R.ppm, agc: R.agc, direct: R.direct, convertisseur: R.convertisseur, squelch: R.squelch },
    reception: { secondes: source && debit.debut ? Math.round((performance.now() - debit.debut) / 1000) : null,
      debit: dr === null ? null : arrondi(100 * dr), saturation: arrondi(100 * tauxSat, 3),
      bruit: arrondi(bruit), crete: arrondi(crete), niveauVFO: arrondi(chaine?.niveau) },
    modules,
  };
}

$("#b-signalement").addEventListener("click", () => {
  try {
    sessionStorage.removeItem("sdr-web:diagnostic");
    const rapport = rapportDiagnostic();
    const encodeur = new TextEncoder();
    let diagnostic = JSON.stringify(rapport);
    if (encodeur.encode(diagnostic).length > 3000) {
      rapport.modules = Object.keys(rapport.modules);
      diagnostic = JSON.stringify(rapport);
    }
    if (encodeur.encode(diagnostic).length <= 3000) sessionStorage.setItem("sdr-web:diagnostic", diagnostic);
  } catch { /* Le formulaire reste accessible si la capture du diagnostic échoue. */ }
});
