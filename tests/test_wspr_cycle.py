"""Barre du cycle WSPR : place (entre « Bande » et le tableau), avancement et couleurs (HOME temporaire).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_wspr_cycle [capture.png]
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-wspr-")
MODULES = Path(os.environ["HOME"]) / ".config/sdr-modulaire/modules"
MODULES.mkdir(parents=True)
shutil.copy(Path(__file__).resolve().parent.parent / "modules-a-telecharger/decodeur_wspr.py", MODULES)

import numpy as np
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication


def main() -> None:
    app = QApplication(sys.argv[:1])
    from sdrmod.__main__ import appliquer_theme_sombre
    app.setStyle("Fusion")
    appliquer_theme_sombre(app)
    from sdrmod.sources import SOURCES
    from sdrmod.sources.simulation import SourceSimulation
    SOURCES["simulation"] = SourceSimulation
    from sdrmod.ui.fenetre import FenetrePrincipale
    journal = []

    def verifier(cond, msg):
        journal.append(bool(cond))
        print(("OK  " if cond else "ÉCHEC ") + msg, flush=True)

    def tourner(s=0.4):
        fin = time.monotonic() + s
        while time.monotonic() < fin:
            app.processEvents()
            time.sleep(0.01)

    f = FenetrePrincipale(source="simulation")
    f.resize(1300, 700)
    f.show()
    f.activer_module("Décodeur WSPR")
    m = f.modules.actifs["Décodeur WSPR"]
    tourner()
    y = lambda w: w.mapTo(m.contenu, QPoint(0, 0)).y()
    verifier(max(y(w) + w.height() for w in m.commandes) <= y(m.cycle) and y(m.cycle) + m.cycle.height() <= y(m.table),
             "barre entre la ligne Bande et le tableau")
    verifier(m.cycle.text() == "Pas de réception" and m.cycle.value() == 0 and "arrêtée" in m.etat.text() or "bande" in m.etat.text(),
             f"réception arrêtée : la barre n'avance pas, et c'est dit ({m.etat.text()})")
    i = m.bande.findData("40 m")
    m.bande.setCurrentIndex(i)
    m._accorder(i)
    tourner(1.0)
    verifier(f.moteur.actif and m.reglage[:2] == (7_038_600, "USB"), "choisir une bande démarre la réception, en USB sur 7,0386 MHz")
    avant = m.cycle.value()
    tourner(1.2)
    ecart = (m.cycle.value() - avant) % 480
    verifier(3 <= ecart <= 7 and abs(m.cycle.value() / 4 - time.time() % 120) < 1.5, "elle avance à l'heure UTC")
    m.minuterie.stop()
    f.moteur.arreter()
    m.dernier_audio, m.tampon = time.time_ns(), None
    m._montrer_cycle(120 * 1000 + 30)
    verifier(m.cycle.text() == "Prochain cycle dans 90 s" and "#1f4fa8" in m.cycle.styleSheet(), "cycle pris en route : bleu, attente")
    m.reglage, m.tampon, m.dernier_audio = (14_095_600, "USB", 0), np.zeros(1), time.time_ns()
    m.flux, m.recus = (m.reglage, 48_000), 70 * 48_000
    m._montrer_cycle(120 * 1000 + 72)
    verifier(m.cycle.text() == "Réception · 72 / 120 s" and "#2e7d32" in m.cycle.styleSheet() and m.cycle.value() == 288,
             "cycle enregistré : vert, 72 / 120 s")
    if len(sys.argv) > 1:
        f.grab().save(sys.argv[1])
    m.dernier_audio -= 5_000_000_000
    m._montrer_cycle(120 * 1000 + 73)
    verifier(m.cycle.text() == "Pas de réception", "son coupé : plus de vert")
    m.tampon, m.decode = None, True
    m._montrer_cycle(120 * 1000 + 116)
    verifier(m.cycle.text() == "Décodage…" and "#a86400" in m.cycle.styleSheet(), "décodage : ambre")
    f.moteur.arreter()
    print("\nRÉSULTAT :", "TOUT OK" if all(journal) else "ÉCHECS", flush=True)
    os._exit(0 if all(journal) else 1)


if __name__ == "__main__":
    main()
