"""Correction PPM dans le panneau Réglages (volet « Mesurer l'erreur de la clé »), fenêtre hors écran.

Vérifie : plus de module « Correction PPM » (une ancienne copie installée est ignorée), mesure démarrée
à l'ouverture du volet et arrêtée à sa fermeture, écart mesuré sur une porteuse décalée de +400 Hz,
« Corriger » qui règle « Correction (ppm) ».

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_correction_ppm_interface [capture.png]
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-ppm-")      # réglages et modules de test, jetables
RACINE = Path(__file__).resolve().parent.parent
modules_utilisateur = Path(os.environ["HOME"]) / ".config" / "sdr-modulaire" / "modules"
modules_utilisateur.mkdir(parents=True)
# ancienne copie du module téléchargé : la version du 10/12/2026, encore présente chez les utilisateurs
(modules_utilisateur / "correction_ppm.py").write_text(
    (RACINE / "sdrmod" / "correction_ppm.py").read_text().replace("from .dsp", "from sdrmod.dsp")
    .replace("from .modules", "from sdrmod.modules"))

import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from sdrmod.__main__ import appliquer_theme_sombre


def main():
    sortie = sys.argv[1] if len(sys.argv) > 1 else None
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    appliquer_theme_sombre(app)
    from sdrmod.ui.fenetre import FenetrePrincipale

    f = FenetrePrincipale(source="simulation")
    f.resize(1400, 900)
    f.show()
    p = f.panneau
    journal = []

    def verifier(cond, msg):
        journal.append(("OK  " if cond else "ÉCHEC ") + msg)

    def abonnes_iq():
        return len(f.bus._abonnes.get("iq", ()))

    verifier("Correction PPM" not in f.modules.classes, "plus de module « Correction PPM » (copie installée ignorée)")
    verifier(not p.zone_mesure_ppm.isVisibleTo(p) and f.mesure_ppm is None, "volet replié au départ, mesure arrêtée")
    p.ppm.setValue(3)
    iq0 = abonnes_iq()

    def ouvrir():
        p.b_mesure_ppm.setChecked(True)
        verifier(f.mesure_ppm is not None and abonnes_iq() == iq0 + 1, "volet ouvert : mesure abonnée aux IQ")
        verifier(p.zone_mesure_ppm.isVisibleTo(p), "volet ouvert : contenu affiché")

    taux, centre = 960_000, f.reglages.frequence - 96_000
    phase = [0.0]

    def envoyer():                       # 50 ms d'IQ : porteuse à VFO + 400 Hz (récepteur arrêté)
        n = taux // 20
        w = 2 * np.pi * (f.reglages.frequence + 400 - centre) / taux
        ph = phase[0] + w * np.arange(n)
        phase[0] = float(ph[-1] + w)
        bruit = (np.random.standard_normal(n) + 1j * np.random.standard_normal(n)) * 0.003
        f.bus.publier("iq", (0.3 * np.exp(1j * ph) + bruit).astype(np.complex64), centre, taux)

    minuterie = QTimer()
    minuterie.timeout.connect(envoyer)

    def mesurer():
        m = f.mesure_ppm
        texte = m.l_ecart.text()
        print("   écart :", texte, "|", m.b_corr.text())
        verifier(texte.startswith("Écart : +400 Hz"), "écart mesuré +400 Hz")
        verifier(m.l_ppm.text() == "Correction actuelle de la clé : +3 ppm", "correction actuelle affichée (+3 ppm)")
        cible = 3 - round(400 / f.reglages.frequence * 1e6)
        m.b_corr.click()
        verifier(p.ppm.value() == cible, f"« Corriger » règle Correction (ppm) à {cible:+d}")
        if sortie:
            f.grab().save(sortie)
        m.l_test.setText("\n".join(["816 MHz : 4G reçue, écart +120 Hz"] * 5 + [
            "Erreur de la clé : +0,15 ppm (3 relais d'accord sur 3 reçus) ; réglage conseillé : +0"]))

    def fermer():
        minuterie.stop()
        ancienne = f.mesure_ppm
        lib = ancienne.l_test
        cadre = lib.parentWidget()
        verifier(lib.text().endswith("+0") and lib.height() >= lib.heightForWidth(lib.width())
                 and lib.geometry().bottom() <= cadre.height(), "résultat du test 4G : dernière ligne entière")
        p.b_mesure_ppm.setChecked(False)
        verifier(not ancienne.minuterie.isActive() and not ancienne._fil.is_alive(),
                 "volet fermé : minuterie et fil de calcul arrêtés")
        verifier(f.mesure_ppm is None and abonnes_iq() == iq0, "volet fermé : mesure arrêtée et désabonnée")
        verifier(not p.zone_mesure_ppm.isVisibleTo(p) and p.zone_mesure_ppm.layout().count() == 0,
                 "volet fermé : contenu retiré")
        p.b_mesure_ppm.setChecked(True)
        verifier(f.mesure_ppm is not None and abonnes_iq() == iq0 + 1, "réouverture : mesure relancée")

    QTimer.singleShot(100, ouvrir)
    QTimer.singleShot(200, lambda: minuterie.start(50))
    QTimer.singleShot(3200, mesurer)
    QTimer.singleShot(3400, fermer)
    QTimer.singleShot(3600, f.close)
    QTimer.singleShot(3800, app.quit)
    app.exec()
    verifier(f.mesure_ppm is None, "fermeture de l'application : mesure arrêtée")
    print("\n".join(journal))
    shutil.rmtree(os.environ["HOME"], ignore_errors=True)
    return 0 if all(j.startswith("OK") for j in journal) else 1


if __name__ == "__main__":
    sys.exit(main())
