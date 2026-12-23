"""Modules agrandis : un bouton reste dans la colonne de droite et remet le module à sa place.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_modules_agrandis [capture.png]
"""

import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-agrandis-")

from PySide6.QtWidgets import QApplication


def main():
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    from sdrmod.__main__ import appliquer_theme_sombre
    appliquer_theme_sombre(app)
    from sdrmod.ui.fenetre import FenetrePrincipale
    journal = []

    def verifier(cond, msg):
        journal.append(bool(cond))
        print(("OK  " if cond else "ÉCHEC ") + msg)

    def tourner(s=0.5):
        fin = time.monotonic() + s
        while time.monotonic() < fin:
            app.processEvents()
            time.sleep(0.01)

    f = FenetrePrincipale(source="simulation")
    f.resize(1400, 860)
    f.show()
    noms = ["S-mètre", "Capteurs 433 MHz", "Mémoires"]
    for n in noms:
        f.activer_module(n)
    tourner()
    ordre = sorted(noms, key=lambda n: f.docks[n].y())
    dock = f.docks["Capteurs 433 MHz"]

    def agrandir(d):
        d.barre.b_agrandir.click()
        tourner()
    verifier(not f.barre_agrandis.isVisible(), "rien d'agrandi : pas de bouton")
    agrandir(dock)
    verifier(dock.isFloating() and dock.isVisible(), "module agrandi dans sa fenêtre")
    from PySide6.QtCore import Qt
    taille = dock.size()
    dock.showMaximized()
    tourner()
    verifier(not dock.windowFlags() & Qt.WindowMaximizeButtonHint and not dock.isMaximized() and dock.size() == taille
             and dock.titleBarWidget().height() == 0, "fenêtre d'un module : ni plein écran, ni seconde barre de titre")
    verifier(list(f.b_agrandis) == ["Capteurs 433 MHz"] and f.b_agrandis["Capteurs 433 MHz"].isVisible(),
             "son bouton reste dans la colonne")
    if len(sys.argv) > 1:
        f.grab().save(sys.argv[1])
    verifier("#12305c" in dock.cadre.styleSheet() and dock.grab().toImage().pixelColor(dock.width() // 2, 8).blue() > 70,
             "fenêtre au look SSTV (dégradé bleu)")
    f.b_agrandis["Capteurs 433 MHz"].click()
    tourner()
    verifier("#12305c" not in dock.cadre.styleSheet(), "remis dans la colonne : look de la colonne")
    verifier(not dock.isFloating() and dock.isVisible() and dock.visibleRegion().boundingRect().height() > 100
             and sorted(noms, key=lambda n: f.docks[n].y()) == ordre, "clic : module revenu à sa place")
    verifier(not f.barre_agrandis.isVisible() and not f.b_agrandis, "bouton retiré")
    agrandir(dock)
    dock.close()
    tourner()
    verifier(not dock.isFloating() and dock.isVisible() and not f.b_agrandis, "fenêtre fermée : même retour")
    verifier(dock.barre.isVisible() and dock.barre.b_fermer.width() >= 20, "barre de titre revenue, icônes de 20 pixels")
    f.menu_modules.aboutToShow.emit()
    actions = {a.text(): a for a in f.b_ajouter.menu().actions()}
    verifier(f.b_ajouter.isVisible() and "Ajouter des modules…" in actions and actions["Mémoires"].isChecked(),
             "barre bleue « Ajouter un module » : même liste que le menu")
    actions["Enregistreur audio"].trigger()
    tourner()
    verifier("Enregistreur audio" in f.docks, "module choisi dans la liste : ajouté à la colonne")
    f.desactiver_module("Enregistreur audio")
    f.b_aide.click()
    tourner()
    verifier(f.fenetre_aide.isVisible() and all(not v.pixmap().isNull() for v in f.fenetre_aide.images)
             and len(f.fenetre_aide.images) >= 4, "barre rouge « AIDE MODULES » : fenêtre et images")
    f.docks["Mémoires"].barre.b_aide.click()
    tourner()
    a = f.fenetre_aide
    verifier(a.onglets.currentIndex() == 2 and a.titre_module.text() == "Mémoires" and "Double-clic" in a.texte_module.text(),
             "« ? » d'un module : sa page d'aide")
    from sdrmod.ui.aide_modules import AIDE_MODULES
    connus = set(f.modules.classes) - {"Mon module"}
    verifier(connus <= set(AIDE_MODULES), f"tous les modules livrés ont leur aide {connus - set(AIDE_MODULES) or ''}")
    f.fenetre_aide.close()
    for n in noms:
        agrandir(f.docks[n])
    verifier(len(f.b_agrandis) == 3 and f.dock_modules.isVisible(), "tous agrandis : la colonne garde les trois boutons")
    mem = f.docks["Mémoires"]
    table, avant = f.modules.actifs["Mémoires"].table, f.modules.actifs["Mémoires"].table.width()
    mem.showMaximized()
    tourner()
    verifier(mem.windowFlags() & Qt.WindowMaximizeButtonHint and mem.isMaximized() and table.width() > avant,
             f"Mémoires : plein écran permis, le tableau suit ({avant} → {table.width()} pixels)")
    mem.showNormal()
    tourner()
    f.desactiver_module("Mémoires")
    tourner()
    verifier("Mémoires" not in f.b_agrandis, "module retiré : son bouton aussi")
    f.docks["S-mètre"].setFloating(False)
    tourner()
    f.docks["S-mètre"].barre.b_fermer.click()
    tourner()
    verifier("S-mètre" not in f.docks and "S-mètre" not in f.modules.actifs, "croix du module : module arrêté et retiré")
    f.close()
    return 0 if all(journal) else 1


if __name__ == "__main__":
    sys.exit(main())
