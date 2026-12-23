"""Listes déroulantes : ouvertes juste sous leur bouton, sans sortir en haut de la fenêtre, couleurs gardées.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_listes_deroulantes [capture.png]
"""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-listes-")
if os.environ.setdefault("QT_QPA_PLATFORM", "offscreen") == "offscreen":     # écran simulé assez grand (800 × 800 d'origine)
    ecran = Path(os.environ["HOME"]) / "ecran.json"
    ecran.write_text(json.dumps({"screens": [{"name": "essai", "x": 0, "y": 0, "width": 1920, "height": 1080, "logicalDpi": 96,
                                              "logicalBaseDpi": 96, "dpr": 1}]}))
    os.environ["QT_QPA_PLATFORM"] = f"offscreen:configfile={ecran}"
MODULES = Path(os.environ["HOME"]) / ".config/sdr-modulaire/modules"
MODULES.mkdir(parents=True)
shutil.copy(Path(__file__).resolve().parent.parent / "modules-a-telecharger/fax_meteo.py", MODULES)

from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication


def main() -> None:
    app = QApplication(sys.argv[:1])
    from sdrmod.__main__ import appliquer_theme_sombre
    app.setStyle("Fusion")
    if "--sans" not in sys.argv:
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
    f.resize(1200, 800)
    f.show()
    nom = "Fax météo (WEFAX)"
    f.activer_module(nom)
    dock, m = f.docks[nom], f.modules.actifs[nom]
    tourner()
    for ou in ("colonne", "fenêtre agrandie"):
        if ou != "colonne":
            dock.barre.b_agrandir.click()
            tourner(1.0)
        c = m.c_station
        for i in (0, 6, c.count() - 1):
            c.setCurrentIndex(i)
            c.showPopup()
            tourner(0.3)
            bouton = QRect(c.mapToGlobal(QPoint(0, 0)), c.size())
            liste, fenetre = c.view().window(), c.window()
            g = liste.geometry()
            verifier(abs(g.top() - bouton.bottom()) <= 4 and g.left() >= fenetre.geometry().left()
                     and g.right() <= fenetre.geometry().right() + 1 and g.bottom() <= fenetre.geometry().bottom(),
                     f"{ou}, choix n° {i + 1} : liste {g.top() - bouton.bottom():+d} px sous le bouton, dans la fenêtre")
            visible = c.view().viewport().rect().contains(c.view().visualRect(c.view().currentIndex()).center())
            verifier(visible, f"{ou}, choix n° {i + 1} : visible dans la liste")
            if len(sys.argv) > 1 and i and sys.argv[1].endswith(".png"):
                from PySide6.QtGui import QPainter
                image = fenetre.grab()
                p = QPainter(image)
                p.drawPixmap(g.topLeft() - fenetre.geometry().topLeft(), liste.grab())
                p.end()
                image.save(sys.argv[1].replace(".png", f"_{ou.split()[0]}.png"))
            c.hidePopup()
            tourner(0.1)
    print("\nRÉSULTAT :", "TOUT OK" if all(journal) else "ÉCHECS", flush=True)
    os._exit(0 if all(journal) else 1)


if __name__ == "__main__":
    main()
