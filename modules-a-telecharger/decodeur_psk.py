# SPDX-License-Identifier: MIT
"""Décodeur PSK pour SDR Modulaire : PSK31 et modes voisins des radioamateurs, décodés depuis l'audio.

Le PSK envoie du texte en changeant la phase d'une porteuse très étroite : BPSK31, 63, 125, 250, 500 (inversion de phase)
et QPSK31 (quatre phases, avec correction d'erreurs). Les caractères sont en Varicode, courts pour les plus courants.

    audio (USB ou LSB) → 8 kHz → mélange à 0 Hz et passe-bas → horloge des symboles (creux d'énergie aux inversions)
          → phase d'un symbole au suivant → bits (Viterbi en QPSK) → Varicode → texte

Le texte ne sort que si la phase est cohérente et le rythme des symboles présent : rien sur du bruit ou une porteuse fixe.
Une recherche dans 1,5 s d'audio trouve les émissions ; jusqu'à 12 sont décodées à la fois, une ligne chacune, et
l'accord automatique cale le décodeur principal sur la plus nette. Même réception que dans SDR Web.

Installation : copier ce fichier dans ~/.config/sdr-modulaire/modules/, puis Modules → Gérer → « Rescanner les dossiers ».
Le décodeur ne dépend que de numpy et scipy : il s'essaie sans Qt (tests/test_decodeur_psk.py).
"""

from __future__ import annotations

import copy
import queue
import threading
import time
from collections import deque

import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.signal import butter, find_peaks, firwin, lfilter, sosfilt

TAUX = 8000                      # taux de travail (Hz)
F_MIN, F_MAX = 200.0, 3000.0     # plage de recherche (Hz audio)
MAX_CANAUX = 12
OUBLI_CANAL = 12                 # s sans signal avant de retirer une ligne
N_FFT = 4096                     # spectre affiché
BLOC, N_HISTO = 512, 24          # 24 blocs de 64 ms : 1,5 s d'audio pour chercher les émissions

# Fréquences PSK habituelles (VFO en USB, IARU région 1) : l'activité est de 0 à 3 kHz au-dessus.
FREQUENCES = [
    (1_838_000, "160 m"), (3_580_000, "80 m"), (7_040_000, "40 m"), (10_142_000, "30 m"),
    (14_070_000, "20 m, la plus active"), (18_100_000, "17 m"), (21_070_000, "15 m"), (24_920_000, "12 m"),
    (28_120_000, "10 m"), (50_290_000, "6 m"),
]

# mode : (bauds, ordre de la modulation de phase)
MODES = {
    "BPSK31": (31.25, 2),
    "BPSK63": (62.5, 2),
    "BPSK125": (125, 2),
    "BPSK250": (250, 2),
    "BPSK500": (500, 2),
    "QPSK31": (31.25, 4),
}

# Varicode du PSK31, rangé par code ASCII.
# https://www.arrl.org/psk31-spec and https://det.bi.ehu.es/jtpjatae/psk31theory.html
VARICODE = """
1010101011 1011011011 1011101101 1101110111 1011101011 1101011111 1011101111 1011111101
1011111111 11101111 11101 1101101111 1011011101 11111 1101110101 1110101011
1011110111 1011110101 1110101101 1110101111 1101011011 1101101011 1101101101 1101010111
1101111011 1101111101 1110110111 1101010101 1101011101 1110111011 1011111011 1101111111
1 111111111 101011111 111110101 111011011 1011010101 1010111011 101111111
11111011 11110111 101101111 111011111 1110101 110101 1010111 110101111
10110111 10111101 11101101 11111111 101110111 101011011 101101011 110101101
110101011 110110111 11110101 110111101 111101101 1010101 111010111 1010101111
1010111101 1111101 11101011 10101101 10110101 1110111 11011011 11111101
101010101 1111111 111111101 101111101 11010111 10111011 11011101 10101011
11010101 111011101 10101111 1101111 1101101 101010111 110110101 101011101
101110101 101111011 1010101101 111110111 111101111 111111011 1010111111 101101101
1011011111 1011 1011111 101111 101101 11 111101 1011011
101011 1101 111101011 10111111 11011 111011 1111 111
111111 110111111 10101 10111 101 110111 1111011 1101011
11011111 1011101 111010101 1010110111 110111011 1010110101 1011010111 1110110101
""".split()
CHARACTERS = {code: chr(i) for i, code in enumerate(VARICODE) if i in (9, 10, 13) or 32 <= i < 127}

# QPSK31 : saut de phase de chaque état du codeur convolutif de 5 bits, en quarts de tour.
QPSK_PHASES = (
    2, 1, 3, 0, 3, 0, 2, 1, 0, 3, 1, 2, 1, 2, 0, 3,
    1, 2, 0, 3, 0, 3, 1, 2, 3, 0, 2, 1, 2, 1, 3, 0,
)
QPSK_SYMBOLS = (1j ** np.asarray(QPSK_PHASES)).reshape(2, 16)
QPSK_PREDECESSORS = np.arange(32).reshape(2, 16) >> 1
QPSK_STATES = np.arange(16)
TRACEBACK = 25


class Viterbi:
    def __init__(self):
        # on peut arriver au milieu d'une émission
        self.scores = np.zeros(16)
        self.paths = np.zeros(16, np.int32)
        self.symbols = 0

    def feed(self, phase):
        candidates = self.scores[QPSK_PREDECESSORS] + (phase * QPSK_SYMBOLS.conj()).real
        winners = candidates.argmax(axis=0)
        predecessors = QPSK_PREDECESSORS[winners, QPSK_STATES]
        self.scores = candidates[winners, QPSK_STATES]
        self.scores -= self.scores.max()
        self.paths = ((self.paths[predecessors] << 1) | (QPSK_STATES & 1)) & ((1 << TRACEBACK) - 1)
        self.symbols += 1
        if self.symbols >= TRACEBACK:
            return int(self.paths[self.scores.argmax()] >> (TRACEBACK - 1))
        return None


class DecodeurPSK:
    """Une émission : audio à 8 kHz → mélange à 0 Hz, horloge des symboles, porteuse, Varicode → texte."""

    def __init__(self, mode="BPSK31", frequency=1000, reverse=False):
        self.baud, self.order = MODES[mode]
        self.frequency = frequency
        self.reverse = reverse
        # au moins huit points par symbole pour l'horloge
        self.decimation = min(8, int(TAUX / self.baud / 8))
        self.period = round(TAUX / self.decimation / self.baud)
        self.filter = butter(4, self.baud * 0.8, fs=TAUX, output="sos")
        self.filter_state = np.zeros((len(self.filter), 2), complex)
        self.sample = 0
        self.baseband = np.zeros(2 * self.period, complex)
        self.center = None
        self.clock_weights = np.exp(2j * np.pi * np.arange(self.period) / self.period)
        self.clock = 0j
        self.clock_power = 0.0
        self.carrier = 0j
        self.previous = None
        self.bits = ""
        self.synchronized = False
        self.locked = False
        self.coherence = 0.0
        self.viterbi = Viterbi() if self.order == 4 else None

    @property
    def qualite_horloge(self):
        return abs(self.clock) / max(self.clock_power, 1e-12)

    @property
    def signal_suivi(self):
        return self.locked and self.qualite_horloge >= 0.065

    def _character(self, bit):
        if bit is None:
            return ""
        self.bits = (self.bits + str(bit))[-13:]
        if not self.bits.endswith("00"):
            return ""
        # un code Varicode commence toujours par 1 : un 0 resté d'un
        # silence (suite de 0 de longueur impaire) ne doit pas le gâcher
        code, self.bits = self.bits[:-2].lstrip("0"), ""
        character = CHARACTERS.get(code, "") if self.synchronized else ""
        self.synchronized = True
        return character

    def feed(self, samples):
        if len(samples) == 0:
            return ""
        indices = self.sample + np.arange(len(samples))
        mixed = samples * np.exp(-2j * np.pi * self.frequency / TAUX * indices)
        filtered, self.filter_state = sosfilt(self.filter, mixed, zi=self.filter_state)
        decimated = filtered[(-self.sample) % self.decimation::self.decimation]
        self.sample += len(samples)
        self.baseband = np.concatenate((self.baseband, decimated))
        text = []
        cursor = 2 * self.period
        while cursor + 2 * self.period <= len(self.baseband):
            symbol = self.baseband[cursor:cursor + self.period]
            energy = abs(symbol) ** 2
            # L'énergie se creuse aux inversions de phase : son harmonique au rythme des
            # symboles donne leur milieu, où que commence le bloc d'audio.
            self.clock = 0.94 * self.clock + np.dot(energy, self.clock_weights)
            self.clock_power = 0.94 * self.clock_power + energy.sum()
            position = int(round(np.angle(self.clock) * self.period / (2 * np.pi)))
            if self.center is not None:
                # la position la plus proche de la précédente : pas de symbole sauté
                position += self.period * round((self.center - position) / self.period)
            current = self.baseband[cursor + position]
            cursor += self.period
            if abs(position) >= self.period:
                shift = self.period if position > 0 else -self.period
                cursor += shift
                position -= shift
            self.center = position
            previous, self.previous = self.previous, current
            if previous is None:
                continue
            differential = current * previous.conjugate()
            if abs(differential) < 1e-10:
                self.carrier *= 0.8
                self.coherence *= 0.8
                self.locked = False
                self.bits, self.synchronized = "", False
                if self.viterbi is not None and self.viterbi.symbols:
                    self.viterbi = Viterbi()
                continue
            # puissance 2 ou 4 : la modulation disparaît, reste la rotation de la porteuse
            unit = differential / abs(differential)
            self.carrier = 0.9 * self.carrier + 0.1 * unit ** self.order
            self.coherence = abs(self.carrier)
            was_locked = self.locked
            self.locked = self.coherence > (0.43 if was_locked else 0.66)
            if not self.locked:
                if was_locked:
                    self.bits, self.synchronized = "", False
                    if self.viterbi is not None:
                        self.viterbi = Viterbi()
                continue
            phase = unit * np.exp(-1j * np.angle(self.carrier) / self.order)
            if self.viterbi is None:
                bit = int(phase.real >= 0)
            else:
                bit = self.viterbi.feed(phase.conjugate() if self.reverse else phase)
            text.append(self._character(bit))
        self.baseband = self.baseband[cursor - 2 * self.period:]
        return "".join(text)


def chercher(samples, mode, limits, reverse=False, count=12):
    """Porteuses PSK (Hz) trouvées dans un bloc d'audio, de la plus sûre à la moins sûre."""
    baud, order = MODES[mode]
    if len(samples) < TAUX / baud * 12:
        return []
    spacing = TAUX / len(samples)
    power = abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2
    weighted = gaussian_filter1d(power, baud / (3 * spacing))
    peaks, _ = find_peaks(weighted, distance=max(1, round(baud / (2 * spacing))))
    peaks = peaks[(peaks * spacing >= limits[0]) & (peaks * spacing <= limits[1])]
    floor = np.median(power[int(limits[0]/spacing):int(limits[1]/spacing)+1]) / np.log(2)
    peaks = peaks[weighted[peaks] > max(1e-10, 2 * floor)]
    candidates = []
    for peak in peaks[np.argsort(weighted[peaks])[::-1][:max(6, count * 2)]]:
        # préambule : deux raies égales, à un demi-baud de part et d'autre
        offsets = [0, -baud / (2 * order), baud / (2 * order)]
        for sign in (-1, 1):
            other = peak + sign * round(baud / spacing)
            if 0 <= other < len(weighted) and weighted[other] > 0.45 * weighted[peak]:
                offsets.append(sign * baud / 2)
        for offset in offsets:
            hz = peak * spacing + offset
            probe = DecodeurPSK(mode, hz, reverse)
            probe.feed(samples)
            if not probe.signal_suivi:
                continue
            correction = np.angle(probe.carrier) * baud / (2 * np.pi * order)
            frequency = hz + correction
            if not limits[0] <= frequency <= limits[1]:
                continue
            # à un demi-baud de la porteuse, la phase paraît aussi cohérente mais le texte est faux :
            # la vraie porteuse a autant de puissance de chaque côté
            k, large = round(frequency / spacing), round(baud / spacing)
            cotes = [max(power[max(0, k - large):k].sum() - large * floor, 1e-12),
                     max(power[k + 1:k + 1 + large].sum() - large * floor, 1e-12)]
            score = probe.qualite_horloge * probe.coherence * weighted[peak] ** 0.25 * min(cotes) / max(cotes)
            candidates.append((score, float(frequency)))
    result = []
    for _, hz in sorted(candidates, reverse=True):
        if all(abs(hz - other) >= baud * 1.12 for other in result):
            result.append(hz)
            if len(result) == count:
                break
    return result


class Canal:
    """Une ligne de la réception multicanal."""

    def __init__(self, mode: str, hz: float, inverse: bool) -> None:
        self.hz, self.decodeur, self.texte, self.muet = hz, DecodeurPSK(mode, hz, inverse), "", 0

    @property
    def actif(self) -> bool:
        return self.decodeur.signal_suivi

    def traiter(self, x: np.ndarray) -> None:
        self.texte = (self.texte + self.decodeur.feed(x).translate(BLANCS))[-400:]
        self.muet = 0 if self.actif else self.muet + len(x)


BLANCS = str.maketrans("\r\n\t", "   ")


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
            ancien = next((c for c in canaux if abs(c.hz - hz) < MODES[self.mode][0] * 1.05), None)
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


class ReceptionPSK:
    """Réception complète : audio du récepteur (multiple de 8 kHz) → décodeur principal, lignes, spectre. Sans Qt."""

    def __init__(self, mode: str = "BPSK31", inverse: bool = False, auto: bool = True, multi: bool = True) -> None:
        self.mode, self.inverse, self.auto, self.multi = mode, inverse, auto, multi
        self.hz = 1000.0
        self.taux = 0
        self.a_texte = False                    # du texte est déjà sorti
        self._sortie: deque[str] = deque()      # lue par l'interface
        self.repartir()

    def repartir(self) -> None:
        """Nouveau mode, ou bande latérale changée : tout reprend de zéro."""
        self.attente = np.zeros(0)
        self.histo: deque[np.ndarray] = deque(maxlen=N_HISTO)
        self.prochaine = 0
        self.acquis = False
        self.spectre = None                     # dB, N_FFT / 2 + 1 cases
        self.banque = Multicanal(self.mode, self.inverse)
        self.principal = DecodeurPSK(self.mode, self.hz, self.inverse)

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
        loin = abs(hz - self.hz) >= MODES[self.mode][0] / 2
        if canal is not None:
            d, recent = copy.deepcopy(canal.decodeur), canal.texte      # pas de caractère perdu ni répété
        else:
            d = DecodeurPSK(self.mode, hz, self.inverse)
            recent = d.feed(np.concatenate(self.histo)) if self.histo else ""
        self.hz, self.principal, self.acquis = hz, d, True
        if not self.a_texte:
            self._ajouter(recent)
        elif loin:
            self._ajouter(f"\n[{hz:.0f} Hz] " + recent)

    def choisir(self, hz: float) -> None:
        """Clic sur une ligne ou sur le spectre : l'émission la plus proche, sinon hz tel quel."""
        ecart = max(40.0, MODES[self.mode][0])
        self.auto = False
        proche = min(self.banque.canaux, key=lambda c: abs(c.hz - hz), default=None)
        if proche is not None and abs(proche.hz - hz) <= ecart:
            self.caler(proche.hz, proche)
            return
        trouve = []
        if len(self.histo) == N_HISTO:
            trouve = chercher(np.concatenate(self.histo), self.mode, (max(F_MIN, hz - ecart), min(F_MAX, hz + ecart)),
                              self.inverse, 1)
        self.caler(trouve[0] if trouve else hz)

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
        if self.acquis or not self.auto:
            self._ajouter(self.principal.feed(x))
        if self.multi:
            self.banque.traiter(x)
        self.prochaine -= 1
        if len(self.histo) >= N_FFT // BLOC and self.prochaine % 3 == 0:        # cinq spectres par seconde
            son = np.concatenate(list(self.histo)[-(N_FFT // BLOC):]) * np.hanning(N_FFT)
            p = 10 * np.log10(np.abs(np.fft.rfft(son)) ** 2 + 1e-12)
            self.spectre = p if self.spectre is None else 0.6 * self.spectre + 0.4 * p
        cherche = self.multi or (self.auto and not self.principal.signal_suivi)
        if self.prochaine > 0 or len(self.histo) < N_HISTO or not cherche:
            return
        self.prochaine = N_HISTO                                                # une recherche toutes les 1,5 s
        son = np.concatenate(self.histo)
        f = chercher(son, self.mode, (F_MIN, F_MAX), self.inverse, MAX_CANAUX if self.multi else 1)
        if self.multi:
            self.banque.acquerir(son, f)
        if f and self.auto and not self.principal.signal_suivi:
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

    def __init__(self, reception: ReceptionPSK, sur_clic) -> None:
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
        p.drawLine(QPointF(self._x(r.hz), 0), QPointF(self._x(r.hz), h))
        p.end()

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self.width():
            self.sur_clic(F_MIN + ev.position().x() / self.width() * (F_MAX - F_MIN))


class DecodeurPSKModule(Module):
    mode_conseille = "USB"     # pris à l'ouverture si le récepteur est dans un mode numérique
    nom = "Décodeur PSK"
    description = ("PSK31 et modes voisins des radioamateurs (BPSK31, 63, 125, 250, 500 et QPSK31), décodés depuis l'audio "
                   "USB ou LSB. Réception multicanal (jusqu'à 12 émissions à la fois, une ligne chacune), accord "
                   "automatique, fréquences préréglées du 160 m au 6 m, journal.")

    def demarrer(self) -> None:
        self.mode = self.ctx.mode()
        self.reception = ReceptionPSK(inverse=self.mode == "LSB")
        self.journal = None
        self.prereglage = None
        self.perdus = 0
        self.silence = False
        self._file: queue.Queue = queue.Queue(maxsize=128)
        self._ordres: queue.Queue = queue.Queue()      # réglages et clics, faits par le fil de décodage
        self._actif = True
        self._fil = threading.Thread(target=self._boucle, name="decodeur-psk", daemon=True)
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
            self._regler(inverse=mode == "LSB")        # QPSK : sauts de phase à l'envers en LSB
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
        self.c_mode.setToolTip("Mode de l'émission : BPSK31 est de loin le plus courant")
        self.c_mode.currentTextChanged.connect(self._choisir_mode)
        ligne.addWidget(self.c_mode)
        self.c_freq = QComboBox()
        self.c_freq.addItem("Prérégler une fréquence…")
        for f, nom in FREQUENCES:
            self.c_freq.addItem(f"{f / 1e6:.3f} MHz · {nom}".replace(".", ",", 1))
        self.c_freq.setToolTip("Accorde le récepteur en USB sur une fréquence PSK (ondes courtes : clé qui reçoit la HF "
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
        self.c_multi.setToolTip(f"Décode jusqu'à {MAX_CANAUX} émissions PSK à la fois entre {F_MIN:.0f} et {F_MAX:.0f} Hz, "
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
        self.zone.setPlaceholderText("USB, squelch ouvert : choisissez une fréquence PSK, le texte de l'émission la plus "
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
        b_usb.setToolTip("Passe le VFO en USB (l'usage en PSK)")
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
        f = FREQUENCES[i - 1][0]
        avant_f, avant_mode = self.ctx.frequence(), self.ctx.mode()
        self.ctx.regler_mode("USB")
        self.ctx.regler_frequence(f)
        if abs(self.ctx.frequence() - f) <= 1:
            self.prereglage = f
            self.avertissement.hide()
            return
        self.ctx.regler_mode(avant_mode)               # hors de la plage de la clé : retour où l'on était
        self.ctx.regler_frequence(avant_f)
        self.c_freq.setCurrentIndex(0)
        mhz = f"{f / 1e6:.3f}".replace(".", ",")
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
            suivie = abs(f - r.hz) < MODES[r.mode][0] / 2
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
            t = f"{r.mode} suivi à {r.hz:.0f} Hz · cohérence {100 * r.principal.coherence:.0f} %"
        else:
            t = f"Recherche d'une émission {r.mode}…" if r.auto else f"En attente de signal à {r.hz:.0f} Hz"
        self.etat.setText(t + (f" · {self.perdus} blocs perdus" if self.perdus else ""))

    def _basculer_journal(self, actif: bool) -> None:
        if actif:
            nom = time.strftime("psk_%Y%m%d.txt")
            self.journal = open(self.ctx.dossier_donnees("decodeur_psk") / nom, "a", encoding="utf-8")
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
