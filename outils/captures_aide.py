"""Refait les captures de la fenêtre d'aide (sdrmod/ui/aide/*.png), icônes entourées en ambre.

    python3 outils/captures_aide.py        (depuis la racine du dépôt ; aucun affichage, aucune clé)
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="2", HOME=tempfile.mkdtemp(prefix="sdrmod-aide-"))
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QApplication

from sdrmod.__main__ import appliquer_theme_sombre

SORTIE = RACINE / "sdrmod/ui/aide"
app = QApplication(sys.argv[:1])
app.setStyle("Fusion")
appliquer_theme_sombre(app)
from sdrmod.ui.fenetre import FenetrePrincipale


def tourner(s=0.6):
    fin = time.monotonic() + s
    while time.monotonic() < fin:
        app.processEvents()
        time.sleep(0.01)


def capture(f, nom, zone: QRect, cible: QRect, texte: str):
    """Zone de la fenêtre, cible entourée, légende reliée par une flèche."""
    pix = f.grab(zone)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    ambre = QColor("#ffb300")
    c = QRectF(cible.translated(-zone.topLeft())).adjusted(-2, -2, 2, 2)
    p.setPen(QPen(ambre, 2.5))
    p.drawRoundedRect(c, 8, 8)
    police = p.font()
    police.setPixelSize(15)
    police.setBold(True)
    p.setFont(police)
    l = p.fontMetrics().horizontalAdvance(texte) + 24
    y = c.bottom() + 34
    x = max(8.0, min(c.center().x() - l / 2, zone.width() - l - 8.0))
    etiquette = QRectF(x, y, l, 30)
    pointe = QPointF(c.center().x(), c.bottom() + 4)
    p.drawLine(QPointF(pointe.x(), y), pointe + QPointF(0, 8))
    p.setBrush(ambre)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawPolygon(QPolygonF([pointe, pointe + QPointF(-7, 11), pointe + QPointF(7, 11)]))
    p.drawRoundedRect(etiquette, 6, 6)
    p.setPen(QColor("#14110a"))
    p.drawText(etiquette, Qt.AlignmentFlag.AlignCenter, texte)
    p.end()
    pix.save(str(SORTIE / f"{nom}.png"))


def rect(f, w) -> QRect:
    return QRect(w.mapTo(f, QPoint(0, 0)), w.size())


f = FenetrePrincipale(source="simulation")
f.resize(1300, 800)
f.show()
f.activer_module("S-mètre")
f.activer_module("Mémoires")
tourner()
f.demarrer()
tourner(1.5)
SORTIE.mkdir(exist_ok=True)
dock = f.docks["S-mètre"]
d = rect(f, dock).adjusted(-4, -4, 8, 0)
zone = QRect(d.x(), d.y(), d.width(), 170)
b = rect(f, f.b_aide)
capture(f, "aide", QRect(d.x(), b.y() - 4, d.width(), 170), b.adjusted(6, 4, -6, 0), "Aide")
b = rect(f, f.b_ajouter)
capture(f, "ajouter", QRect(d.x(), b.y() - 40, d.width(), 196), b.adjusted(6, 4, -6, -2), "Ajouter un module")
capture(f, "agrandir", zone, rect(f, dock.barre.b_agrandir), "Agrandir")
capture(f, "fermer", zone, rect(f, dock.barre.b_fermer), "Fermer")
capture(f, "aide_module", zone, rect(f, dock.barre.b_aide), "Aide du module")
capture(f, "ecouter", QRect(0, 24, 620, 130), rect(f, f.b_marche), "Démarrer / Arrêter")
zone_chiffre, _ = next(z for z in f.afficheur._zones if z[1] == 4)
f.afficheur._survol = 4
f.afficheur.update()
app.processEvents()
capture(f, "molette", QRect(0, 24, 620, 130), rect(f, f.afficheur).intersected(
    QRect(f.afficheur.mapTo(f, zone_chiffre.toRect().topLeft()), zone_chiffre.toRect().size()).adjusted(0, 4, 0, -4)),
    "Molette ici")
f.docks["S-mètre"].setFloating(True)
tourner()
b = rect(f, f.b_agrandis["S-mètre"])
capture(f, "remettre", QRect(b.x() - 6, b.y() - 6, b.width() + 12, 170), b, "Remettre à sa place")
f.close()
print("captures écrites dans", SORTIE)
