"""S-mètre : cadran à aiguille et barre de LED, comme celui de SDR Web, avec ses deux vues :
« Signal » (points S) et « Modulation » (excursion FM en % du nominal, taux AM, niveau BLU/CW
au-dessus du bruit), mesurée par le démodulateur et publiée sur le sujet « modulation ».

Échelle relative (la clé n'est pas étalonnée en dBm) : 6 dB par point S, S9 à
S9_DBFS ; au-delà, +10 à +60 dB. L'aiguille a la balistique d'un galvanomètre
(montée rapide, retombée plus lente), un point rouge garde la crête 1,5 s.
Valeur exacte en infobulle du cadran.

Exemple de module : le rappel du bus (thread DSP) ne fait que stocker la
valeur ; un QTimer du thread GUI anime les widgets.
"""

import json
import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from pathlib import Path

from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from sdrmod.modules import Module

POLICES = Path(__file__).resolve().parent.parent / "sdrmod" / "polices"   # Orbitron, Share Tech Mono (SDR Web)
_polices_chargees = False


def charger_polices() -> None:
    """Les polices de SDR Web, pour dessiner le cadran à l'identique (chargées une fois)."""
    global _polices_chargees
    if not _polices_chargees:
        _polices_chargees = True
        for f in POLICES.glob("*.ttf"):
            QFontDatabase.addApplicationFont(str(f))


S9_DBFS = -55.0
S_MIN = S9_DBFS - 8 * 6 - 6          # S0
S_MAX = S9_DBFS + 60                 # S9+60
NB_LED = 30
ROUGE = 0.6                          # début de la zone rouge (S9) sur l'échelle 0..1


def position_s(db: float) -> float:
    """Position 0..1 : S0 à S9 sur les 60 % de gauche, +10 à +60 sur le reste."""
    if db <= S9_DBFS:
        return 0.6 * max(0.0, (db - S_MIN) / (S9_DBFS - S_MIN))
    return 0.6 + 0.4 * min(1.0, (db - S9_DBFS) / (S_MAX - S9_DBFS))


def texte_s(db: float) -> str:
    if db <= S9_DBFS:
        return f"S{max(0, min(9, round((db - S_MIN) / 6)))}"
    return f"S9+{min(60, round((db - S9_DBFS) / 10) * 10)}"


# Graduations : (position, longue, texte, rouge)
GRADUATIONS = [(position_s(S_MIN + 6 * n), n % 2 == 1, str(n) if n % 2 else "", False) for n in range(1, 10)] + \
              [(position_s(S9_DBFS + d), d % 20 == 0, f"+{d}" if d % 20 == 0 else "", True) for d in range(10, 70, 10)]


def echelle_signal() -> dict:
    """Échelle du cadran : position 0..1, graduations, début de la zone rouge, titre, texte de l'infobulle."""
    return {"cle": "signal", "pos": position_s, "grad": GRADUATIONS, "rouge": ROUGE, "titre": "S",
            "texte": lambda v, c: f"{texte_s(v)} · {v:.1f} dBFS · crête {texte_s(c)}"}


def echelle_modulation(m: dict) -> dict:
    """Même échelle que SDR Web : FM en % (100 % = excursion nominale), AM en %, BLU/CW en dB."""
    pas = {"%": 25, "dB": 10}.get(m["unite"], m["max"] / 4)
    grad, v = [], 0.0
    while v <= m["max"] + 1e-9:
        longue = abs(v / pas - round(v / pas)) < 1e-6
        grad.append((v / m["max"], longue, f"{v:g}" if longue else "",
                     m["nominal"] is not None and v > m["nominal"] + 1e-9))
        v += pas / 2
    nom = {"FM": "Excursion", "AM": "Modulation", "BLU": "Voix", "CW": "Signal CW"}[m["type"]]
    f = (lambda x: f"{round(x)} %") if m["unite"] == "%" else (lambda x: f"+{round(x)} dB")

    def texte(v, c):
        fin = (" au-dessus du bruit" if m["unite"] == "dB"
               else " · surmodulation" if m["nominal"] is not None and c > 1.05 * m["nominal"] else "")
        return f"{nom} {f(v)} · crête {f(c)}{fin}"
    return {"cle": f"{m['type']}/{m['nominal']}/{m['max']}", "pos": lambda x: max(0.0, x) / m["max"], "grad": grad,
            "rouge": None if m["nominal"] is None else m["nominal"] / m["max"],
            "titre": "dB" if m["unite"] == "dB" else m["unite"], "texte": texte}


class Cadran(QWidget):
    BLANC, ROUGE_C = QColor("#ffffff"), QColor("#dd2222")

    def __init__(self) -> None:
        super().__init__()
        self.aiguille = 0.0
        self.crete = None            # position 0..1 du repère de crête
        self.echelle = echelle_signal()
        self.setMinimumWidth(200)
        self.setFixedHeight(114)          # 110 px de cadran + le liseré

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # liseré de SDR Web (box-shadow 0 0 0 2px #1a2232) autour du cadran
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#1a2232"))
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 10, 10)
        p.translate(2, 2)
        W, H = self.width() - 4, self.height() - 4
        cadre = QPainterPath()
        cadre.addRoundedRect(QRectF(0, 0, W, H), 8, 8)
        p.fillPath(cadre, QColor("#000000"))
        p.setClipPath(cadre)

        # arc de 100° centré, pivot sous le bas du cadran
        ouverture = math.radians(100)
        cx, rayon = W / 2, min(W * 0.62, H * 1.25)
        cy = H * 0.12 + rayon

        def angle(pos):
            return -math.pi / 2 - ouverture / 2 + pos * ouverture

        def point(pos, d):
            a = angle(pos)
            return QPointF(cx + d * math.cos(a), cy + d * math.sin(a))

        def arc(debut, fin, r, couleur, epaisseur):
            p.setPen(QPen(couleur, epaisseur, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
            rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
            # Qt : angles en 1/16 de degré, sens trigonométrique (y vers le haut)
            depart = -math.degrees(angle(debut))
            etendue = -math.degrees(angle(fin) - angle(debut))
            p.drawArc(rect, round(depart * 16), round(etendue * 16))

        rouge = self.echelle["rouge"] if self.echelle["rouge"] is not None else 1.0
        arc(0, rouge, rayon * 0.86, self.BLANC, 2.5)
        if rouge < 1:
            arc(rouge, 1, rayon * 0.86 + 1, self.ROUGE_C, 5)

        police = QFont("Share Tech Mono")
        police.setStyleHint(QFont.StyleHint.Monospace)
        police.setWeight(QFont.Weight.Bold)              # gras synthétique, comme le 600 de SDR Web
        police.setStyleStrategy(QFont.StyleStrategy.NoSubpixelAntialias)
        police.setPixelSize(max(9, round(W / 22)))
        p.setFont(police)
        for pos, longue, texte, rouge in self.echelle["grad"]:
            p.setPen(QPen(self.ROUGE_C if rouge else self.BLANC, 2 if longue else 1.2))
            p.drawLine(point(pos, rayon * 0.86), point(pos, rayon * (0.79 if longue else 0.82)))
            if texte:
                # texte en contour, épaissi d'un trait fin : le gras synthétique du navigateur (SDR Web)
                c = point(pos, rayon * 0.95)
                m = p.fontMetrics()
                chemin = QPainterPath()
                chemin.addText(c.x() - m.horizontalAdvance(texte) / 2, c.y() + (m.ascent() - m.descent()) / 2,
                               police, texte)
                p.setPen(QPen(self.BLANC, 0.7))
                p.setBrush(self.BLANC)
                p.drawPath(chemin)
                p.setBrush(Qt.BrushStyle.NoBrush)

        titre = QFont("Orbitron")
        titre.setWeight(QFont.Weight.Bold)
        titre.setStyleStrategy(QFont.StyleStrategy.NoSubpixelAntialias)
        titre.setPixelSize(max(10, round(W / 18)))
        p.setFont(titre)
        p.setPen(self.BLANC)
        p.drawText(QRectF(cx - 40, cy - rayon * 0.5 - 12, 80, 24), Qt.AlignmentFlag.AlignCenter, self.echelle["titre"])

        if self.crete is not None:   # repère de crête
            c = point(max(0.0, min(1.0, self.crete)), rayon * 0.74)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self.ROUGE_C)
            p.drawEllipse(c, 2.5, 2.5)

        bout = point(max(0.0, min(1.02, self.aiguille)), rayon * 0.9)
        p.setPen(QPen(QColor(0, 0, 0, 64), 3))
        p.drawLine(QPointF(cx + 2, cy + 2), bout + QPointF(2, 2))
        p.setPen(QPen(self.BLANC, 1.8))
        p.drawLine(QPointF(cx, cy), bout)

        p.fillRect(QRectF(0, H - 10, W, 10), QColor("#2a2a2a"))
        p.end()


class BarreLED(QWidget):
    COULEURS = {"v": QColor("#39ff6a"), "j": QColor("#ffd23f"), "r": QColor("#ff4040")}

    def __init__(self) -> None:
        super().__init__()
        self.allumees = 0
        self.i_crete = -1
        self.zones = ["v" if (i + 0.5) / NB_LED < ROUGE - 0.12 else "j" if (i + 0.5) / NB_LED < ROUGE else "r"
                      for i in range(NB_LED)]
        self.setFixedHeight(22)
        self.setMinimumWidth(3 * NB_LED)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 20), 1))
        p.setBrush(QColor("#000000"))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 6, 6)
        p.setPen(Qt.PenStyle.NoPen)
        pas = (self.width() - 8 + 2) / NB_LED
        for i, zone in enumerate(self.zones):
            couleur = QColor(self.COULEURS[zone])
            rect = QRectF(4 + i * pas, 5, pas - 2, 12)
            if i < self.allumees or i == self.i_crete:   # halo, comme le box-shadow de SDR Web
                halo = QColor(couleur)
                halo.setAlpha(70)
                p.setBrush(halo)
                p.drawRoundedRect(rect.adjusted(-1.5, -1.5, 1.5, 1.5), 3, 3)
            else:
                couleur.setAlphaF(0.18)
            p.setBrush(couleur)
            p.drawRoundedRect(rect, 2, 2)
        p.end()


class SMetre(Module):
    nom = "S-mètre"
    description = ("Cadran à aiguille et barre de LED : modulation (excursion FM, taux AM, niveau BLU) "
                   "ou force du signal (points S), comme dans SDR Web.")

    def demarrer(self) -> None:
        self.niveau = -120.0
        self.t_mesure = 0.0
        self.modulation = None
        self.fichier = self.ctx.dossier_donnees("smetre") / "reglages.json"
        try:
            self.vue = json.loads(self.fichier.read_text(encoding="utf-8")).get("vue", "signal")
        except (OSError, ValueError, AttributeError):
            self.vue = "signal"
        self.abonner("niveau", self._sur_niveau)
        self.abonner("modulation", self._sur_modulation)

    def _sur_niveau(self, dbfs: float) -> None:      # thread DSP : on stocke seulement
        if math.isfinite(dbfs):
            self.niveau = dbfs
            self.t_mesure = time.monotonic()

    def _sur_modulation(self, m) -> None:            # thread DSP
        if not m or not math.isfinite(m.get("valeur", math.nan)):
            self.modulation = None
            return
        valeur = m["valeur"] * m.get("presence", 1)
        # En FM, 100 % correspond à l'excursion nominale du mode choisi.
        self.modulation = (dict(m, valeur=100 * valeur / m["nominal"], nominal=100.0,
                                max=float(math.ceil(100 * m["max"] / m["nominal"])), unite="%")
                           if m["type"] == "FM" else dict(m, valeur=valeur))

    def _choisir_vue(self, vue: str) -> None:
        self.vue = vue
        for v, b in self.b_vues.items():
            b.setChecked(v == vue)
        try:
            self.fichier.write_text(json.dumps({"vue": vue}), encoding="utf-8")
        except OSError:
            pass

    def creer_widget(self) -> QWidget:
        charger_polices()
        w = QWidget()
        w.setObjectName("smetre")
        w.setStyleSheet("#smetre { background: #000; }")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(8)
        choix = QHBoxLayout()
        choix.setSpacing(4)
        self.b_vues = {}
        for v, texte in (("modulation", "Modulation"), ("signal", "Signal")):
            b = QPushButton(texte)
            b.setCheckable(True)
            b.setChecked(v == self.vue)
            b.setStyleSheet("QPushButton { padding: 4px 8px; font-size: 12px; font-weight: 600; border-radius: 6px; "
                            "border: 1px solid rgba(255,255,255,.25); background: #0d1520; color: #e6f4ff; }"
                            "QPushButton:checked { color: #03060d; background: #00e5ff; border-color: #00e5ff; }")
            b.clicked.connect(lambda _c=False, v=v: self._choisir_vue(v))
            self.b_vues[v] = b
            choix.addWidget(b)
        lay.addLayout(choix)
        self.cadran = Cadran()
        self.barre = BarreLED()
        self.cle_echelle = "signal"
        self.signal = echelle_signal()
        lay.addWidget(self.cadran)
        lay.addWidget(self.barre)
        lay.addStretch(1)
        self.crete = -math.inf
        self.t_crete = 0.0
        self.t_avant = time.monotonic()
        self.t_texte = 0.0
        self.minuterie = QTimer(w, interval=33, timeout=self._animer)
        self.minuterie.start()
        return w

    def _animer(self) -> None:
        maintenant = time.monotonic()
        dt = min(0.1, maintenant - self.t_avant)
        self.t_avant = maintenant
        actif = maintenant - self.t_mesure < 1.0
        modulation = self.modulation if self.vue == "modulation" else None
        e = echelle_modulation(modulation) if modulation else self.signal
        c, b = self.cadran, self.barre
        if e["cle"] != self.cle_echelle:              # nouvelle échelle : crête remise à zéro, couleurs des LED
            self.cle_echelle = e["cle"]
            self.crete = -math.inf
            r = e["rouge"] if e["rouge"] is not None else 2
            b.zones = ["v" if (i + 0.5) / NB_LED < r - 0.12 else "j" if (i + 0.5) / NB_LED < r else "r"
                       for i in range(NB_LED)]
        c.echelle = e
        v = (modulation["valeur"] if actif else 0.0) if modulation else (self.niveau if actif else -120.0)
        if not actif:
            self.crete = v
        # balistique d'un galvanomètre : montée rapide, retombée plus lente
        cible = max(0.0, min(1.02, e["pos"](v)))
        tau = 0.05 if cible > c.aiguille else 0.35
        c.aiguille += (cible - c.aiguille) * (1 - math.exp(-dt / tau))
        if v >= self.crete:
            self.crete, self.t_crete = v, maintenant
        elif maintenant - self.t_crete > 1.5:
            self.crete = max(v, self.crete - (20 if e["cle"] == "signal" else 0.4 * modulation["max"]) * dt)
        c.crete = e["pos"](self.crete) if math.isfinite(self.crete) else None
        c.update()
        b.allumees = round(min(1.0, c.aiguille) * NB_LED)
        i_crete = min(NB_LED - 1, math.floor(e["pos"](self.crete) * NB_LED)) if math.isfinite(self.crete) else -1
        b.i_crete = i_crete if i_crete >= b.allumees else -1
        b.update()
        if maintenant - self.t_texte > 0.2 and math.isfinite(self.crete):
            self.t_texte = maintenant
            c.setToolTip(e["texte"](v, self.crete))

    def arreter(self) -> None:
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
