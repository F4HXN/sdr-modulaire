"""Module SSTV dans la fenêtre : galerie, dossier, garder, abandonner, réglages gardés (HOME temporaire).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_sstv_module [capture.png]
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-sstv-")
RACINE = Path(__file__).resolve().parent.parent
MODULES = Path(os.environ["HOME"]) / ".config/sdr-modulaire/modules"
MODULES.mkdir(parents=True)
(Path(os.environ["HOME"]) / ".local/share").mkdir(parents=True)      # présent dans un vrai compte, demandé par la corbeille
shutil.copy(RACINE / "modules-a-telecharger/sstv.py", MODULES)

from PySide6.QtWidgets import QApplication

from tests.test_sstv import EMIS, image_essai, synthese


def main() -> int:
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

    def attendre(cond, s=8.0):
        fin = time.monotonic() + s
        while time.monotonic() < fin and not cond():
            app.processEvents()
            time.sleep(0.01)
        return cond()

    f = FenetrePrincipale(source="simulation")
    f.resize(1300, 1000)
    f.show()
    f.activer_module("Décodeur SSTV")
    m = f.modules.actifs["Décodeur SSTV"]
    mode = EMIS["Martin M2"]
    img = image_essai(mode.largeur, mode.hauteur)
    audio = synthese(mode, img, snr_db=15)
    blocs = [audio[i:i + 2400] for i in range(0, len(audio), 2400)]

    def jouer(liste):
        for b in liste:
            while m.file.qsize() > 100:
                app.processEvents()
                time.sleep(0.005)
            m._sur_audio(b, 48_000)

    jouer(blocs[:len(blocs) // 2])
    verifier(attendre(lambda: m.b_garder.isEnabled() and m.file.empty() and m.avance.value() > 90),
             f"image en cours : avancement {m.avance.value()}/{m.avance.maximum()}")
    m.b_garder.click()
    verifier(attendre(lambda: m.galerie.count() == 1), "Garder : image incomplète enregistrée")
    if len(sys.argv) > 1:
        attendre(lambda: False, 0.6)
        f.grab().save(sys.argv[1])
    jouer(blocs[len(blocs) // 2:])
    verifier(attendre(lambda: m.galerie.count() == 2, 15), "image finie : enregistrée et ajoutée à la galerie")
    fichiers = sorted(m.dossier.glob("*.png"))
    verifier(any("partielle" in p.name for p in fichiers) and any(p.stem.endswith("MartinM2") for p in fichiers),
             "noms des fichiers : " + ", ".join(p.name for p in fichiers))
    verifier(not m.b_copier.isEnabled() and not m.b_corbeille.isEnabled(), "rien de choisi : Copier et Corbeille éteints")
    m.galerie.setCurrentRow(0)
    m.b_copier.click()
    verifier(not QApplication.clipboard().image().isNull(), "Copier : image dans le presse-papiers")
    m.b_corbeille.click()
    verifier(m.galerie.count() == 1 and len(list(m.dossier.glob("*.png"))) == 1
             and len(list(Path(os.environ["HOME"]).glob(".local/share/Trash/files/*.png"))) == 1, f"Corbeille : récupérable ({m.message.text()})")
    if len(sys.argv) > 1:
        attendre(lambda: False, 0.3)
        f.grab().save(sys.argv[1].replace(".png", "_2.png"))

    autre = Path(os.environ["HOME"]) / "Mes images"
    autre.mkdir()
    m.changer_dossier(Path("/proc"))
    verifier(m.dossier == m.habituel and "impossible" in m.message.text(), "dossier sans droit d'écriture : refusé")
    m.changer_dossier(autre)
    verifier(m.b_habituel.isEnabled() and m.galerie.count() == 0, "Changer : nouveau dossier")
    m.anti_bruit.click()
    m.auto.click()
    jouer(blocs[:len(blocs) // 4])
    attendre(lambda: m.b_garder.isEnabled() and m.file.empty())
    m.b_abandonner.click()
    verifier(attendre(lambda: m.vue.qimage is None and not m.b_garder.isEnabled()), "Abandonner : image effacée, attente")
    verifier(not list(autre.glob("*.png")), "Abandonner n'enregistre rien")
    f.desactiver_module("Décodeur SSTV")
    f.activer_module("Décodeur SSTV")
    m = f.modules.actifs["Décodeur SSTV"]
    verifier(m.dossier == autre and not m.anti_bruit.isChecked() and not m.auto.isChecked() and not m.decodeur._filtre,
             "réouvert : dossier, filtre et enregistrement gardés")
    f.desactiver_module("Décodeur SSTV")
    autre.rmdir()
    f.activer_module("Décodeur SSTV")
    m = f.modules.actifs["Décodeur SSTV"]
    verifier(m.dossier == m.habituel and "introuvable" in m.message.text(), "dossier disparu : dossier habituel, et c'est dit")
    f.moteur.arreter()
    print("\nRÉSULTAT :", "TOUT OK" if all(journal) else "ÉCHECS", flush=True)
    os._exit(0 if all(journal) else 1)


if __name__ == "__main__":
    main()
