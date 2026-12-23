"""Cycles WSPR avec un son irrégulier (réseau, Wi-Fi) : retards, trous, cycle pris en route. Demande wsprsim et wsprd.

    python3 -m tests.test_wspr_cadence
"""

import os
import shutil
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np

from tests import test_decodeur_wspr as T

M, TAUX, BLOC = T.M, T.TAUX, 2_400


def recevoir(module_wspr, son, arrivees):
    """Joue les blocs à leurs heures d'arrivée (s depuis le début du cycle, None : bloc perdu) → indicatifs, bilan."""
    with TemporaryDirectory(prefix="test-wspr-") as dossier:
        ctx = SimpleNamespace(frequence=lambda: T.ACCORD, mode=lambda: "USB", dossier_donnees=lambda nom: Path(dossier),
                              bus=SimpleNamespace(abonner=lambda *a: None, desabonner=lambda *a: None, publier=lambda *a: None))
        m = module_wspr.DecodeurWSPR(ctx)
        m.demarrer()
        utc0 = (int(time.time()) // 120 - 3) * 120
        for k, a in enumerate(arrivees):
            if a is not None:
                m._recevoir(son[k * BLOC:(k + 1) * BLOC], TAUX, int((utc0 + a) * 1e9))
        fin = time.monotonic() + 40
        time.sleep(0.5)
        while m.resultats.empty() and time.monotonic() < fin and (m.travaux.qsize() or getattr(m, "decode", False)):
            time.sleep(0.1)
        r = None if m.resultats.empty() else {s["indicatif"]: s for s in m.resultats.get()[1]}
        m.arreter()
        return r


def cas(son):
    n = len(son) // BLOC
    juste = [(k + 1) * BLOC / TAUX for k in range(n)]
    rng = np.random.default_rng(4)
    gigue = [a + float(rng.uniform(0, 0.3)) for a in juste]
    bloque = [max(a, 53.0) if 50 < a < 53 else a for a in juste]                    # 3 s bloquées, puis tout d'un coup
    long = [max(a, 72.0) if 60 < a < 72 else a for a in juste]                      # 12 s bloquées
    perdu = [None if 40 < a < 42 else a for a in juste]                             # 2 s perdues
    retard = [a + (1.5 if a < 5 else 0) for a in juste]                             # première heure prise en retard
    return {"régulier": juste, "irrégulier (0 à 0,3 s)": gigue, "bloqué 3 s": bloque, "bloqué 12 s": long, "2 s perdues": perdu,
            "départ en retard": retard, "pris en route à 8 s": [None if a < 8 else a for a in juste],
            "pris en route à 30 s": [None if a < 30 else a for a in juste]}


def main() -> int:
    if not (shutil.which("wsprd") and shutil.which("wsprsim")):
        print("wsprd ou wsprsim introuvable (paquet wsjtx) : test sauté")
        return 0
    n = M.CYCLE * TAUX
    son = np.random.default_rng(7).normal(size=n) + T.balise("F4XYZ JN33 30", 1_520.0, -15.0, n)
    son = (son / np.max(np.abs(son)) * 0.3).astype(np.float32)
    ok = True
    for nom, arrivees in cas(son).items():
        r = recevoir(M, son, arrivees)
        if nom.endswith("30 s"):
            bon, detail = r is None, "cycle incomplet, pas décodé"
        else:
            bon = bool(r) and "F4XYZ" in r and abs(r["F4XYZ"]["dt"]) < 1.2
            detail = f"F4XYZ {r['F4XYZ']['snr']:+d} dB, Δt {r['F4XYZ']['dt']:+.1f} s" if r and "F4XYZ" in r else f"rien ({r})"
        ok &= bon
        print(f"{'OK  ' if bon else 'ÉCHEC'} {nom} : {detail}", flush=True)
    print("\nRÉSULTAT :", "TOUT OK" if ok else "ÉCHECS")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
