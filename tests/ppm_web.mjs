// Aide de tests/test_correction_ppm_web.py : passe des signaux (float32 entrelacés I/Q) à web/ppm.js.
// node tests/ppm_web.mjs <dossier> : lit cas.json, écrit resultats.json.
import { readFileSync, writeFileSync } from "node:fs";
import { mesure4g, resoudre, MesureEcart } from "../web/ppm.js";

const dossier = process.argv[2];
const cas = JSON.parse(readFileSync(`${dossier}/cas.json`, "utf8"));
const lire = nom => {
  const b = readFileSync(`${dossier}/${nom}`), x = new Float32Array(b.buffer, b.byteOffset, b.length / 4);
  const re = new Float32Array(x.length / 2), im = new Float32Array(x.length / 2);
  for (let k = 0; k < re.length; k++) { re[k] = x[2 * k]; im[k] = x[2 * k + 1]; }
  return [re, im];
};
const res = { quatreG: {}, ecart: null };
for (const c of cas.quatreG) {
  const t0 = performance.now();
  res.quatreG[c.nom] = [...mesure4g(...lire(c.fichier)), performance.now() - t0];
}
for (const r of cas.resoudre) res[r.nom] = resoudre(new Map(r.mesures), r.ppm);
const e = cas.ecart, [re, im] = lire(e.fichier), m = new MesureEcart(), n = e.taux / 20;
for (let i = 0; i + n <= re.length; i += n) m.traiter(re.subarray(i, i + n), im.subarray(i, i + n), e.centre, e.taux, e.vfo, e.ppm, i);
res.ecart = m.ecart(); res.snr = m.snr;
writeFileSync(`${dossier}/resultats.json`, JSON.stringify(res));
