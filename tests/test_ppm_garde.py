"""La correction ppm est gardée dès qu'on la change et redonnée à la clé à chaque démarrage (fausse clé).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_ppm_garde
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-ppm-")

from PySide6.QtWidgets import QApplication


def main():
    app = QApplication(sys.argv[:1])
    from sdrmod.sources import SOURCES
    from sdrmod.sources.simulation import SourceSimulation
    recus = []

    class Cle(SourceSimulation):
        def __init__(self, index=0, serie=""):
            super().__init__()

        def regler_ppm(self, ppm):
            recus.append(ppm)
    SOURCES["rtlsdr"] = Cle
    from sdrmod.ui.fenetre import FenetrePrincipale
    journal = []

    def verifier(cond, msg):
        journal.append(bool(cond))
        print(("OK  " if cond else "ÉCHEC ") + msg)

    def tourner(s=0.4):
        fin = time.monotonic() + s
        while time.monotonic() < fin:
            app.processEvents()
            time.sleep(0.01)

    f = FenetrePrincipale(source="rtlsdr")
    f.show()
    f.demarrer()
    f.panneau.ppm.setValue(-11)
    tourner()
    verifier(recus == [-11], "changement appliqué à la clé en marche")
    fichier = Path(os.environ["HOME"]) / ".config/sdr-modulaire/reglages.json"
    verifier(fichier.exists() and json.loads(fichier.read_text())["ppm"] == -11, "enregistré aussitôt, sans fermer")
    f.moteur.arreter()                  # pas de close() : comme un arrêt brutal
    f.hide()

    recus.clear()
    g = FenetrePrincipale(source="rtlsdr")
    g.show()
    verifier(g.panneau.ppm.value() == -11, "redémarrage : valeur affichée")
    g.demarrer()
    verifier(recus == [-11], "Démarrer : valeur redonnée à la clé")
    recus.clear()
    g.panneau.taux.setCurrentIndex(0 if g.panneau.taux.currentIndex() else 1)
    tourner()
    verifier(recus == [-11], "changement d'échantillonnage : valeur redonnée")
    g.close()
    verifier(json.loads(fichier.read_text())["ppm"] == -11, "toujours là après fermeture")
    return 0 if all(journal) else 1


if __name__ == "__main__":
    sys.exit(main())
