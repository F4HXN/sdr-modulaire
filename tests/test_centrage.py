"""Spectre centré sur le VFO et bouton « Centrer » (accord au milieu du signal), source simulée.

    QT_QPA_PLATFORM=offscreen HOME=$(mktemp -d) python3 -m tests.test_centrage

L'émetteur NFM simulé est à 145,500 MHz (centre d'ouverture 145,300 + 200 kHz).
"""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

NFM = 145_500_000


def main():
    app = QApplication(sys.argv)
    from sdrmod.ui.fenetre import FenetrePrincipale
    f = FenetrePrincipale(source="simulation")
    f.resize(1400, 860)
    f.show()
    journal = []

    def etape(t, action):
        QTimer.singleShot(t, action)

    def verifier(cond, msg):
        journal.append(("OK  " if cond else "ÉCHEC ") + msg)

    def geo():
        return f.vue._geometrie or (0, 0, 0)

    etape(100, f.demarrer)
    etape(200, lambda: f.regler_mode("NFM"))
    etape(250, lambda: f.regler_frequence(NFM + 3_000))
    etape(1500, lambda: verifier(abs(geo()[1] - f.reglages.frequence) < f.reglages.taux / 1000
                                 and abs(geo()[2] - 0.7 * f.reglages.taux) < f.reglages.taux / 100,
                                 f"VFO au milieu : spectre centré sur {geo()[1] / 1e6:.4f} MHz, "
                                 f"{geo()[2] / 1e3:.0f} kHz affichés"))
    def alignement():
        import numpy as np
        db, x = f.vue.dernier_spectre(), f.vue.x * 1e6
        br = f.vue.img.mapRectToParent(f.vue.img.boundingRect())
        cols = f.vue._buf.shape[1]
        j = int(np.argmax(f.vue._buf[-1]))
        fw = (br.x() + (j + 0.5) * br.width() / cols) * 1e6
        fs = x[int(np.argmax(db))]
        largeur = br.width() / cols * 1e6
        verifier(abs(fw - fs) <= largeur, f"waterfall aligné sur le spectre : pic à {fs / 1e6:.5f} MHz, "
                                          f"colonne à {fw / 1e6:.5f} MHz ({fw - fs:+.0f} Hz, colonne de {largeur:.0f} Hz)")
    etape(1520, alignement)
    etape(1550, f.centrer_sur_signal)
    etape(1900, lambda: verifier(abs(f.reglages.frequence - NFM) < 300,
                                 f"Centrer : {f.reglages.frequence / 1e6:.5f} MHz (émetteur à 145,50000) — {f.statusBar().currentMessage()}"))
    etape(2200, lambda: f.regler_frequence(NFM - 3_000))
    etape(2300, lambda: f.vue._buf.__setitem__((slice(None), slice(None)), -150.0))
    etape(3000, lambda: f.regler_frequence(NFM + 40_000))          # petit déplacement : pas de réaccord
    etape(3600, lambda: verifier(abs(geo()[1] - (NFM + 40_000)) < 3_000 and (f.vue._buf > -149).any(),
                                 "accord proche : affichage recentré, waterfall gardé (glissé)"))
    etape(3900, lambda: f.regler_frequence(146_500_000))           # loin : clé réaccordée
    etape(4900, lambda: verifier(abs(geo()[1] - 146_500_000) < 3_000
                                 and 0.05 * f.reglages.taux <= f.reglages.decalage <= 0.15 * f.reglages.taux,
                                 f"accord lointain : clé réaccordée, VFO à {f.reglages.decalage / 1e3:.0f} kHz du centre"))
    etape(5200, f.centrer_sur_signal)
    etape(5500, lambda: verifier(f.reglages.frequence == 146_500_000, "Centrer sans signal : fréquence inchangée"))
    etape(5800, lambda: f.panneau.vfo_milieu.setChecked(False))
    etape(6800, lambda: verifier(abs(geo()[2] - f.reglages.taux) < 1, "VFO au milieu décoché : toute la bande"))
    etape(7000, f.close)
    etape(7200, app.quit)
    app.exec()
    print("\n".join(journal))
    return 0 if all(j.startswith("OK") for j in journal) else 1


if __name__ == "__main__":
    sys.exit(main())
