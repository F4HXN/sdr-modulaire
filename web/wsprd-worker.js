// SPDX-License-Identifier: GPL-3.0-or-later
// Décodeur WSPR : wsprd de WSJT-X compilé en WebAssembly (wsprd/, voir wsprd/SOURCES.txt).
// Ce fil reçoit les 114 premières secondes d'un cycle WSPR (2 min, minutes paires UTC), les ramène
// à 12 kHz en WAV 16 bits et lance wsprd dessus. Une instance neuve de wsprd sert à chaque cycle
// (son état interne repart de zéro) ; la table des indicatifs hachés est gardée d'un cycle à l'autre.
importScripts("./wsprd/wsprd.js?v=1");

const TAUX_WSPRD = 12000;
const DUREE = 114;                       // s passées à wsprd (émission de 110,6 s à partir de la seconde 1)
let compile = null;                      // module WebAssembly compilé une fois, instancié à chaque cycle
let tableHachage = "";                   // contenu de hashtable.txt de wsprd

const pret = WebAssembly.compileStreaming(fetch(new URL("./wsprd/wsprd.wasm?v=1", self.location)))
  .then(m => { compile = m; postMessage({ pret: true }); })
  .catch(e => postMessage({ erreur: `décodeur indisponible : ${e}` }));

/** Filtre passe-bas (sinc fenêtré, Blackman) puis garde 1 échantillon sur `facteur`. */
function decimer(entree, facteur) {
  const n = 8 * facteur + 1, coupure = 0.45 / facteur, h = new Float32Array(n);
  let somme = 0;
  for (let i = 0; i < n; i++) {
    const x = i - (n - 1) / 2;
    const sinc = x === 0 ? 2 * coupure : Math.sin(2 * Math.PI * coupure * x) / (Math.PI * x);
    const w = 0.42 - 0.5 * Math.cos(2 * Math.PI * i / (n - 1)) + 0.08 * Math.cos(4 * Math.PI * i / (n - 1));
    somme += h[i] = sinc * w;
  }
  for (let i = 0; i < n; i++) h[i] /= somme;
  const sortie = new Float32Array(Math.floor(entree.length / facteur));
  for (let j = 0; j < sortie.length; j++) {
    const centre = j * facteur;
    let acc = 0;
    for (let k = 0; k < n; k++) {
      const idx = centre + k - (n - 1) / 2;
      if (idx >= 0 && idx < entree.length) acc += h[k] * entree[idx];
    }
    sortie[j] = acc;
  }
  return sortie;
}

/** Rééchantillonnage linéaire après filtrage (taux qui ne sont pas multiples de 12 kHz). */
function reechantillonner(entree, taux) {
  if (taux === TAUX_WSPRD) return entree;
  if (taux % TAUX_WSPRD === 0) return decimer(entree, taux / TAUX_WSPRD);
  const filtre = taux > TAUX_WSPRD ? decimer(entree, 1) : entree;
  const sortie = new Float32Array(Math.floor(filtre.length * TAUX_WSPRD / taux));
  for (let j = 0; j < sortie.length; j++) {
    const x = j * taux / TAUX_WSPRD, i = Math.floor(x), f = x - i;
    sortie[j] = (filtre[i] ?? 0) * (1 - f) + (filtre[i + 1] ?? 0) * f;
  }
  return sortie;
}

/** WAV mono 16 bits 12 kHz (en-tête de 44 octets, que wsprd saute). Crête ramenée à 0,5 sans saturer. */
function wav(audio) {
  let crete = 0;
  for (const v of audio) crete = Math.max(crete, Math.abs(v));
  const gain = crete > 0 ? 0.5 / crete : 0;
  const octets = new ArrayBuffer(44 + audio.length * 2), d = new DataView(octets);
  const texte = (pos, s) => { for (let i = 0; i < s.length; i++) d.setUint8(pos + i, s.charCodeAt(i)); };
  texte(0, "RIFF"); d.setUint32(4, 36 + audio.length * 2, true); texte(8, "WAVE");
  texte(12, "fmt "); d.setUint32(16, 16, true); d.setUint16(20, 1, true); d.setUint16(22, 1, true);
  d.setUint32(24, TAUX_WSPRD, true); d.setUint32(28, TAUX_WSPRD * 2, true); d.setUint16(32, 2, true); d.setUint16(34, 16, true);
  texte(36, "data"); d.setUint32(40, audio.length * 2, true);
  for (let i = 0; i < audio.length; i++) d.setInt16(44 + i * 2, Math.max(-32767, Math.min(32767, Math.round(audio[i] * gain * 32767))), true);
  return new Uint8Array(octets);
}

async function decoder({ audio, taux, utc, accord, profond }) {
  const lignes = [];
  const mod = await creerWsprd({
    print: l => lignes.push(l), printErr: () => {},
    instantiateWasm: (imports, rappel) => { WebAssembly.instantiate(compile, imports).then(i => rappel(i)); return {}; },
  });
  const h = new Date(utc);
  const deux = v => String(v).padStart(2, "0");
  // wsprd tire l'heure du cycle du nom du fichier : AAMMJJ_HHMM.wav
  const nom = `${deux(h.getUTCFullYear() % 100)}${deux(h.getUTCMonth() + 1)}${deux(h.getUTCDate())}_${deux(h.getUTCHours())}${deux(h.getUTCMinutes())}.wav`;
  mod.FS.mkdir("/d");
  if (tableHachage) mod.FS.writeFile("/d/hashtable.txt", tableHachage);
  const signal = reechantillonner(audio, taux).subarray(0, DUREE * TAUX_WSPRD);
  mod.FS.writeFile(`/d/${nom}`, wav(signal));
  const args = ["-a", "/d", "-f", (accord / 1e6).toFixed(6), ...(profond ? ["-d"] : []), `/d/${nom}`];
  try {
    mod.callMain(args);
  } catch (e) {
    if (!(e && e.name === "ExitStatus")) throw e;
  }
  try { tableHachage = mod.FS.readFile("/d/hashtable.txt", { encoding: "utf8" }); } catch { /* aucun indicatif haché */ }
  return lignes;
}

self.onmessage = async ({ data }) => {
  try {
    await pret;
    if (!compile) throw new Error("décodeur indisponible");
    const debut = performance.now();
    const lignes = await decoder(data);
    postMessage({ sequence: data.sequence, utc: data.utc, lignes, duree: Math.round(performance.now() - debut) });
  } catch (e) {
    postMessage({ sequence: data.sequence, erreur: String(e) });
  }
};
