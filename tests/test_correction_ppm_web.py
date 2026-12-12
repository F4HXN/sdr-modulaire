"""Correction PPM de SDR Web (web/ppm.js) comparée au module de l'application (correction_ppm.py).

Mêmes signaux synthétiques que tests/test_correction_ppm.py : OFDM 4G (préfixe cyclique, 15 kHz) d'une
clé à -10,3 ppm sur les cinq canaux, réglage -5 (écart direct) et 0 (écart replié), bruit seul ; émetteur
NFM décalé de +2 340 Hz pour la mesure sur la fréquence écoutée. Il faut Node.js.

    python3 -m tests.test_correction_ppm_web
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

from tests.test_correction_ppm import C, ofdm, alea

RACINE = Path(__file__).resolve().parent.parent
ERREUR = -10.3


def ecrire(dossier: Path, nom: str, x: np.ndarray) -> str:
    np.stack((x.real, x.imag), axis=1).astype(np.float32).tofile(dossier / nom)
    return nom


def main() -> int:
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        cas = {"quatreG": [], "resoudre": []}
        py = {}
        for ppm in (-5, 0):
            for f in C.FREQS:
                dec = (ppm - ERREUR) * f * 1e-6
                x = (ofdm(int(C.DUREE * C.FS), dec) * 0.2
                     + 0.005 * (alea.normal(size=int(C.FS)) + 1j * alea.normal(size=int(C.FS)))).astype(np.complex64)
                nom = f"4g_{ppm}_{f / 1e6:.0f}"
                cas["quatreG"].append({"nom": nom, "fichier": ecrire(d, nom + ".f32", x)})
                py[nom] = C.mesure_4g(x)
        x = (0.005 * (alea.normal(size=int(C.FS)) + 1j * alea.normal(size=int(C.FS)))).astype(np.complex64)
        cas["quatreG"].append({"nom": "bruit", "fichier": ecrire(d, "bruit.f32", x)})
        py["bruit"] = C.mesure_4g(x)
        for ppm in (-5, 0):
            mesures = [[f, py[f"4g_{ppm}_{f / 1e6:.0f}"][0]] for f in C.FREQS]
            cas["resoudre"].append({"nom": f"resoudre_{ppm}", "ppm": ppm, "mesures": mesures})
            py[f"resoudre_{ppm}"] = C.resoudre(dict(mesures), ppm)
        vfo, taux = 439_150_000, 960_000
        centre = vfo - taux * 0.1
        t = np.arange(taux * 4) / taux
        phase = 2 * np.pi * (vfo + 2_340 - centre) * t + 2.5 * np.sin(2 * np.pi * 700 * t)
        x = 0.3 * np.exp(1j * phase) + 0.01 * (alea.normal(size=len(t)) + 1j * alea.normal(size=len(t)))
        cas["ecart"] = {"fichier": ecrire(d, "ecart.f32", x), "vfo": vfo, "centre": centre, "taux": taux, "ppm": -5}
        (d / "cas.json").write_text(json.dumps(cas))
        subprocess.run(["node", str(RACINE / "tests" / "ppm_web.mjs"), str(d)], check=True)
        js = json.loads((d / "resultats.json").read_text())

    res = []
    def ok(cond, texte):
        res.append(("OK " if cond else "ÉCHEC") + "  " + texte)
    for c in cas["quatreG"]:
        n = c["nom"]
        (dp, qp, kp), (dj, qj, kj, ms) = py[n], js["quatreG"][n]
        ok(abs(dp - dj) < 1 and abs(qp - qj) < 1e-3 and abs(kp - kj) < 1e-3 and C.bonne(qp, kp) == C.bonne(qj, kj),
           f"{n} : JS {dj:+.1f} Hz q {qj:.3f} k {kj:.3f} / Python {dp:+.1f} Hz q {qp:.3f} k {kp:.3f} ({ms:.0f} ms)")
    for ppm in (-5, 0):
        gp, gj = py[f"resoudre_{ppm}"], js[f"resoudre_{ppm}"]
        vj = float(np.median(gj)) if gj else None
        ok(len(gp) == len(gj) and vj is not None and abs(vj - float(np.median(gp))) < 0.01 and abs(vj - ERREUR) < 0.3,
           f"résolution depuis {ppm:+d} ppm : JS {vj and round(vj, 2)} ({len(gj)} relais) / Python {round(float(np.median(gp)), 2)} ({len(gp)}), attendu {ERREUR}")
    e = js["ecart"]
    ok(e is not None and abs(e[0] - 2_340) < 30, f"fréquence écoutée : écart JS {e and round(e[0])} Hz sur {e and round(e[1], 1)} s (attendu +2 340), S/B {js['snr']:.0f} dB")
    print("\n".join(res))
    return 0 if all(r.startswith("OK") for r in res) else 1


if __name__ == "__main__":
    sys.exit(main())
