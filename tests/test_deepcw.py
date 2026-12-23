"""DeepCW dans le Décodeur CW : texte, bruit seul, changement de station, boutons et choix retenu.
Il faut DeepCW installé (outils/deepcw/installer.sh), sinon l'essai est passé.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_deepcw [capture.png]
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
VRAI = Path(os.environ.get("DEEPCW", Path.home() / ".config/sdr-modulaire/lib/deepcw"))
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-deepcw-")
CONFIG = Path(os.environ["HOME"]) / ".config/sdr-modulaire"
(CONFIG / "modules").mkdir(parents=True)
(CONFIG / "lib").mkdir()
if VRAI.is_dir():
    (CONFIG / "lib/deepcw").symlink_to(VRAI)
shutil.copy(Path(__file__).resolve().parent.parent / "modules-a-telecharger/decodeur_cw.py", CONFIG / "modules")

import numpy as np
from PySide6.QtWidgets import QApplication, QPushButton

from tests.test_decodeur_cw import distance, manipulation

FS = 48_000


def son(texte, note, rng, snr=6, wpm=22, fin=6):
    env = np.concatenate([manipulation(texte, wpm, 8000, rng), np.zeros(fin * 8000, np.float32)])
    env = np.convolve(env, np.hanning(40) / np.hanning(40).sum(), "same")
    t = np.arange(len(env) * 6) / FS
    x = np.interp(t, np.arange(len(env)) / 8000, env) * np.sin(2 * np.pi * note * t)
    return (0.1 * (x + rng.standard_normal(len(x)) * np.sqrt(0.5 / 10 ** (snr / 10) / (2500 / 24000)))).astype(np.float32)


def main():
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    from sdrmod.__main__ import appliquer_theme_sombre
    appliquer_theme_sombre(app)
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
    f.resize(1400, 860)
    f.show()
    f.regler_mode("CW")
    f.activer_module("Décodeur CW")
    m = f.modules.actifs["Décodeur CW"]
    if not m.b_deepcw.isEnabled():
        verifier(m.b_integre.isChecked(), "DeepCW absent : bouton grisé, décodeur intégré choisi")
        print("PASSÉ : DeepCW n'est pas installé")
        f.close()
        return 0
    verifier(m.b_deepcw.isChecked() and m.deepcw is not None, "DeepCW installé : choisi par défaut")
    fin = time.monotonic() + 15
    while time.monotonic() < fin and not (m.deepcw.pret or m.deepcw.erreur):
        tourner(0.05)
    verifier(m.deepcw.pret, f"modèle chargé {m.deepcw.erreur}")

    def jouer(x):
        for i in range(0, len(x) - 2400, 2400):
            m._sur_audio(x[i:i + 2400], FS)
            while m.deepcw._file.qsize() > 1:
                time.sleep(0.001)
        tourner(0.6)
        return " ".join(m.zone.toPlainText().split())

    rng = np.random.default_rng(3)
    lu = jouer((rng.standard_normal(25 * FS) * 0.1).astype(np.float32))
    verifier(len(lu) <= 1, f"25 s de bruit seul : rien d'inventé « {lu} »")
    m.effacer()
    texte = "CQ CQ DE F4HXN F4HXN PSE K"
    lu = jouer(son(texte, 700, rng))
    verifier(distance(lu, texte) <= 1, f"station à 700 Hz : « {lu} »")
    verifier("DeepCW · " in m.etat.text(), f"état : {m.etat.text()}")
    if len(sys.argv) > 1:
        f.grab().save(sys.argv[1])
    boutons = [b.text() for b in m.zone.parentWidget().findChildren(QPushButton)]
    verifier("Agrandir" not in boutons, "pas de bouton « Agrandir »")
    lignes = m.zone.viewport().height() / m.zone.fontMetrics().lineSpacing()
    verifier(5 <= lignes < 6, f"{lignes:.1f} lignes de texte dans la colonne")
    dock = f.docks["Décodeur CW"]
    dock.setFloating(True)
    tourner()
    verifier(m.zone.height() > 200, f"détaché : texte agrandi à {m.zone.height()} pixels")
    if len(sys.argv) > 1:
        dock.grab().save(sys.argv[1].replace(".png", "_f.png"))
    dock.setFloating(False)
    tourner()
    m.effacer()
    texte = "R R DL1ABC UR RST 599 TU 73 DE DL1ABC K"
    lu = jouer(son(texte, 950, rng))
    verifier(distance(lu, texte) <= 5, f"autre station à 950 Hz : « {lu} »")
    m.b_integre.click()
    tourner()
    verifier(m.deepcw is None and m._fichier_moteur().read_text().strip() == "integre", "« Intégré » : DeepCW arrêté, choix retenu")
    f.desactiver_module("Décodeur CW")
    f.activer_module("Décodeur CW")
    m = f.modules.actifs["Décodeur CW"]
    verifier(m.b_integre.isChecked() and m.deepcw is None, "module rouvert : même choix")
    m.b_deepcw.click()
    tourner()
    t = time.monotonic()
    f.close()
    verifier(time.monotonic() - t < 4, f"fermeture en {time.monotonic() - t:.1f} s")
    return 0 if all(journal) else 1


if __name__ == "__main__":
    sys.exit(main())
