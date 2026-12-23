# SPDX-License-Identifier: MIT
"""Fond des cartes des modules (ADS-B, APRS, AIS) : radar dessiné ou tuiles OpenStreetMap.

Chaque carte crée un `FondCarte(carte)` : une liste des fonds en haut à droite (choix retenu pour toutes
les cartes, dans ~/.config/sdr-modulaire/fond_carte.txt) et la mention des sources en bas à droite.
Dans son paintEvent, la carte appelle `dessiner(g, W, H, lat0, lon0, S)` juste après avoir peint son fond :
il pose les tuiles visibles et rend True (la carte ne trace alors pas ses côtes), ou rend False pour le fond
radar. Projection de Mercator (celle des tuiles) : S est la largeur du monde en pixels.

Tuiles téléchargées par des fils (urllib, en-tête User-Agent comme le demande OpenStreetMap), gardées
7 jours sur disque (~/.config/sdr-modulaire/cache/tuiles) et en mémoire. Comme dans SDR Web, le fond
« Sombre » est fait des tuiles OpenStreetMap aux couleurs inversées (les plans sombres gratuits demandent
maintenant une clé).
"""

from __future__ import annotations

import math
import threading
import time
import urllib.request
import weakref
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QComboBox, QLabel

from . import __version__
from .config import DOSSIER_CONFIG

OSM = '© les contributeurs d’<a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
FONDS = [
    {"id": "radar", "nom": "Radar (sans Internet)"},
    {"id": "osm", "nom": "OpenStreetMap", "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png", "max": 19,
     "clair": True, "attrib": OSM},
    {"id": "osmfr", "nom": "OpenStreetMap France", "url": "https://{s}.tile.openstreetmap.fr/osmfr/{z}/{x}/{y}.png",
     "sous": "abc", "max": 20, "clair": True,
     "attrib": f'Tuiles <a href="https://www.openstreetmap.fr/">OpenStreetMap France</a> · {OSM}'},
    {"id": "topo", "nom": "Relief (OpenTopoMap)", "url": "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
     "sous": "abc", "max": 17, "clair": True,
     "attrib": f'Style <a href="https://opentopomap.org/">OpenTopoMap</a> (CC-BY-SA) · {OSM}, SRTM'},
    {"id": "sombre", "nom": "Sombre (OpenStreetMap)", "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
     "max": 19, "inverse": True, "attrib": OSM},
]
FICHIER_CHOIX = DOSSIER_CONFIG / "fond_carte.txt"
DOSSIER_CACHE = DOSSIER_CONFIG / "cache" / "tuiles"
DUREE_CACHE = 7 * 86400                 # s : durée minimale demandée par OpenStreetMap
AGENT = f"SDR-Modulaire/{__version__} (+https://rtl-sdr.fr/sdr-modulaire.html)"
MAX_MEMOIRE = 600
TOUR_KM = 40075.016686
LAT_MAX = 85.05


def mx(lon: float) -> float:
    return (lon + 180) / 360


def my(lat: float) -> float:
    p = math.radians(max(-LAT_MAX, min(LAT_MAX, lat)))
    return (1 - math.log(math.tan(p) + 1 / math.cos(p)) / math.pi) / 2


def lire_choix() -> dict:
    try:
        ident = FICHIER_CHOIX.read_text().strip()
    except OSError:                     # aucun choix retenu : OpenStreetMap France par défaut
        ident = "osmfr"
    return next((f for f in FONDS if f["id"] == ident), FONDS[0])


def _assombrir(img: QImage) -> QImage:
    """Couleurs inversées, teinte tournée de 180°, un peu moins vives (comme le filtre CSS de SDR Web)."""
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = img.width(), img.height()
    a = np.frombuffer(img.constBits(), np.uint8).reshape(h, img.bytesPerLine())[:, :w * 4].reshape(h, w, 4)
    rgb = 1.0 - a[..., :3].astype(np.float32) / 255
    rot = np.array([[-0.574, 1.430, 0.144], [0.426, 0.430, 0.144], [0.426, 1.430, -0.856]], np.float32)
    rgb = rgb @ rot.T
    gris = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    rgb = gris[..., None] + 0.6 * (rgb - gris[..., None])                    # saturation 0,6
    rgb = ((rgb * 0.85 - 0.5) * 0.9 + 0.5).clip(0, 1)                          # luminosité, contraste
    sortie = np.empty((h, w, 4), np.uint8)
    sortie[..., :3] = (rgb * 255).astype(np.uint8)
    sortie[..., 3] = a[..., 3]
    return QImage(sortie.tobytes(), w, h, w * 4, QImage.Format.Format_RGBA8888).copy()


class _Tuiles(QObject):
    """Cache commun à toutes les cartes : mémoire, disque, téléchargements."""

    arrivee = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.images: dict[str, QImage] = {}          # clé → image, plus récentes à la fin
        self.en_cours: set[str] = set()
        self.erreurs: dict[str, float] = {}          # clé → instant de l'échec (nouvel essai après 60 s)
        self.verrou = threading.Lock()
        self.fils = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tuiles")
        self.cartes: weakref.WeakSet = weakref.WeakSet()
        self.arrivee.connect(self._redessiner)

    def _redessiner(self) -> None:
        for c in list(self.cartes):
            c.update()

    def image(self, fond: dict, z: int, x: int, y: int, charger: bool) -> QImage | None:
        cle = f"{fond['id']}/{z}/{x}/{y}"
        with self.verrou:
            img = self.images.pop(cle, None)
            if img is not None:
                self.images[cle] = img
                return img
            if not charger or cle in self.en_cours or time.monotonic() - self.erreurs.get(cle, -1e9) < 60:
                return None
            self.en_cours.add(cle)
        self.fils.submit(self._charger, fond, z, x, y, cle)
        return None

    def en_erreur(self, fond: dict, z: int, x: int, y: int) -> bool:
        return f"{fond['id']}/{z}/{x}/{y}" in self.erreurs

    def _charger(self, fond: dict, z: int, x: int, y: int, cle: str) -> None:
        source = "osm" if fond["id"] == "sombre" else fond["id"]                # même tuile qu'OpenStreetMap
        fichier = DOSSIER_CACHE / source / str(z) / str(x) / f"{y}.png"
        img, donnees = None, None
        try:
            if fichier.is_file() and time.time() - fichier.stat().st_mtime < DUREE_CACHE:
                donnees = fichier.read_bytes()
            else:
                url = (fond["url"].replace("{s}", fond["sous"][(x + y) % len(fond["sous"])] if fond.get("sous") else "")
                       .replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y)))
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=15) as r:
                    donnees = r.read()
                fichier.parent.mkdir(parents=True, exist_ok=True)
                fichier.write_bytes(donnees)
            img = QImage.fromData(donnees)
            if img.isNull():
                img = None
            elif fond.get("inverse"):
                img = _assombrir(img)
        except Exception:
            img = None
        with self.verrou:
            self.en_cours.discard(cle)
            if img is None:
                self.erreurs[cle] = time.monotonic()
            else:
                self.erreurs.pop(cle, None)
                self.images[cle] = img
                while len(self.images) > MAX_MEMOIRE:
                    self.images.pop(next(iter(self.images)))
        self.arrivee.emit()


_tuiles: _Tuiles | None = None


def _cache() -> _Tuiles:
    global _tuiles
    if _tuiles is None:
        _tuiles = _Tuiles()
    return _tuiles


class FondCarte(QObject):
    """Liste des fonds et mentions posées sur une carte (QWidget), et dessin des tuiles."""

    def __init__(self, carte) -> None:
        super().__init__(carte)
        self.carte = carte
        self.fond = lire_choix()
        self.tuiles = _cache()
        self.tuiles.cartes.add(carte)
        self.choix = QComboBox(carte)
        self.choix.setToolTip("Fond de carte (retenu pour toutes les cartes)")
        for f in FONDS:
            self.choix.addItem(f["nom"], f["id"])
        self.choix.setCurrentIndex(FONDS.index(self.fond))
        self.choix.activated.connect(self._choisir)
        self.mentions = QLabel(carte)
        self.mentions.setOpenExternalLinks(True)
        self.mentions.setTextFormat(Qt.TextFormat.RichText)
        self.mentions.setStyleSheet("QLabel { background: rgba(255,255,255,200); color: #33414f; padding: 1px 6px; "
                                    "border-top-left-radius: 6px; font-size: 10px; }")
        _instances.add(self)
        carte.installEventFilter(self)
        self._maj()

    @property
    def tuiles_actives(self) -> bool:
        return "url" in self.fond

    def km_px_min(self, defaut: float) -> float:
        """Zoom le plus serré : plus serré sur les tuiles (rues, ports)."""
        return 0.002 if self.tuiles_actives else defaut

    def _choisir(self, _i: int) -> None:
        ident = self.choix.currentData()
        try:
            FICHIER_CHOIX.parent.mkdir(parents=True, exist_ok=True)
            FICHIER_CHOIX.write_text(ident + "\n")
        except OSError:
            pass
        for f in list(_instances):
            f.changer(next(x for x in FONDS if x["id"] == ident))

    def changer(self, fond: dict) -> None:
        self.fond = fond
        self.choix.setCurrentIndex(FONDS.index(fond))
        self._maj()
        self.carte.update()

    def _maj(self) -> None:
        self.mentions.setText(self.fond.get("attrib", ""))
        self.mentions.setVisible("attrib" in self.fond)
        self._placer()

    def _placer(self) -> None:
        c = self.carte
        self.choix.adjustSize()
        self.choix.move(max(0, c.width() - self.choix.width() - 8), 8)
        self.mentions.adjustSize()
        self.mentions.setMaximumWidth(c.width())
        self.mentions.move(max(0, c.width() - self.mentions.width()), max(0, c.height() - self.mentions.height()))

    def eventFilter(self, obj, ev) -> bool:
        if obj is self.carte and ev.type() == QEvent.Type.Resize:
            self._placer()
        return False

    def dessiner(self, g, W: int, H: int, lat0: float, lon0: float, S: float) -> bool:
        """Pose les tuiles visibles ; False pour le fond radar (la carte trace alors ses côtes)."""
        fond = self.fond
        if "url" not in fond:
            return False
        dpr = self.carte.devicePixelRatioF() or 1.0
        z = max(0, min(fond["max"], round(math.log2(max(1.0, S * dpr / 256)))))
        n = 2 ** z
        ts = S / n
        ox, oy = W / 2 - mx(lon0) * S, H / 2 - my(lat0) * S
        x0, x1 = math.floor(-ox / ts), math.floor((W - ox) / ts)
        y0, y1 = max(0, math.floor(-oy / ts)), min(n - 1, math.floor((H - oy) / ts))
        vues = erreurs = 0
        if (x1 - x0 + 1) * (y1 - y0 + 1) <= 400:
            from PySide6.QtGui import QPainter
            g.save()
            g.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            for ty in range(y0, y1 + 1):
                for tx in range(x0, x1 + 1):
                    x = tx % n
                    cible = QRectF(ox + tx * ts, oy + ty * ts, ts + 0.5, ts + 0.5)
                    img = self.tuiles.image(fond, z, x, ty, True)
                    if img is not None:
                        g.drawImage(cible, img)
                        vues += 1
                        continue
                    if self.tuiles.en_erreur(fond, z, x, ty):
                        erreurs += 1
                    for k in range(1, min(5, z) + 1):      # tuile parente déjà en cache : morceau agrandi
                        p = self.tuiles.image(fond, z - k, x >> k, ty >> k, False)
                        if p is None:
                            continue
                        cote = p.width() / 2 ** k
                        g.drawImage(cible, p, QRectF((x % 2 ** k) * cote, (ty % 2 ** k) * cote, cote, cote))
                        break
            g.restore()
        if fond.get("clair"):                   # voile sombre : symboles et textes clairs restent lisibles
            g.fillRect(QRectF(0, 0, W, H), QColor(4, 9, 18, 70))
        if erreurs and not vues:
            g.save()
            g.setPen(QColor("#ffd166"))
            g.drawText(QPointF(14, H - 32), "tuiles indisponibles (hors ligne ?)")
            g.restore()
        return True


_instances: weakref.WeakSet = weakref.WeakSet()
