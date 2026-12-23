# SPDX-License-Identifier: MIT
"""Décodeur Olivia pour SDR Modulaire : textes des radioamateurs, lisibles même quand le signal est inaudible.

Olivia envoie du texte sur 4 à 32 tonalités (MFSK). Un mode « tons/bande » (8/250 : 8 tonalités dans 250 Hz) porte un
caractère de 7 bits par bit de symbole. Chaque caractère choisit une des 64 fonctions de Walsh, ou son opposée, embrouillée
puis étalée sur 64 symboles : c'est ce code correcteur qui sort le texte du bruit.

    audio (USB ou LSB) → 8 kHz → énergie de chaque tonalité, quatre fois par symbole → bits souples
          → corrélation aux fonctions de Walsh pour chaque calage (instant, fréquence) → meilleur calage → caractères

Le texte ne sort que si une corrélation par caractère dépasse nettement le bruit : rien sur du bruit ou une porteuse fixe.
Le même calcul trouve les émissions dans toute la bande audio ; jusqu'à 12 sont décodées à la fois, une ligne chacune, et
l'accord automatique cale le décodeur principal sur la plus nette. Même réception que dans SDR Web.

Installation : copier ce fichier dans ~/.config/sdr-modulaire/modules/, puis Modules → Gérer → « Rescanner les dossiers ».
Le décodeur ne dépend que de numpy et scipy : il s'essaie sans Qt (tests/test_decodeur_olivia.py).
"""

from __future__ import annotations

import copy
import queue
import threading
import time
from collections import deque

import numpy as np
from scipy.signal import firwin, lfilter

TAUX = 8000                      # taux de travail (Hz)
F_MIN, F_MAX = 200.0, 3000.0     # plage de recherche (Hz audio)
MAX_CANAUX = 12
OUBLI_CANAL = 12                 # s sans signal avant de retirer une ligne
N_FFT = 4096                     # spectre affiché
BLOC = 512                       # blocs de 64 ms
RECHERCHE = 36                   # blocs entre deux recherches (2,3 s)

# Fréquences Olivia habituelles (VFO en USB, émission 1 500 Hz plus haut) et mode de départ.
FREQUENCES = [
    (1_837_500, "160 m", "8/250"), (3_581_500, "80 m", "8/250"), (7_038_500, "40 m", "8/250"),
    (10_141_500, "30 m", "8/250"), (14_071_500, "20 m", "8/250"), (14_106_000, "20 m, large", "32/1000"),
    (18_097_500, "17 m", "8/250"), (21_071_500, "15 m", "8/250"), (24_921_500, "12 m", "8/250"),
    (28_121_500, "10 m", "8/250"),
]

# mode : (tonalités, largeur en Hz)
MODES = {nom: tuple(map(int, nom.split("/")))
         for nom in ("4/125", "4/250", "8/250", "8/500", "16/500", "16/1000", "32/1000")}
MODE_DEPART = "8/250"

SYMBOLES = 64                                   # symboles d'un bloc
EMBROUILLAGE, DECALAGE = 0xE257E6D0291574EC, 13
FORME = (1.0, -1.1913785723, -0.0793018558, 0.2171442026, -0.0014526076)    # série de cosinus d'un symbole
PAR_SYMBOLE = 4                                 # mesures par symbole, et points par écart de tonalité
TRANCHES = SYMBOLES * PAR_SYMBOLE               # mesures par bloc
BRUIT = 2.6                                     # qualité moyenne sur du bruit seul
# seuils par nombre de caractères par bloc, réglés sur des heures de bruit (recherche : environ une fausse alerte en 10 h) :
# bloc isolé, bloc d'une émission suivie (moyenne sur plusieurs blocs), recherche dans toute la bande
SEUILS = {2: (5.9, 4.15, 6.3), 3: (5.0, 3.75, 5.25), 4: (4.5, 3.55, 4.7), 5: (4.15, 3.35, 4.35)}
CARACTERES = [chr(n) if 32 <= n < 127 or n in (10, 13) else "" for n in range(128)]
_t = np.arange(SYMBOLES)
WALSH = 1 - 2 * (np.array([[bin(c & ~int(t) & 63).count("1") for t in _t] for c in range(SYMBOLES)]) & 1)  # [caractère, temps]
SIGNES = 1 - 2 * np.array([EMBROUILLAGE >> int(i) & 1 for i in _t])


def bauds(mode: str) -> float:
    """Vitesse en bauds, égale à l'écart entre deux tonalités (Hz)."""
    tons, bande = MODES[mode]
    return bande / tons


class Code:
    """Tables d'un mode, communes au décodeur et à la recherche."""

    def __init__(self, mode: str, inverse: bool) -> None:
        tons = MODES[mode][0]
        self.walsh = WALSH.T.astype(np.float32)
        self.b = tons.bit_length() - 1
        self.pas = round(TAUX / bauds(mode))
        t = np.arange(2 * self.pas)
        forme = sum(a * np.cos(2 * np.pi * k * t / len(t)) for k, a in enumerate(FORME))
        self.fenetre = (forme / forme.sum()).astype(np.float32)
        self.fft = PAR_SYMBOLE * self.pas
        ton = np.arange(tons)
        symbole = ton.copy()                    # inverse du code de Gray
        for d in (1, 2, 4):
            symbole ^= symbole >> d
        self.signe = (1 - 2 * (symbole[:, None] >> np.arange(self.b) & 1)).astype(np.float32)
        # positions des tonalités autour du centre, en points de la grille ; en LSB elles arrivent en ordre inverse
        self.position = (2 * ton - (tons - 1)) * PAR_SYMBOLE // 2 * (-1 if inverse else 1)
        rang = np.arange(self.b)[:, None]
        self.bit = (rang + _t) % self.b                                         # [caractère, temps]
        self.embrouillage = SIGNES[(_t + DECALAGE * rang) % SYMBOLES].astype(np.float32)
        self.recul = PAR_SYMBOLE * (SYMBOLES - 1 - _t)                           # du dernier symbole au k-ième

    def souples(self, energie: np.ndarray) -> np.ndarray:
        """energie[..., ton] → bits souples [..., bit] entre −1 et 1."""
        p = energie / (energie.sum(-1, keepdims=True) + 1e-20)
        p = p * p
        return (p @ self.signe) / (p.sum(-1, keepdims=True) + 1e-20)

    def correler(self, souples: np.ndarray, fins: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """souples[tranche, décalage, bit], fins : tranches de fin de bloc.
        Rend (qualité[fin, décalage], codes[fin, décalage, caractère])."""
        x = souples[(fins[:, None, None] - self.recul), :, self.bit]            # [fin, caractère, temps, décalage]
        x = np.moveaxis(x, 3, 1) * self.embrouillage                            # [fin, décalage, caractère, temps]
        c = x @ self.walsh
        a = np.abs(c)
        rang = a.argmax(-1)
        pic = np.take_along_axis(a, rang[..., None], -1)[..., 0] ** 2
        reste = (SYMBOLES * (x * x).sum(-1) - pic).mean(-1) / (SYMBOLES - 1)
        qualite = np.sqrt(pic.mean(-1) / (np.maximum(reste, 0) + 0.8))
        negatif = np.take_along_axis(c, rang[..., None], -1)[..., 0] < 0
        return qualite, rang + SYMBOLES * negatif


class DecodeurOlivia:
    """Une émission : audio à 8 kHz → texte. marge : écart de fréquence rattrapé, en écarts de tonalité."""

    def __init__(self, mode: str = MODE_DEPART, frequence: float = 1500.0, inverse: bool = False, marge: int = 2) -> None:
        self.frequence = self.centre = float(frequence)
        self.bauds, self.bande, self.marge = bauds(mode), MODES[mode][1], marge
        self.code = c = Code(mode, inverse)
        self.decalages = np.arange(-marge * PAR_SYMBOLE, marge * PAR_SYMBOLE + 1)
        self.seuil, self.seuil_suivi, _ = SEUILS[c.b]
        t = np.arange(2 * c.pas)
        self.oscillateur = (c.fenetre * np.exp(-2j * np.pi * self.frequence / TAUX * t)).astype(np.complex64)
        self.points = (self.decalages[:, None] + c.position) % c.fft
        self.avance = c.pas // PAR_SYMBOLE
        self.audio = np.zeros(2 * c.pas - self.avance, np.float32)
        self.garde = TRANCHES * 7 // 10             # un bloc est retenu s'il est le meilleur à 0,7 bloc près
        self.taille = TRANCHES + 2 * self.garde + 8
        self.souples = np.zeros((self.taille, len(self.decalages), c.b), np.float32)
        self.moyenne = np.full((TRANCHES, len(self.decalages)), BRUIT, np.float32)
        self.notes = np.zeros((2 * self.garde + 1, 3), np.float32)              # moyenne, qualité, décalage
        self.n = 0                                  # tranches traitées
        self.dernier = -10 * TRANCHES
        self.qualite = 0.0
        self.signal_suivi = False

    def feed(self, x: np.ndarray) -> str:
        self.audio = np.concatenate((self.audio, np.asarray(x, np.float32)))
        largeur, texte = len(self.oscillateur), []
        while len(self.audio) >= largeur:
            nb = min(16, (len(self.audio) - largeur) // self.avance + 1)
            trames = np.lib.stride_tricks.sliding_window_view(self.audio, largeur)[::self.avance][:nb]
            spectre = np.fft.fft(trames * self.oscillateur, self.code.fft)[:, self.points]
            self.audio = self.audio[nb * self.avance:]
            nouveaux = self.code.souples((spectre.real ** 2 + spectre.imag ** 2).astype(np.float32))
            self.souples = np.concatenate((self.souples[nb:], nouveaux))
            qualite, _ = self.code.correler(self.souples, np.arange(self.taille - nb, self.taille))
            for q in qualite:
                texte.append(self._tranche(q, nb))
                nb -= 1
        return "".join(texte)

    @staticmethod
    def _sommet(q: np.ndarray, i: int) -> float:
        """Position du maximum entre les points de la grille (parabole)."""
        if not 0 < i < len(q) - 1:
            return i
        a, b, c = q[i - 1], q[i], q[i + 1]
        return i + float(np.clip((a - c) / (2 * (a - 2 * b + c) - 1e-9), -0.49, 0.49)) if b > max(a, c) else i

    def _tranche(self, qualite: np.ndarray, restantes: int) -> str:
        """Une mesure de plus ; rend le texte du bloc dont le calage vient d'être confirmé."""
        if self.n < TRANCHES:                       # bloc coupé par le début du son : un caractère serait faux
            qualite = np.zeros_like(qualite)
        ligne = self.moyenne[self.n % TRANCHES]
        ligne += 0.4 * (np.minimum(qualite, 12) - ligne)
        i = int((ligne + 0.01 * qualite).argmax())  # signal fort, moyennes égales : la qualité départage
        self.notes[:-1] = self.notes[1:]
        self.notes[-1] = ligne[i] + 0.01 * qualite[i], qualite[i], self._sommet(qualite, i)
        self.n += 1
        fin = self.n - 1 - self.garde               # tranche au milieu du voisinage
        if fin - self.dernier > 1.75 * TRANCHES:
            self.signal_suivi = False
        moyenne, q, i = self.notes[self.garde]
        if moyenne < self.notes[:, 0].max() or fin - self.dernier < 0.7 * TRANCHES:
            return ""
        if not (q >= self.seuil or (q >= self.seuil_suivi and moyenne >= self.seuil_suivi)):
            return ""
        centre, i = float(i), int(round(float(i)))
        self.dernier = fin
        self.signal_suivi, self.qualite = True, float(min(1.0, (q - BRUIT) / 6))
        self.centre = self.frequence + (centre + float(self.decalages[0])) * self.bauds / PAR_SYMBOLE
        _, codes = self.code.correler(self.souples[:, i:i + 1], np.array([self.taille - restantes - self.garde]))
        return "".join(CARACTERES[c] for c in codes[0, 0])


def chercher(audio: np.ndarray, mode: str, limites: tuple = (F_MIN, F_MAX), inverse: bool = False,
             nombre: int = MAX_CANAUX) -> list[float]:
    """Centres (Hz) des émissions du mode présentes à la fin de l'audio, de la plus nette à la moins nette."""
    code = Code(mode, inverse)
    audio = np.asarray(audio[-round(2.4 * SYMBOLES * code.pas):], np.float32)   # contient toujours un bloc entier
    if len(audio) < SYMBOLES * code.pas or not audio.any():
        return []
    trames = np.lib.stride_tricks.sliding_window_view(audio, 2 * code.pas)[::code.pas // PAR_SYMBOLE]
    spectre = np.fft.rfft(trames * code.fenetre, code.fft)
    energie = (spectre.real ** 2 + spectre.imag ** 2).astype(np.float32)
    grille, demi = TAUX / code.fft, MODES[mode][1] / 2                          # Hz par point
    centres = np.arange(int(np.ceil((limites[0] + demi) / grille)), int((limites[1] - demi) / grille) + 1)
    fins = np.arange(int(code.recul[0]), len(trames))
    meilleur = np.zeros(len(centres), np.float32)

    def mesurer(rangs: np.ndarray) -> None:
        for debut in range(0, len(rangs), 16):
            r = rangs[debut:debut + 16]
            souples = code.souples(energie[:, centres[r][:, None] + code.position])
            for f in range(0, len(fins), 64):
                q, _ = code.correler(souples, fins[f:f + 64])
                meilleur[r] = np.maximum(meilleur[r], q.max(0))

    # une case de fréquence sur deux, puis toutes autour des émissions trouvées
    mesurer(np.arange(0, len(centres), 2))
    seuil = SEUILS[code.b][2]
    proches = np.flatnonzero(meilleur >= 0.9 * seuil)
    voisins = np.unique(np.concatenate((proches - 1, proches + 1)))
    voisins = voisins[(voisins >= 0) & (voisins < len(centres))]
    if len(voisins):
        mesurer(voisins)
    trouves: list[float] = []
    for i in np.argsort(-meilleur, kind="stable"):
        if meilleur[i] < seuil or len(trouves) == nombre:
            break
        hz = float(centres[i] * grille)
        if all(abs(hz - autre) >= 1.5 * demi for autre in trouves):
            trouves.append(hz)
    return trouves


BLANCS = str.maketrans("\r\n\t", "   ")


class Canal:
    """Une ligne de la réception multicanal."""

    def __init__(self, mode: str, hz: float, inverse: bool) -> None:
        self.decodeur, self.texte, self.muet = DecodeurOlivia(mode, hz, inverse, marge=1), "", 0    # centre déjà trouvé

    @property
    def hz(self) -> float:
        return self.decodeur.centre

    @property
    def actif(self) -> bool:
        return self.decodeur.signal_suivi

    def traiter(self, x: np.ndarray) -> None:
        self.texte = (self.texte + self.decodeur.feed(x).translate(BLANCS))[-400:]
        self.muet = 0 if self.actif else self.muet + len(x)


class Multicanal:
    """Jusqu'à MAX_CANAUX émissions décodées en continu, indépendantes du décodeur principal."""

    def __init__(self, mode: str, inverse: bool = False) -> None:
        self.mode, self.inverse = mode, inverse
        self.canaux: list[Canal] = []

    def traiter(self, x: np.ndarray) -> None:
        for c in self.canaux:
            c.traiter(x)
        self.canaux = [c for c in self.canaux if c.muet < OUBLI_CANAL * TAUX]

    def acquerir(self, audio: np.ndarray, frequences: list[float]) -> None:
        """Ouvre une ligne pour chaque émission nouvelle, le son récent compris."""
        canaux = list(self.canaux)
        for hz in frequences:
            ancien = next((c for c in canaux if abs(c.hz - hz) < 0.75 * MODES[self.mode][1]), None)
            if ancien is not None and abs(ancien.decodeur.frequence - hz) <= ancien.decodeur.bauds:
                continue                                    # la ligne reprendra seule, sans répéter de texte
            sortant = ancien or (max(canaux, key=lambda c: c.muet) if len(canaux) >= MAX_CANAUX else None)
            if sortant is not None:
                if sortant.muet < TAUX:
                    continue
                canaux.remove(sortant)
            c = Canal(self.mode, hz, self.inverse)
            c.traiter(audio)
            if c.actif or c.texte.strip():
                if ancien is not None:
                    c.texte = (ancien.texte + "  " + c.texte)[-400:]
                canaux.append(c)
        self.canaux = sorted(canaux, key=lambda c: c.hz)


class ReceptionOlivia:
    """Réception complète : audio du récepteur (multiple de 8 kHz) → décodeur principal, lignes, spectre. Sans Qt."""

    def __init__(self, mode: str = MODE_DEPART, inverse: bool = False, auto: bool = True, multi: bool = True) -> None:
        self.mode, self.inverse, self.auto, self.multi = mode, inverse, auto, multi
        self.taux = 0
        self.a_texte = False                    # du texte est déjà sorti
        self._sortie: deque[str] = deque()      # lue par l'interface
        self.principal = DecodeurOlivia(mode, 1500.0, inverse)
        self.repartir()

    @property
    def hz(self) -> float:
        return self.principal.centre

    def repartir(self) -> None:
        """Nouveau mode, ou bande latérale changée : tout reprend de zéro."""
        self.attente = np.zeros(0)
        # quatre blocs Olivia de son : assez pour relire le tout début d'une émission trouvée.
        # Rempli de silence, pour chercher sans attendre au démarrage.
        n = int(4 * SYMBOLES / bauds(self.mode) * TAUX / BLOC) + 1
        self.histo: deque[np.ndarray] = deque([np.zeros(BLOC)] * n, maxlen=n)
        self.compte = 0
        self.acquis = False
        self.spectre = None                     # dB, N_FFT / 2 + 1 cases
        self.banque = Multicanal(self.mode, self.inverse)
        self.principal = DecodeurOlivia(self.mode, self.hz, self.inverse)

    def regler(self, **r) -> None:
        change = any(r.get(c, getattr(self, c)) != getattr(self, c) for c in ("mode", "inverse"))
        for cle, v in r.items():
            setattr(self, cle, v)
        if not self.multi:
            self.banque.canaux = []
        if change:
            self.repartir()

    def lire_texte(self) -> str:
        t = ""
        while self._sortie:
            t += self._sortie.popleft()
        return t

    def _ajouter(self, texte: str) -> None:
        texte = texte.replace("\r\n", "\n").replace("\r", "\n")
        if texte:
            self._sortie.append(texte)
            self.a_texte = True

    def caler(self, hz: float, canal: Canal | None = None) -> None:
        """Cale le décodeur principal sur hz ; le son récent est décodé aussi. canal : ligne à suivre, reprise où elle en est."""
        loin = abs(hz - self.hz) >= MODES[self.mode][1] / 2
        if canal is not None:
            d, recent = copy.deepcopy(canal.decodeur), canal.texte      # pas de caractère perdu ni répété
        else:
            d = DecodeurOlivia(self.mode, hz, self.inverse)
            recent = d.feed(np.concatenate(self.histo))
        self.principal, self.acquis = d, True
        if not self.a_texte:
            self._ajouter(recent)
        elif loin:
            self._ajouter(f"\n[{hz:.0f} Hz] " + recent)

    def choisir(self, hz: float) -> None:
        """Clic sur une ligne ou sur le spectre : l'émission la plus proche, sinon hz tel quel."""
        bande = MODES[self.mode][1]
        self.auto = False
        proche = min(self.banque.canaux, key=lambda c: abs(c.hz - hz), default=None)
        if proche is not None and abs(proche.hz - hz) <= max(40.0, bande / 2):
            self.caler(proche.hz, proche)
            return
        trouve = chercher(np.concatenate(self.histo), self.mode, (max(F_MIN, hz - bande), min(F_MAX, hz + bande)),
                          self.inverse, 1)
        self.caler(trouve[0] if trouve else min(max(hz, F_MIN + bande / 2), F_MAX - bande / 2))

    def traiter(self, audio: np.ndarray, taux: int) -> None:
        if taux != self.taux:
            self.taux, self.facteur, self.phase = taux, max(1, round(taux / TAUX)), 0
            self.h = firwin(8 * self.facteur + 1, 3600, fs=taux) if self.facteur > 1 else np.ones(1)
            self.memoire = np.zeros(len(self.h) - 1)
        if self.facteur > 1:
            y, self.memoire = lfilter(self.h, 1.0, audio.astype(np.float64), zi=self.memoire)
            x = y[self.phase::self.facteur]
            self.phase = (self.phase - len(audio)) % self.facteur
        else:
            x = audio.astype(np.float64)
        self.attente = np.concatenate((self.attente, x))
        while len(self.attente) >= BLOC:
            bloc, self.attente = self.attente[:BLOC], self.attente[BLOC:]
            self._bloc(bloc)

    def _bloc(self, x: np.ndarray) -> None:
        self.histo.append(x)
        self.compte += 1
        if self.acquis or not self.auto:
            self._ajouter(self.principal.feed(x))
        if self.multi:
            self.banque.traiter(x)
        if self.compte >= N_FFT // BLOC and self.compte % 3 == 0:               # cinq spectres par seconde
            son = np.concatenate(list(self.histo)[-(N_FFT // BLOC):]) * np.hanning(N_FFT)
            p = 10 * np.log10(np.abs(np.fft.rfft(son)) ** 2 + 1e-12)
            self.spectre = p if self.spectre is None else 0.6 * self.spectre + 0.4 * p
        libre = self.auto and not self.principal.signal_suivi
        if self.compte % RECHERCHE or not (self.multi or libre):
            return
        son = np.concatenate(self.histo)
        f = chercher(son, self.mode, (F_MIN, F_MAX), self.inverse, MAX_CANAUX if self.multi else 1)
        if self.multi:
            self.banque.acquerir(son, f)
        # déjà calé à cet endroit : le décodeur reprendra seul, sans répéter de texte
        p = self.principal
        if f and libre and not (self.acquis and abs(f[0] - p.frequence) <= 0.75 * p.marge * p.bauds):
            self.caler(f[0])

    def lignes(self) -> list[tuple[float, bool, str]]:
        """(Hz, actif, texte) de chaque ligne, de la plus grave à la plus aiguë."""
        return [(c.hz, c.actif, c.texte) for c in self.banque.canaux]


# ======================================================================= module
try:
    from PySide6.QtCore import QPointF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QPolygonF, QTextCursor
    from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLabel,
                                   QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem,
                                   QVBoxLayout, QWidget)

    from sdrmod.modules import Module
except ImportError:                                          # décodeur seul (essais sans Qt)
    QWidget = object
    Module = object


class VueSpectre(QWidget):
    """Spectre de l'audio (200 à 3 000 Hz) : émissions trouvées et émission suivie ; un clic en suit une autre."""

    def __init__(self, reception: ReceptionOlivia, sur_clic) -> None:
        super().__init__()
        self.reception, self.sur_clic = reception, sur_clic
        self.setMinimumHeight(70)
        self.setMaximumHeight(90)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip("Spectre de l'audio : cliquez sur une émission pour la suivre")
        self.setCursor(Qt.CursorShape.CrossCursor)

    def _x(self, f: float) -> float:
        return (f - F_MIN) / (F_MAX - F_MIN) * self.width()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(8, 14, 24))
        h, r, sp = self.height(), self.reception, self.reception.spectre
        if sp is not None:
            v = sp[round(F_MIN * N_FFT / TAUX):round(F_MAX * N_FFT / TAUX) + 1]
            bas = float(np.percentile(v, 20)) - 3
            haut = max(bas + 25, float(v.max()) + 3)
            p.setPen(QPen(QColor(0, 229, 255), 1))
            p.drawPolyline(QPolygonF([QPointF(self.width() * k / (len(v) - 1), h - (y - bas) / (haut - bas) * (h - 4))
                                      for k, y in enumerate(v)]))
        for f, actif, _t in r.lignes():
            p.setPen(QPen(QColor(255, 210, 80) if actif else QColor(120, 130, 150), 2))
            p.drawLine(QPointF(self._x(f), h - 8), QPointF(self._x(f), h))
        p.setPen(QPen(QColor(57, 255, 159) if r.principal.signal_suivi else QColor(120, 130, 150), 1, Qt.PenStyle.DashLine))
        demi = MODES[r.mode][1] / 2
        for f in (r.hz - demi, r.hz + demi):                # bords de l'émission suivie
            p.drawLine(QPointF(self._x(f), 0), QPointF(self._x(f), h))
        p.end()

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self.width():
            self.sur_clic(F_MIN + ev.position().x() / self.width() * (F_MAX - F_MIN))


class DecodeurOliviaModule(Module):
    mode_conseille = "USB"     # pris à l'ouverture si le récepteur est dans un mode numérique
    nom = "Décodeur Olivia"
    description = ("Olivia (4/125 à 32/1000), les textes des radioamateurs lisibles même quand le signal est inaudible, "
                   "décodés depuis l'audio USB ou LSB. Réception multicanal (jusqu'à 12 émissions à la fois, une ligne "
                   "chacune), accord automatique, fréquences préréglées du 160 m au 10 m, journal.")

    def demarrer(self) -> None:
        self.mode = self.ctx.mode()
        self.reception = ReceptionOlivia(inverse=self.mode == "LSB")
        self.journal = None
        self.prereglage = None
        self.perdus = 0
        self.silence = False
        self._file: queue.Queue = queue.Queue(maxsize=128)
        self._ordres: queue.Queue = queue.Queue()      # réglages et clics, faits par le fil de décodage
        self._actif = True
        self._fil = threading.Thread(target=self._boucle, name="decodeur-olivia", daemon=True)
        self._fil.start()
        self.abonner("audio", self._sur_audio)
        self.abonner("vfo", self._sur_vfo)

    # ------------------------------------------------------------- thread DSP : rapide
    def _sur_audio(self, audio: np.ndarray, taux: int) -> None:
        try:
            self._file.put_nowait((audio.copy(), taux))
        except queue.Full:
            self.perdus += 1

    def _sur_vfo(self, _f: float, mode: str) -> None:
        if (mode == "LSB") != (self.mode == "LSB"):
            self._regler(inverse=mode == "LSB")        # en LSB, tonalités en ordre inverse
        self.mode = mode

    def _regler(self, **r) -> None:
        self._ordres.put(lambda: self.reception.regler(**r))

    # ------------------------------------------------------------- fil de décodage
    def _boucle(self) -> None:
        while self._actif:
            while not self._ordres.empty():
                self._ordres.get()()
            try:
                tache = self._file.get(timeout=0.2)
            except queue.Empty:
                continue
            if tache is None:
                break
            audio, taux = tache
            self.silence = not np.any(audio)
            self.reception.traiter(audio, taux)

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)

        ligne = QHBoxLayout()
        self.c_mode = QComboBox()
        self.c_mode.addItems(list(MODES))
        self.c_mode.setToolTip("Nombre de tonalités / largeur en Hz : à régler comme l'émetteur. 8/250 est le plus courant")
        self.c_mode.setCurrentText(MODE_DEPART)
        self.c_mode.currentTextChanged.connect(self._choisir_mode)
        ligne.addWidget(self.c_mode)
        self.c_freq = QComboBox()
        self.c_freq.addItem("Prérégler une fréquence…")
        for f, nom, mode in FREQUENCES:
            self.c_freq.addItem(f"{f / 1e6:.4f} MHz · {nom} · {mode}".replace(".", ",", 1))
        self.c_freq.setToolTip("Accorde le récepteur en USB sur une fréquence Olivia (ondes courtes : clé qui reçoit la HF "
                               "ou convertisseur)")
        self.c_freq.activated.connect(self._preregler)
        ligne.addWidget(self.c_freq, 1)
        lay.addLayout(ligne)
        self.avertissement = QLabel()
        self.avertissement.setWordWrap(True)
        self.avertissement.setStyleSheet("color: #ff7043")
        self.avertissement.hide()
        lay.addWidget(self.avertissement)

        self.vue = VueSpectre(self.reception, self._choisir)
        lay.addWidget(self.vue)

        ligne = QHBoxLayout()
        self.c_auto = QCheckBox("Accord auto")
        self.c_auto.setChecked(True)
        self.c_auto.setToolTip("Cale le décodeur sur l'émission la plus nette, et en cherche une autre quand elle s'arrête. "
                               "Un clic sur une ligne ou sur le spectre l'arrête.")
        self.c_auto.clicked.connect(lambda v: self._regler(auto=v))
        self.c_multi = QCheckBox("Multicanal")
        self.c_multi.setChecked(True)
        self.c_multi.setToolTip(f"Décode jusqu'à {MAX_CANAUX} émissions Olivia à la fois entre {F_MIN:.0f} et {F_MAX:.0f} Hz, "
                                "une ligne chacune")
        self.c_multi.toggled.connect(self._basculer_multi)
        self.l_multi = QLabel("")
        self.l_multi.setStyleSheet("color: gray")
        ligne.addWidget(self.c_auto)
        ligne.addWidget(self.c_multi)
        ligne.addStretch(1)
        ligne.addWidget(self.l_multi)
        lay.addLayout(ligne)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Audio (Hz)", "État", "Texte reçu · cliquer pour suivre"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setWordWrap(False)
        self.table.setFont(QFont("DejaVu Sans Mono", 10))
        entete = self.table.horizontalHeader()
        entete.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        entete.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        entete.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setDefaultSectionSize(self.table.fontMetrics().lineSpacing() + 6)
        self.table.cellClicked.connect(self._suivre_ligne)
        self.table.setMinimumHeight(4 * self.table.verticalHeader().defaultSectionSize())

        self.zone = QPlainTextEdit()
        self.zone.setReadOnly(True)
        self.zone.setFont(QFont("DejaVu Sans Mono", 11))
        self.zone.setMaximumBlockCount(3000)
        self.zone.setPlaceholderText("USB, squelch ouvert : choisissez une fréquence Olivia, le texte de l'émission la plus "
                                     "nette s'affiche ici…")
        self.zone.setMinimumHeight(5 * self.zone.fontMetrics().lineSpacing() + 12)
        self.partage = QSplitter(Qt.Orientation.Vertical)
        self.partage.addWidget(self.table)
        self.partage.addWidget(self.zone)
        self.partage.setChildrenCollapsible(False)
        self.partage.setSizes([180, 220])
        lay.addWidget(self.partage, 1)

        self.etat = QLabel("—")
        self.etat.setWordWrap(True)
        lay.addWidget(self.etat)

        ligne = QHBoxLayout()
        b_usb, b_lsb = QPushButton("USB"), QPushButton("LSB")
        b_usb.setToolTip("Passe le VFO en USB (l'usage en Olivia)")
        b_lsb.setToolTip("Passe le VFO en LSB")
        b_usb.clicked.connect(lambda: self.ctx.regler_mode("USB"))
        b_lsb.clicked.connect(lambda: self.ctx.regler_mode("LSB"))
        b_eff = QPushButton("Effacer")
        b_eff.clicked.connect(self.zone.clear)
        b_cop = QPushButton("Copier")
        b_cop.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.zone.toPlainText()))
        self.c_journal = QCheckBox("Journal")
        self.c_journal.setToolTip("Enregistre le texte décodé, horodaté, dans le dossier du module")
        self.c_journal.toggled.connect(self._basculer_journal)
        for b in (b_usb, b_lsb, b_eff, b_cop, self.c_journal):
            ligne.addWidget(b)
        lay.addLayout(ligne)

        self.minuterie = QTimer(w, interval=200, timeout=self._rafraichir)
        self.minuterie.start()
        return w

    def _choisir_mode(self, mode: str) -> None:
        self.c_auto.setChecked(True)
        self._regler(mode=mode, auto=True)

    def _preregler(self, i: int) -> None:
        if i <= 0:
            return
        f, _nom, mode = FREQUENCES[i - 1]
        avant_f, avant_mode = self.ctx.frequence(), self.ctx.mode()
        self.ctx.regler_mode("USB")
        self.ctx.regler_frequence(f)
        if abs(self.ctx.frequence() - f) <= 1:
            self.prereglage = f
            self.avertissement.hide()
            self.c_mode.setCurrentText(mode)
            self._choisir_mode(mode)                   # accord automatique remis, même si le mode n'a pas changé
            return
        self.ctx.regler_mode(avant_mode)               # hors de la plage de la clé : retour où l'on était
        self.ctx.regler_frequence(avant_f)
        self.c_freq.setCurrentIndex(0)
        mhz = f"{f / 1e6:.4f}".replace(".", ",")
        self.avertissement.setText(f"{mhz} MHz est hors de la plage de la clé : réception impossible. "
                                   "Ondes courtes : convertisseur HF (réglage « Convertisseur »), clé RTL-SDR Blog V4 ou "
                                   "échantillonnage direct.")
        self.avertissement.show()

    def _basculer_multi(self, actif: bool) -> None:
        self.table.setVisible(actif)
        self._regler(multi=actif)

    def _choisir(self, hz: float) -> None:
        self.c_auto.setChecked(False)
        self._ordres.put(lambda: self.reception.choisir(hz))

    def _suivre_ligne(self, rangee: int, _colonne: int) -> None:
        item = self.table.item(rangee, 0)
        if item is not None:
            self._choisir(float(item.data(Qt.ItemDataRole.UserRole)))

    def _remplir_table(self) -> None:
        r = self.reception
        if not r.multi:
            self.l_multi.setText("")
            return
        lignes = r.lignes()
        self.l_multi.setText(f"{sum(a for _f, a, _t in lignes)} en réception · {len(lignes)}/{MAX_CANAUX} lignes")
        largeur = max(20, self.table.columnWidth(2) // max(1, self.table.fontMetrics().horizontalAdvance("M")) - 1)
        self.table.setRowCount(len(lignes))
        for k, (f, actif, texte) in enumerate(lignes):
            suivie = abs(f - r.hz) < MODES[r.mode][1] / 2
            for c, v in enumerate((f"{f:7.1f}", "● RX" if actif else "○ —", texte[-largeur:])):
                item = self.table.item(k, c)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(k, c, item)
                if item.text() != v:
                    item.setText(v)
                item.setForeground(QColor(255, 210, 80) if actif else QColor(150, 160, 175))
                item.setBackground(QColor(60, 45, 20) if suivie else QColor(0, 0, 0, 0))
            self.table.item(k, 0).setData(Qt.ItemDataRole.UserRole, f)

    def _rafraichir(self) -> None:
        r = self.reception
        morceau = r.lire_texte()
        if morceau:
            self.ctx.bus.publier("decodage", self.nom, {"morceau": morceau})
            self.zone.moveCursor(QTextCursor.MoveOperation.End)
            self.zone.insertPlainText(morceau)
            self.zone.moveCursor(QTextCursor.MoveOperation.End)
            if self.journal:
                self.journal.write(morceau)
                self.journal.flush()
        if self.prereglage and (abs(self.ctx.frequence() - self.prereglage) > 1 or self.mode != "USB"):
            self.prereglage = None                     # on a quitté la fréquence préréglée : elle peut être rechoisie
            self.c_freq.setCurrentIndex(0)
        self._remplir_table()
        self.vue.update()
        if self.mode not in ("USB", "LSB"):
            t = f"Mode {self.mode} : passez en USB pour décoder"
        elif self.silence:
            t = "Squelch fermé : ouvrez-le pour décoder"
        elif r.spectre is None:
            t = "En attente de l'audio…"
        elif r.principal.signal_suivi:
            t = f"{r.mode} suivi à {r.hz:.0f} Hz · qualité {100 * r.principal.qualite:.0f} %"
        else:
            t = f"Recherche d'une émission {r.mode}…" if r.auto else f"En attente de signal à {r.hz:.0f} Hz"
        self.etat.setText(t + (f" · {self.perdus} blocs perdus" if self.perdus else ""))

    def _basculer_journal(self, actif: bool) -> None:
        if actif:
            nom = time.strftime("olivia_%Y%m%d.txt")
            self.journal = open(self.ctx.dossier_donnees("decodeur_olivia") / nom, "a", encoding="utf-8")
            self.journal.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')} {self.ctx.frequence() / 1e6:.4f} MHz "
                               f"{self.mode} {self.reception.mode}]\n")
        elif self.journal:
            self.journal.close()
            self.journal = None

    def arreter(self) -> None:
        self._actif = False
        try:
            self._file.put_nowait(None)
        except queue.Full:
            pass
        self._fil.join(timeout=2)
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
        if self.journal:
            self.journal.close()
            self.journal = None
