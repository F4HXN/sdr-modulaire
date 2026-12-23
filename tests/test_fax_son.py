"""Fax météo par le son du PC (radio réglée à la main) : aucune fréquence connue, la carte est reçue quand même.

La source est fictive : elle rend le son d'une carte d'essai, trois fois plus vite que le temps réel (à dix fois, un portable perd des blocs).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_fax_son [capture.png]
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-fax-")
CONFIG = Path(os.environ["HOME"]) / ".config/sdr-modulaire"
(CONFIG / "modules").mkdir(parents=True)
shutil.copy(Path(__file__).resolve().parent.parent / "modules-a-telecharger/fax_meteo.py", CONFIG / "modules")

import numpy as np
from PySide6.QtWidgets import QApplication

from tests.test_fax_meteo import FS, PPM, comparer, lire_png, valeurs_emises


def main() -> None:
    app = QApplication(sys.argv[:1])
    from sdrmod.__main__ import appliquer_theme_sombre
    app.setStyle("Fusion")
    appliquer_theme_sombre(app)
    from sdrmod.sources import SOURCES
    from sdrmod.sources.base import Source
    journal = []

    def verifier(cond, msg):
        journal.append(bool(cond))
        print(("OK  " if cond else "ÉCHEC ") + msg, flush=True)

    def attendre(cond, s=5.0):
        fin = time.monotonic() + s
        while time.monotonic() < fin and not cond():
            app.processEvents()
            time.sleep(0.01)
        return cond()

    v, attendu = valeurs_emises(0.5)
    v = v[: int((5.5 + (60 + 40) * 0.5 * (1 + PPM * 1e-6)) * FS)]
    son = np.repeat(v, 48_000 // FS)
    son = 0.2 * np.cos(2 * np.pi * np.cumsum(1500 + 800 * son) / 48_000)
    son = (son + np.random.default_rng(2).normal(0, 0.03, len(son))).astype(np.float32)

    class Son(Source):
        nom, audio, ecoute = "Son d'essai", True, False
        emet, pos = False, 0

        def __init__(self, *_a, **_k): Son.derniere = self
        def ouvrir(self, taux, frequence): pass
        def fermer(self): pass
        def gains(self): return []
        def infos(self): return {"modele": "essai"}
        def regler_frequence(self, f): pass

        def lire(self, n):
            time.sleep(n / 48_000 / 3)
            if not self.emet:
                return np.zeros(n, np.float32)
            x = son[self.pos:self.pos + n]
            self.pos += n
            return np.concatenate([x, np.zeros(n - len(x), np.float32)])

    SOURCES["son_pc"] = Son
    from sdrmod.ui.fenetre import FenetrePrincipale
    f = FenetrePrincipale(source="son_pc")
    f.show()
    f.activer_module("Fax météo (WEFAX)")
    m = f.modules.actifs["Fax météo (WEFAX)"]
    m.c_station.setCurrentIndex(1)
    m.c_station.activated.emit(1)
    verifier(attendre(lambda: f.moteur.actif and m.etat["couvert"]), f"station choisie : réception par le son ({m.statut.text()})")
    Son.derniere.emet = True
    attendre(lambda: Son.derniere.pos >= len(son), 40)
    attendre(lambda: False, 0.6)
    verifier("calée" in m.statut.text(), f"carte reçue ({m.statut.text()})")
    m.b_fin.click()
    attendre(lambda: False, 0.7)
    pngs = list(m.dossier.glob("*.png"))
    ecart = comparer(lire_png(pngs[0])[:98], attendu)[0] if pngs else 9
    verifier(ecart < 0.1 and not m.etat["perdus"], f"carte fidèle (écart {ecart:.3f}, {m.etat['perdus']} bloc perdu)")
    f.moteur.arreter()
    print("\nRÉSULTAT :", "TOUT OK" if all(journal) else "ÉCHECS", flush=True)
    os._exit(0 if all(journal) else 1)


if __name__ == "__main__":
    main()
