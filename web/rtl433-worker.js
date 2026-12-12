// SPDX-License-Identifier: MIT
// rtl_433 (GPL-2.0-or-later, voir rtl433/SOURCES.txt) compilé en WebAssembly, dans son propre fil.
// Reçoit des blocs CU8 à 240 kHz centrés sur 433,92 MHz ; renvoie chaque trame décodée (objet JSON de rtl_433).
importScripts("./rtl433/rtl433.js?v=20261203-wasm");

const TAUX = 240_000;
const FREQUENCE = 433_920_000;
let tampon = 0, taille = 0;

const moteur = creerRtl433({
  locateFile: nom => new URL(`./rtl433/${nom}?v=20261203-wasm`, self.location).href,
  print: ligne => {
    if (!ligne.startsWith("{")) return;
    try { postMessage({ trame: JSON.parse(ligne) }); } catch { /* ligne incomplète */ }
  },
  printErr: () => {},
});

moteur.then(mod => {
  postMessage({ pret: mod._r433_demarrer(TAUX, FREQUENCE) });
}).catch(e => postMessage({ erreur: String(e) }));

self.onmessage = async ({ data: { iq } }) => {
  try {
    const mod = await moteur;
    if (iq.length > taille) {
      if (tampon) mod._free(tampon);
      tampon = mod._malloc(iq.length);
      if (!tampon) throw new Error("mémoire indisponible");
      taille = iq.length;
    }
    mod.HEAPU8.set(iq, tampon);
    mod._r433_traiter(tampon, iq.length);
  } catch (e) {
    postMessage({ erreur: String(e) });
  }
};
