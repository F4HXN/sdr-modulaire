"""Fenêtre d'aide, en trois onglets : fenêtres (agrandir, remettre, fermer un module, captures à l'appui),
souris et molette, puis chaque module.

Les images (sdrmod/ui/aide/*.png, double définition) viennent de l'application elle-même :
outils/captures_aide.py les refait quand l'apparence change.
"""

from __future__ import annotations

from html import escape
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QListWidget, QPushButton, QScrollArea,
                               QTabWidget, QVBoxLayout, QWidget)

from .aide_modules import AIDE_MODULES

IMAGES = Path(__file__).parent / "aide"

# (titre, image ou "", texte)
FENETRES = [
    ("1. Ouvrir l'aide", "aide",
     "Clique sur la barre rouge <b>AIDE MODULES</b>, en haut de la colonne de droite. "
     "La touche <b>F1</b> et le menu <b>Aide</b> l'ouvrent aussi."),
    ("2. Ajouter un module", "ajouter",
     "Clique sur la barre bleue <b>Ajouter un module</b>, juste sous la barre rouge (même liste que le menu "
     "<b>Modules</b>), "
     "puis sur le nom du module : il s'affiche dans la colonne.<br>"
     "Il n'est pas dans la liste ? Choisis <b>Ajouter des modules…</b> pour le télécharger depuis rtl-sdr.fr "
     "(il faut Internet)."),
    ("3. Agrandir un module", "agrandir",
     "Clique sur la <b>flèche orange en haut à droite du module</b>, à gauche de la croix.<br>"
     "Le module s'ouvre dans sa propre fenêtre : tu peux la déplacer et changer sa taille."),
    ("4. Remettre le module à sa place", "remettre",
     "Tant qu'un module est agrandi, un bouton <b>↩</b> à son nom reste en haut de la colonne de droite, sous la barre <b>Ajouter un module</b>.<br>"
     "Clique dessus, ou ferme la fenêtre du module avec sa croix : il revient dans la colonne et "
     "<b>continue de marcher</b>."),
    ("5. Fermer un module", "fermer",
     "Clique sur la <b>croix rouge en haut à droite du module</b>, dans la colonne.<br>"
     "Le module <b>s'arrête</b> et disparaît. Pour le rouvrir : <b>Ajouter un module</b>, puis son nom."),
    ("6. Aide d'un module", "aide_module",
     "Clique sur le <b>?</b> bleu du module : son mode d'emploi s'ouvre."),
    ("7. Les cartes (avions, bateaux, stations APRS)", "",
     "Les modules ADS-B, AIS et APRS ont un bouton qui ouvre leur <b>carte</b> dans une grande fenêtre. "
     "Le module quitte alors la colonne ; ferme la carte, ou clique sur <b>↩</b>, pour le retrouver."),
    ("8. Écouter", "ecouter",
     "<b>Démarrer</b> ouvre la clé, <b>Arrêter</b> la libère pour les autres programmes.<br>"
     "Choisis le <b>Mode</b> (NFM, AM, USB, CW…), puis clique sur un signal dans le spectre pour l'écouter."),
]


SOURIS = [
    ("1. Changer la fréquence à la molette", "molette",
     "Pose la souris <b>sur un chiffre</b> de la fréquence et tourne la molette : vers le haut il augmente, "
     "vers le bas il diminue. Le chiffre visé s'éclaire.<br>"
     "Sans molette : clic sur la <b>moitié haute</b> du chiffre pour monter, <b>moitié basse</b> pour descendre."),
    ("2. Écrire la fréquence", "", "<b>Double-clic</b> sur la fréquence, écris-la, puis valide."),
    ("3. Dans le spectre", "",
     "<b>Clic</b> sur un signal pour l'écouter, puis bouton <b>Centrer</b> (touche <b>C</b>) pour tomber juste au milieu."),
    ("4. Avec le clavier", "",
     "Flèches <b>↑</b> et <b>↓</b> : un pas. <b>Page ↑</b> et <b>Page ↓</b> : dix pas. Le pas se choisit en haut, dans <b>Pas</b>."),
    ("5. Sur les cartes", "",
     "La <b>molette</b> zoome à l'endroit de la souris ; <b>glisse</b> avec le bouton gauche pour te déplacer."),
    ("6. Dans les colonnes", "",
     "La <b>molette</b> fait défiler les réglages et les modules. Attention : au-dessus d'un curseur ou d'une "
     "liste, elle peut changer le réglage."),
]


def _titre(texte: str) -> QLabel:
    t = QLabel(texte)
    t.setStyleSheet("font-size: 17px; font-weight: bold; color: #ffb300")
    t.setWordWrap(True)
    return t


def _texte(texte: str) -> QLabel:
    e = QLabel(texte)
    e.setTextFormat(Qt.TextFormat.RichText)
    e.setWordWrap(True)
    e.setStyleSheet("font-size: 14px")
    return e


def _defilant(page: QWidget) -> QScrollArea:
    defil = QScrollArea()
    defil.setWidget(page)
    defil.setWidgetResizable(True)
    defil.setFrameShape(QFrame.Shape.NoFrame)
    return defil


class FenetreAide(QDialog):
    def __init__(self, parent: QWidget | None = None, descriptions: dict[str, str] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Aide — SDR Modulaire")
        self.resize(760, 780)
        self.images: list[QLabel] = []
        self.onglets = QTabWidget()
        self.onglets.addTab(self._page(FENETRES), "Fenêtres")
        self.onglets.addTab(self._page(SOURIS), "Souris et molette")
        self.onglets.addTab(self._page_modules(descriptions or {}), "Modules")
        tout = QVBoxLayout(self)
        tout.addWidget(self.onglets, 1)
        bas = QHBoxLayout()
        bas.addStretch(1)
        fermer = QPushButton("Fermer l'aide")
        fermer.clicked.connect(self.close)
        bas.addWidget(fermer)
        tout.addLayout(bas)

    def _page(self, sections) -> QScrollArea:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(12)
        for titre, image, texte in sections:
            cadre = QFrame()
            cadre.setObjectName("cadre_aide")
            cadre.setStyleSheet("QFrame#cadre_aide { background: #081020; border: 1px solid rgba(80, 163, 255, 77); "
                                "border-radius: 10px; }")
            c = QVBoxLayout(cadre)
            c.setContentsMargins(14, 12, 14, 12)
            c.setSpacing(8)
            c.addWidget(_titre(titre))
            if image:
                pix = QPixmap(str(IMAGES / f"{image}.png"))
                pix.setDevicePixelRatio(2)
                vue = QLabel()
                vue.setPixmap(pix)
                vue.setAccessibleName(titre)
                self.images.append(vue)
                c.addWidget(vue)
            c.addWidget(_texte(texte))
            lay.addWidget(cadre)
        lay.addStretch(1)
        return _defilant(page)

    def _page_modules(self, descriptions: dict[str, str]) -> QWidget:
        """Noms à gauche, explication à droite. Un module sans texte ici montre sa propre description."""
        self.descriptions = descriptions
        page = QWidget()
        lay = QHBoxLayout(page)
        self.liste = QListWidget()
        self.liste.addItems(sorted(set(AIDE_MODULES) | set(descriptions), key=str.casefold))
        self.liste.setFixedWidth(270)
        self.liste.setStyleSheet("font-size: 14px")
        self.liste.setSpacing(2)
        self.liste.currentTextChanged.connect(self._montrer)
        lay.addWidget(self.liste)
        droite = QWidget()
        d = QVBoxLayout(droite)
        d.setSpacing(12)
        self.titre_module, self.texte_module = _titre(""), _texte("")
        d.addWidget(self.titre_module)
        d.addWidget(self.texte_module)
        d.addStretch(1)
        lay.addWidget(_defilant(droite), 1)
        self.liste.setCurrentRow(0)
        return page

    def _montrer(self, nom: str) -> None:
        but, etapes, note = AIDE_MODULES.get(nom, (escape(self.descriptions.get(nom, "")), [], ""))
        html = f"<p>{but}</p>"
        if etapes:
            html += "<ol style='margin-left: -18px'>" + "".join(f"<li style='margin-bottom: 8px'>{e}</li>" for e in etapes) + "</ol>"
        if note:
            html += f"<p><b>À savoir :</b> {note}</p>"
        if self.descriptions and nom not in self.descriptions:
            html += "<p><i>Pas installé sur ce PC : menu Modules → Ajouter des modules…</i></p>"
        self.titre_module.setText(nom)
        self.texte_module.setText(html)

    def montrer_module(self, nom: str) -> None:
        self.onglets.setCurrentIndex(2)
        for element in self.liste.findItems(nom, Qt.MatchFlag.MatchExactly):
            self.liste.setCurrentItem(element)
