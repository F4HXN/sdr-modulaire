"""Lancement : python3 -m sdrmod [--debug]"""

import argparse
import logging
import os
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QLocale, QTranslator
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import QApplication


# Tous les boutons en bleu nuit ; bouton enfoncé ou activé plus clair, pour voir son état.
BOUTONS = """
QPushButton, QToolBar QToolButton, QToolButton#bouton_volet {
    color: #e6edff; background: #14245a; border: 1px solid #2f4694; border-radius: 4px; }
QPushButton { padding: 4px 12px; }
QToolBar QToolButton { padding: 4px 8px; }
QToolButton#bouton_volet { padding: 5px 10px; }
QPushButton:hover, QToolBar QToolButton:hover, QToolButton#bouton_volet:hover { background: #1c3278; border-color: #4a66c4; }
QPushButton:pressed, QToolBar QToolButton:pressed, QToolButton#bouton_volet:pressed { background: #0d1940; }
QPushButton:checked, QToolBar QToolButton:checked, QToolButton#bouton_volet:checked { background: #2c4fc0; border-color: #7f9cff; color: #ffffff; }
QComboBox QAbstractItemView { color: #ffb300; background: #14110a; border: 1px solid #8a6414;
    selection-color: #14110a; selection-background-color: #ffb300; }
/* listes ouvertes sous leur bouton : par défaut elles se posent sur le choix en cours et sortent de la fenêtre */
QComboBox { combobox-popup: 0; }
QComboBox QAbstractItemView::item { min-height: 24px; padding-left: 4px; }
QPushButton#barre_aide { color: #f0dcdc; background: #6e2626; border: 1px solid #8f3d3d; font-weight: bold;
    margin: 4px 6px 0px 6px; padding: 6px 12px; }
QPushButton#barre_aide:hover { background: #823030; }
QPushButton#barre_aide:pressed { background: #561c1c; }
QPushButton#barre_ajouter { font-weight: bold; margin: 4px 6px 2px 6px; padding: 6px 12px; }
QPushButton:focus { border-color: #6f8cf0; }
QPushButton:disabled, QToolBar QToolButton:disabled, QToolButton#bouton_volet:disabled { color: #66729a; background: #10183a; border-color: #1e2b5c; }
"""


def appliquer_theme_sombre(app: QApplication) -> None:
    p = QPalette()
    for role, couleur in ((QPalette.Window, "#1b2026"), (QPalette.WindowText, "#d8dee6"),
                          (QPalette.Base, "#12161b"), (QPalette.AlternateBase, "#1f252c"),
                          (QPalette.Text, "#d8dee6"), (QPalette.Button, "#252c34"),
                          (QPalette.ButtonText, "#d8dee6"), (QPalette.Highlight, "#2f7dd1"),
                          (QPalette.HighlightedText, "#ffffff"), (QPalette.ToolTipBase, "#252c34"),
                          (QPalette.ToolTipText, "#d8dee6")):
        p.setColor(role, QColor(couleur))
    p.setColor(QPalette.Disabled, QPalette.Text, QColor("#5a6470"))
    p.setColor(QPalette.Disabled, QPalette.ButtonText, QColor("#5a6470"))
    app.setPalette(p)
    # listes déroulantes comme l'afficheur de fréquence : fond presque noir, texte ambre (palette : Fusion garde sa flèche)
    liste = QPalette(p)
    for role, couleur in ((QPalette.Button, "#2a2212"), (QPalette.ButtonText, "#ffb300"),
                          (QPalette.Base, "#14110a"), (QPalette.Text, "#ffb300"), (QPalette.Window, "#14110a"),
                          (QPalette.WindowText, "#ffb300"), (QPalette.Highlight, "#ffb300"),
                          (QPalette.HighlightedText, "#14110a")):
        liste.setColor(role, QColor(couleur))
    for role in (QPalette.ButtonText, QPalette.Text):
        liste.setColor(QPalette.Disabled, role, QColor("#7a6030"))
    app.setPalette(liste, "QComboBox")
    app.setStyleSheet(BOUTONS)


def charger_traductions(app: QApplication) -> None:
    """Boutons standard de Qt (Fermer, Annuler, Oui…) dans la langue du système."""
    trad = QTranslator(app)
    if trad.load(QLocale.system(), "qtbase", "_", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(trad)


def terminer_a_coup_sur(delai: float = 5.0) -> None:
    """Réglages sauvés et clé fermée : si un pilote (son, USB) bloque la fin du programme, on sort
    quand même, pour ne pas laisser un SDR Modulaire invisible."""
    garde = threading.Timer(delai, os._exit, (0,))
    garde.daemon = True
    garde.start()


def main() -> int:
    ap = argparse.ArgumentParser(prog="sdrmod", description="Récepteur SDR modulaire")
    ap.add_argument("--debug", action="store_true", help="journal détaillé")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s : %(message)s")

    app = QApplication(sys.argv)
    app.setApplicationName("SDR Modulaire")
    app.setDesktopFileName("sdr-modulaire")   # GNOME/Wayland : icône prise dans sdr-modulaire.desktop
    app.setWindowIcon(QIcon(str(Path(__file__).parent / "ressources" / "icone.svg")))
    app.setStyle("Fusion")
    appliquer_theme_sombre(app)
    charger_traductions(app)

    from .ui.fenetre import FenetrePrincipale
    fenetre = FenetrePrincipale()
    fenetre.fermee.connect(app.quit)        # même si une fenêtre de module est restée ouverte
    app.aboutToQuit.connect(terminer_a_coup_sur)
    fenetre.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
