# SPDX-License-Identifier: MIT
"""Décodeur RTTY pour SDR Modulaire : télétype en FSK (code Baudot ITA2), décodé depuis l'audio.

Le RTTY envoie des caractères de 5 bits (code Baudot, ITA2) en déplaçant la porteuse entre deux
fréquences : le « mark » (1, la plus haute en radio) et le « space » (0), écartées du « shift ».
Chaque caractère : un bit de départ (space), 5 bits de données (poids faible d'abord), 1 à 2 bits
d'arrêt (mark). Les radioamateurs utilisent 45,45 bauds et 170 Hz, en LSB ; le service météo allemand
(DWD Pinneberg) 50 bauds et 450 Hz en ondes courtes, 85 Hz sur 147,3 kHz.

Chaîne de traitement, dans un fil à part (rien de lourd dans le thread DSP) :
  audio 48 kHz → passe-bas, 8 kHz → deux filtres adaptés (mark et space : mélange à 0 Hz puis
  fenêtre de Hann d'un bit) → enveloppes → décision avec correction automatique du seuil (ATC)
  « optimale », qui suit séparément le niveau et le bruit de chaque tonalité : le texte reste lisible
  quand l'une des deux s'efface (évanouissement sélectif) → synchronisation sur le front du bit de
  départ, moyenne sur le milieu de chaque bit, contrôle du bit d'arrêt → Baudot (lettres / chiffres,
  retour aux lettres après une espace).

Contrôle d'alternance : un caractère n'est affiché que si mark et space dominent tour à tour (sur ~1 s,
au moins 55 % du temps l'une des deux tonalités est deux fois plus forte que l'autre, chacune au moins 5 %).
Deux porteuses fixes ou du bruit ne donnent donc plus de texte au hasard.

Réception multicanal (classe Multicanal) : chaque seconde, les paires de tonalités au bon écart sont
cherchées dans le spectre ; jusqu'à 12 sont décodées en même temps, une ligne chacune. Un clic sur une
ligne y cale le décodeur principal. Une ligne sans alternance depuis 20 s est retirée.

Mode USB ou LSB, squelch ouvert. En USB le mark est la tonalité la plus aiguë, en LSB la plus grave :
le module suit le mode du VFO ; « Inverser » échange les deux (émission en polarité inverse).
« Accorder » cherche les deux tonalités dans le spectre ; l'AFC suit ensuite une lente dérive.
Le décodeur (classe DecodeurRTTY) ne dépend que de numpy : il s'essaie sans Qt (tests/test_decodeur_rtty.py).
"""

from __future__ import annotations

import queue
import threading
import time

import numpy as np

TAUX = 8000                      # taux de travail (Hz)
DECIM_BIT = 8                    # 8 kHz → 1 kHz après les filtres adaptés
TAUX_BIT = TAUX // DECIM_BIT
N_FFT = 8192                     # spectre : ~1 s, 0,98 Hz par case
F_MIN, F_MAX = 200.0, 3400.0     # plage de recherche des tonalités (Hz audio)
ALT_TAU = 1000                   # alternance : moyenne sur ~1 s (échantillons à 1 kHz)
ALT_RAPPORT = 2.0                # une tonalité « domine » si son amplitude est 2 fois l'autre
ALT_TOTAL, ALT_CHACUNE = 0.55, 0.05
ALT_BASCULES = 6.0               # passages mark ↔ space par seconde, au moins (RTTY : 12 à 40)
MAX_CANAUX = 12
OUBLI_CANAL = 20.0               # s sans alternance avant de retirer une ligne
ESSAI_CANAL = 5.0                # s pour qu'une paire trouvée dans le spectre montre une alternance

# Réglages proposés : nom, bauds, shift (Hz)
REGLAGES = [
    ("45,45 Bd · 170 Hz · radioamateurs", 45.45, 170),
    ("75 Bd · 170 Hz · radioamateurs", 75.0, 170),
    ("50 Bd · 170 Hz", 50.0, 170),
    ("50 Bd · 450 Hz · météo DWD (HF)", 50.0, 450),
    ("50 Bd · 85 Hz · météo DWD (147,3 kHz)", 50.0, 85),
    ("50 Bd · 850 Hz", 50.0, 850),
    ("75 Bd · 850 Hz", 75.0, 850),
]

# Code Baudot ITA2 (poids faible = premier bit reçu). Inversion lettres / chiffres : 31 et 27.
LTRS, FIGS = 31, 27
LETTRES = ["", "E", "\n", "A", " ", "S", "I", "U", "\r", "D", "R", "J", "N", "F", "C", "K",
           "T", "Z", "L", "W", "H", "Y", "P", "Q", "O", "B", "G", None, "M", "X", "V", None]
# ITA2 ; les positions laissées libres par la norme (F, G, H) prennent les signes de l'usage américain.
CHIFFRES = ["", "3", "\n", "-", " ", "'", "8", "7", "\r", "", "4", "", ",", "!", ":", "(",
            "5", "+", ")", "2", "#", "6", "0", "1", "9", "?", "&", None, ".", "/", "=", None]


def passe_bas(coupure: float, taux: float, n: int) -> np.ndarray:
    """Sinus cardinal fenêtré (Hamming), gain 1."""
    k = np.arange(n) - (n - 1) / 2
    h = np.sinc(2 * coupure / taux * k) * np.hamming(n)
    return h / h.sum()


class FIRetat:
    """Filtre FIR appliqué bloc par bloc, qui garde la fin du bloc précédent (aucun raccord audible)."""

    def __init__(self, h: np.ndarray, complexe: bool = False) -> None:
        self.h = np.asarray(h)
        self.hist = np.zeros(len(h) - 1, complex if complexe else float)

    def traiter(self, x: np.ndarray) -> np.ndarray:
        z = np.concatenate((self.hist, x))
        self.hist = z[len(z) - (len(self.h) - 1):]
        return np.convolve(z, self.h, "valid")


class Baudot:
    """Codes de 5 bits → texte, avec l'état lettres / chiffres."""

    def __init__(self) -> None:
        self.chiffres = False
        self.usos = True             # retour aux lettres après une espace (« unshift on space »)

    def car(self, code: int) -> str:
        if code == LTRS:
            self.chiffres = False
            return ""
        if code == FIGS:
            self.chiffres = True
            return ""
        c = (CHIFFRES if self.chiffres else LETTRES)[code]
        if code == 4 and self.usos:
            self.chiffres = False
        return "" if c == "\r" else c


class DecodeurRTTY:
    """Audio (n'importe quel taux multiple de 8 kHz) → caractères. Sans Qt : testable seul."""

    def __init__(self, centre: float = 1500.0, bauds: float = 45.45, shift: float = 170.0) -> None:
        self.verrou = threading.Lock()
        self.centre = centre          # milieu des deux tonalités (Hz audio)
        self.bauds = bauds
        self.shift = shift
        self.mark_haut = True         # USB : mark = tonalité aiguë ; LSB : grave
        self.inverse = False
        self.usos = True
        self.seuil_db = 3.0           # en dessous de ce rapport signal/bruit, rien n'est affiché
        self.afc = True
        self.taux_entree = 0
        self.texte: list[str] = []    # caractères décodés (lus et vidés par l'interface)
        self.spectre: np.ndarray | None = None
        self.snr = None               # dB, signal sur bruit dans la bande des tonalités
        self.caracteres = 0
        self.erreurs = 0              # bits d'arrêt manqués
        self.alternance = False       # mark et space dominent tour à tour (vrai signal RTTY)
        self._spec_buf = np.zeros(N_FFT, np.float32)
        self._spec_n = 0
        self._dernier_afc = 0
        self._a_reconstruire = True

    # ------------------------------------------------------------- réglages (depuis l'interface)
    def regler(self, **reglages) -> None:
        with self.verrou:
            for cle, val in reglages.items():
                setattr(self, cle, val)
            self._a_reconstruire = True

    def _reconstruire(self) -> None:
        """(Re)prépare les filtres et l'état de décision après un changement de réglage."""
        self._a_reconstruire = False
        self.baudot = Baudot()
        self.baudot.usos = self.usos
        bit = TAUX / self.bauds
        h = np.hanning(int(round(bit)) + 2)[1:-1]
        h /= h.sum()
        self._fm, self._fs = FIRetat(h, True), FIRetat(h, True)
        self._phase_m = self._phase_s = 0.0
        self._reste_bit = 0
        self.spb = TAUX_BIT / self.bauds                     # échantillons par bit à 1 kHz
        self._env = [0.0, 0.0]                               # crête mark, space
        self._bruit = [0.0, 0.0]                             # plancher mark, space
        self._amorce = 0
        self._dom = [0.0, 0.0]                               # part du temps où mark / space domine
        self._n_dom = 0                                      # moyenne simple au départ, puis glissante
        self._bascules = 0.0                                 # passages mark ↔ space par échantillon
        self._cote = -1                                      # dernière tonalité dominante (0 mark, 1 space)
        self.alternance = False
        self._v = np.zeros(0)                                # décision (positive = mark)
        self._base = 0                                       # indice absolu de _v[0]
        self._pos = 1.0                                      # où reprendre la recherche du départ

    def frequences(self) -> tuple[float, float]:
        """(mark, space) en Hz audio."""
        haut = self.mark_haut != self.inverse
        d = self.shift / 2
        return (self.centre + d, self.centre - d) if haut else (self.centre - d, self.centre + d)

    # ------------------------------------------------------------- traitement
    def traiter(self, audio: np.ndarray, taux: int) -> np.ndarray:
        """Décode un bloc ; rend le même audio ramené à 8 kHz (pour la réception multicanal)."""
        with self.verrou:
            if taux != self.taux_entree:
                self.taux_entree = taux
                self._facteur = max(1, round(taux / TAUX))
                self._aa = FIRetat(passe_bas(3600, taux, 8 * self._facteur + 1)) if self._facteur > 1 else None
                self._reste = 0
            if self._a_reconstruire:
                self._reconstruire()
            x = np.asarray(audio, np.float64)
            if self._aa is not None:
                y = self._aa.traiter(x)
                f = self._facteur
                x = y[self._reste::f]
                self._reste = (self._reste - len(y)) % f
            if len(x):
                self._spectre(x)
                self._demoduler(x)
            return x

    def _spectre(self, x: np.ndarray) -> None:
        n = len(x)
        if n >= N_FFT:
            self._spec_buf[:] = x[-N_FFT:]
        else:
            self._spec_buf = np.roll(self._spec_buf, -n)
            self._spec_buf[-n:] = x
        self._spec_n += n
        if self._spec_n >= TAUX // 4:                        # 4 spectres par seconde
            self._spec_n = 0
            p = np.abs(np.fft.rfft(self._spec_buf * np.hanning(N_FFT))) ** 2
            p = 10 * np.log10(p + 1e-12)
            self.spectre = p if self.spectre is None or len(self.spectre) != len(p) else 0.6 * self.spectre + 0.4 * p
            self._mesurer_snr()
            self._dernier_afc += 1
            if self.afc and self._dernier_afc >= 4 and self.snr is not None and self.snr > self.seuil_db + 4:
                self._dernier_afc = 0
                f = self.chercher(self.centre, max(15.0, 0.15 * self.shift))
                if f is not None:
                    self.centre += 0.5 * (f - self.centre)

    def _mesurer_snr(self) -> None:
        """S/B des tonalités : puissance dans la bande des deux filtres (± ¾ de la vitesse autour de chaque
        tonalité) comparée au bruit qu'on y trouverait, estimé par la médiane du spectre (≈ 0 dB sur du bruit seul)."""
        hz = TAUX / N_FFT
        lin = 10 ** (self.spectre / 10)
        bruit = np.median(lin[int(F_MIN / hz):int(F_MAX / hz)]) / np.log(2)     # médiane → moyenne (loi exponentielle)
        demi = max(1, int(round(0.75 * self.bauds / hz)))
        sig = 0.0
        for f in self.frequences():
            k = int(round(f / hz))
            sig += lin[max(0, k - demi):k + demi + 1].sum()
        n = 2 * (2 * demi + 1)
        self.snr = float(10 * np.log10(max(sig / (n * bruit) - 1, 0.1)))

    def chercher_tous(self, n: int = MAX_CANAUX) -> list[float]:
        """Milieux (Hz) des paires de tonalités écartées du shift qui dépassent nettement le bruit,
        de la plus forte à la plus faible, séparées d'au moins max(vitesse, shift / 2)."""
        if self.spectre is None:
            return []
        hz = TAUX / N_FFT
        lin = 10 ** (self.spectre / 10)
        lisse = np.convolve(lin, np.ones(9) / 9, "same")
        d = int(round(self.shift / 2 / hz))
        lo, hi = int(F_MIN / hz) + d, int(F_MAX / hz) - d
        if hi <= lo + 2:
            return []
        k = np.arange(lo, hi)
        score = np.minimum(lisse[k - d], lisse[k + d])
        bruit = np.median(lisse[int(F_MIN / hz):int(F_MAX / hz)])
        pics = [i for i in range(1, len(k) - 1)
                if score[i] >= 4 * bruit and score[i] >= score[i - 1] and score[i] > score[i + 1]]
        pics.sort(key=lambda i: -score[i])
        ecart = max(self.bauds, self.shift / 2)
        trouves: list[float] = []
        for i in pics:
            f = self._affiner(lin, int(k[i]), d, bruit)
            if all(abs(f - g) >= ecart for g in trouves):
                trouves.append(f)
                if len(trouves) == n:
                    break
        return trouves

    def _affiner(self, lin: np.ndarray, k: int, d: int, bruit: float) -> float:
        """Barycentre de chaque tonalité (± ½ vitesse), au-dessus du bruit → milieu de la paire (Hz)."""
        hz = TAUX / N_FFT
        demi = max(2, int(round(0.5 * self.bauds / hz)))
        milieux = []
        for c in (k - d, k + d):
            j = np.arange(c - demi, c + demi + 1)
            p = np.maximum(lin[j] - bruit / np.log(2), 0)
            milieux.append(float((j * p).sum() / p.sum()) if p.sum() > 0 else float(c))
        return 0.5 * (milieux[0] + milieux[1]) * hz

    def chercher(self, autour: float | None = None, ecart: float = 0.0) -> float | None:
        """Milieu de la paire de tonalités écartées du shift la plus forte du spectre (Hz),
        dans toute la plage, ou à ±ecart de `autour`. None si rien ne dépasse nettement le bruit."""
        if self.spectre is None:
            return None
        hz = TAUX / N_FFT
        lin = 10 ** (self.spectre / 10)
        lisse = np.convolve(lin, np.ones(9) / 9, "same")                 # ±4 Hz
        d = int(round(self.shift / 2 / hz))
        lo = int(F_MIN / hz) + d
        hi = int(F_MAX / hz) - d
        if autour is not None:
            c = int(round(autour / hz))
            e = int(round(ecart / hz))
            lo, hi = max(lo, c - e), min(hi, c + e)
        if hi <= lo:
            return None
        k = np.arange(lo, hi)
        score = np.minimum(lisse[k - d], lisse[k + d])
        i = int(np.argmax(score))
        bruit = np.median(lisse[int(F_MIN / hz):int(F_MAX / hz)])
        if score[i] < 4 * bruit:                                         # 6 dB
            return None
        return self._affiner(lin, int(k[i]), d, bruit)

    def _demoduler(self, x: np.ndarray) -> None:
        f_m, f_s = self.frequences()
        n = np.arange(len(x))
        w_m, w_s = 2 * np.pi * f_m / TAUX, 2 * np.pi * f_s / TAUX
        m = self._fm.traiter(x * np.exp(-1j * (self._phase_m + w_m * n)))
        s = self._fs.traiter(x * np.exp(-1j * (self._phase_s + w_s * n)))
        self._phase_m = (self._phase_m + w_m * len(x)) % (2 * np.pi)
        self._phase_s = (self._phase_s + w_s * len(x)) % (2 * np.pi)
        r = self._reste_bit
        am, as_ = np.abs(m[r::DECIM_BIT]), np.abs(s[r::DECIM_BIT])
        self._reste_bit = (r - len(x)) % DECIM_BIT
        self._decider(am, as_)
        self._synchroniser()

    def _decider(self, am: np.ndarray, as_: np.ndarray) -> None:
        """ATC « optimale » : crête et plancher suivis pour chaque tonalité, décision pondérée."""
        spb = self.spb
        att, desc, plancher = spb / 4, spb * 16, spb * 48
        env, bruit, dom = self._env, self._bruit, self._dom
        v = np.empty(len(am))
        for i in range(len(am)):
            self._n_dom = min(self._n_dom + 1, ALT_TAU)
            m_dom, s_dom = am[i] > ALT_RAPPORT * as_[i], as_[i] > ALT_RAPPORT * am[i]
            dom[0] += (m_dom - dom[0]) / self._n_dom
            dom[1] += (s_dom - dom[1]) / self._n_dom
            cote = 0 if m_dom else 1 if s_dom else -1
            bascule = cote >= 0 and self._cote >= 0 and cote != self._cote
            self._bascules += (bascule - self._bascules) / self._n_dom
            if cote >= 0:
                self._cote = cote
            for j, a in ((0, am[i]), (1, as_[i])):
                if self._amorce == 0:
                    env[j] = bruit[j] = a
                env[j] += (a - env[j]) / (att if a > env[j] else desc)
                bruit[j] += (a - bruit[j]) / (att if a < bruit[j] else plancher)
            self._amorce = 1
            mc = min(max(am[i], bruit[0]), env[0]) - bruit[0]
            sc = min(max(as_[i], bruit[1]), env[1]) - bruit[1]
            em, es = env[0] - bruit[0], env[1] - bruit[1]
            v[i] = mc * em - sc * es - 0.25 * (em * em - es * es)
        self._v = np.concatenate((self._v, v))
        self.alternance = (self._n_dom >= ALT_TAU * 0.3 and dom[0] + dom[1] > ALT_TOTAL and min(dom) > ALT_CHACUNE
                           and self._bascules * TAUX_BIT >= ALT_BASCULES)

    def _moyenne(self, centre: float) -> float:
        """Décision moyennée sur la moitié centrale du bit (indice absolu)."""
        a = int(round(centre - self.spb / 4)) - self._base
        b = int(round(centre + self.spb / 4)) - self._base + 1
        return float(np.mean(self._v[max(a, 0):b]))

    def _synchroniser(self) -> None:
        """Cherche le front mark → space du bit de départ, puis lit le caractère au milieu de ses bits."""
        spb = self.spb
        v = self._v
        fin = self._base + len(v)
        while True:
            i0 = max(int(np.ceil(self._pos)), self._base + 1)
            if i0 >= fin:
                break
            rel = v[i0 - self._base - 1:]
            fronts = np.nonzero((rel[:-1] > 0) & (rel[1:] <= 0))[0]
            if not len(fronts):
                self._pos = fin - 1
                break
            i = i0 + int(fronts[0])                          # v[i-1] > 0 >= v[i]
            a, b = v[i - 1 - self._base], v[i - self._base]
            t0 = i - 1 + a / (a - b) if a != b else float(i)   # instant du passage par zéro
            if t0 + 6.75 * spb + 1 >= fin:                   # caractère pas encore entier
                self._pos = i
                break
            if self._moyenne(t0 + 0.5 * spb) >= 0:           # faux départ (parasite)
                self._pos = i + 1
                continue
            bits = [self._moyenne(t0 + (k + 0.5) * spb) > 0 for k in range(1, 6)]
            if self._moyenne(t0 + 6.5 * spb) <= 0:           # bit d'arrêt manqué : on se recale
                self.erreurs += 1
                self._pos = i + 1
                continue
            code = sum(1 << k for k, b in enumerate(bits) if b)
            if self.alternance and self.snr is not None and self.snr >= self.seuil_db:
                c = self.baudot.car(code)
                if c:
                    self.texte.append(c)
                    self.caracteres += 1
            self._pos = t0 + 6.5 * spb
        garde = int(self._pos - 2 * spb) - self._base        # on oublie ce qui est déjà lu
        if garde > 0:
            self._v = self._v[garde:]
            self._base += garde

    def lire_texte(self) -> str:
        with self.verrou:
            t = "".join(self.texte)
            self.texte.clear()
            return t


class Canal:
    """Une ligne de la réception multicanal : un décodeur calé sur une paire de tonalités."""

    def __init__(self, centre: float, modele: DecodeurRTTY) -> None:
        self.decodeur = DecodeurRTTY(centre, modele.bauds, modele.shift)
        for cle in ("mark_haut", "inverse", "usos", "seuil_db"):
            setattr(self.decodeur, cle, getattr(modele, cle))
        self.texte = ""
        self.muet = 0.0               # secondes sans alternance
        self.age = 0.0
        self.vu = False               # alternance et vrais caractères vus : la ligne s'affiche

    @property
    def centre(self) -> float:
        return self.decodeur.centre

    @property
    def actif(self) -> bool:
        d = self.decodeur
        return d.alternance and d.snr is not None and d.snr >= d.seuil_db


class Multicanal:
    """Jusqu'à MAX_CANAUX émissions RTTY décodées en même temps (audio à 8 kHz). Sans Qt."""

    def __init__(self, principal: DecodeurRTTY) -> None:
        self.principal = principal    # donne le spectre et les réglages
        self.verrou = threading.Lock()
        self.canaux: list[Canal] = []
        self._n = 0
        self._reglages = None

    def _cle(self) -> tuple:
        p = self.principal
        return (p.bauds, p.shift, p.mark_haut, p.inverse, p.usos, p.seuil_db)

    def vider(self) -> None:
        with self.verrou:
            self.canaux.clear()

    def traiter(self, x: np.ndarray) -> None:
        if not len(x):
            return
        with self.verrou:
            cle = self._cle()
            if cle != self._reglages:
                if self._reglages is not None and cle[:2] != self._reglages[:2]:
                    self.canaux.clear()               # autre vitesse ou autre shift : on recommence
                else:
                    for c in self.canaux:
                        c.decodeur.regler(mark_haut=cle[2], inverse=cle[3], usos=cle[4], seuil_db=cle[5])
                self._reglages = cle
            duree = len(x) / TAUX
            for c in self.canaux:
                c.decodeur.traiter(x, TAUX)
                c.texte = (c.texte + c.decodeur.lire_texte())[-400:]
                c.muet = 0.0 if c.decodeur.alternance else c.muet + duree
                c.age += duree
                d = c.decodeur
                c.vu = c.vu or (d.alternance and d.caracteres >= 4 and d.caracteres > d.erreurs)
            self._n += len(x)
            if self._n >= TAUX:                       # une recherche par seconde
                self._n = 0
                self._balayer()

    def _balayer(self) -> None:
        p = self.principal
        ecart = max(p.bauds, p.shift / 2)
        garde: list[Canal] = []
        for c in sorted(self.canaux, key=lambda c: (not c.vu, -len(c.texte), c.muet)):   # doublons après AFC
            essai_rate = not c.vu and c.age > ESSAI_CANAL
            if not essai_rate and c.muet < OUBLI_CANAL and all(abs(c.centre - g.centre) >= ecart for g in garde):
                garde.append(c)
        self.canaux = sorted(garde, key=lambda c: c.centre)
        with p.verrou:
            paires = p.chercher_tous()
        for f in paires:
            if len(self.canaux) >= 2 * MAX_CANAUX:   # lignes affichées + paires à l'essai
                break
            if all(abs(f - c.centre) >= ecart for c in self.canaux):
                self.canaux.append(Canal(f, p))
        self.canaux.sort(key=lambda c: c.centre)

    def lignes(self) -> list[tuple[float, bool, str]]:
        """(centre Hz, actif, texte) de chaque ligne, de la plus grave à la plus aiguë."""
        with self.verrou:
            return [(c.centre, c.actif, c.texte) for c in self.canaux if c.vu][:MAX_CANAUX]


# ======================================================================= module
try:
    from PySide6.QtCore import QPointF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QPolygonF, QTextCursor
    from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QHBoxLayout,
                                   QHeaderView, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QSpinBox,
                                   QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

    from sdrmod.modules import Module
except ImportError:                                          # décodeur seul (essais sans Qt)
    QWidget = object
    Module = object


class VueTonalites(QWidget):
    """Spectre de l'audio (200 à 3 400 Hz) avec les deux tonalités attendues ; un clic y place le milieu."""

    def __init__(self, decodeur: DecodeurRTTY, sur_clic) -> None:
        super().__init__()
        self.decodeur = decodeur
        self.reperes: list[tuple[float, bool]] = []     # lignes du multicanal : (centre, actif)
        self.sur_clic = sur_clic
        self.setMinimumHeight(70)
        self.setMaximumHeight(90)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip("Spectre de l'audio : cliquez entre les deux tonalités (ou sur « Accorder »)")
        self.setCursor(Qt.CursorShape.CrossCursor)

    def _x(self, f: float) -> float:
        return (f - F_MIN) / (F_MAX - F_MIN) * self.width()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(8, 14, 24))
        h = self.height()
        d = self.decodeur
        sp = d.spectre
        if sp is not None:
            hz = TAUX / N_FFT
            a, b = int(F_MIN / hz), int(F_MAX / hz)
            seg = sp[a:b]
            n = max(1, len(seg) // max(1, self.width()))
            seg = seg[: len(seg) // n * n].reshape(-1, n).max(axis=1)
            bas = float(np.percentile(seg, 20)) - 3
            haut = max(bas + 25, float(seg.max()) + 3)
            pts = [QPointF(self.width() * k / (len(seg) - 1), h - (v - bas) / (haut - bas) * (h - 4))
                   for k, v in enumerate(seg)]
            p.setPen(QPen(QColor(0, 229, 255), 1))
            p.drawPolyline(QPolygonF(pts))
        for f, actif in self.reperes:
            x = self._x(f)
            p.setPen(QPen(QColor(255, 210, 80) if actif else QColor(120, 130, 150), 2))
            p.drawLine(QPointF(x, h - 8), QPointF(x, h))
        f_m, f_s = d.frequences()
        for f, coul, nom in ((f_m, QColor(255, 122, 26), "M"), (f_s, QColor(57, 255, 159), "S")):
            x = self._x(f)
            p.setPen(QPen(coul, 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x, 0), QPointF(x, h))
            p.drawText(QPointF(x + 3, 12), nom)
        p.end()

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self.width():
            self.sur_clic(F_MIN + ev.position().x() / self.width() * (F_MAX - F_MIN))


class DecodeurRTTYModule(Module):
    mode_conseille = "USB"     # pris à l'ouverture si le récepteur est dans un mode numérique (comme SDR Web)
    nom = "Décodeur RTTY"
    description = ("Télétype RTTY (Baudot) décodé depuis l'audio USB ou LSB : 45,45 Bd / 170 Hz des radioamateurs, "
                   "50 Bd / 450 Hz du DWD… Réception multicanal (jusqu'à 12 émissions à la fois, une ligne chacune), "
                   "accord automatique, AFC, ATC contre l'évanouissement, texte seulement si mark et space alternent.")

    def demarrer(self) -> None:
        self.decodeur = DecodeurRTTY()
        self.decodeur.mark_haut = self.ctx.mode() != "LSB"
        self.multi = Multicanal(self.decodeur)
        self.multi_actif = True
        self.mode = self.ctx.mode()
        self.journal = None
        self._file: queue.Queue = queue.Queue(maxsize=64)
        self.perdus = 0
        self.silence = False
        self._actif = True
        self._fil = threading.Thread(target=self._boucle, name="decodeur-rtty", daemon=True)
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
        self.mode = mode
        haut = mode != "LSB"
        if haut != self.decodeur.mark_haut:
            self.decodeur.regler(mark_haut=haut)

    # ------------------------------------------------------------- fil de décodage
    def _boucle(self) -> None:
        while self._actif:
            try:
                tache = self._file.get(timeout=0.5)
            except queue.Empty:
                continue
            if tache is None:
                break
            audio, taux = tache
            self.silence = not np.any(audio)
            x = self.decodeur.traiter(audio, taux)
            if self.multi_actif:
                self.multi.traiter(x)

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        d = self.decodeur
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)

        ligne = QHBoxLayout()
        self.c_reglage = QComboBox()
        for nom, _b, _s in REGLAGES:
            self.c_reglage.addItem(nom.replace(".", ","))
        self.c_reglage.addItem("Personnalisé")
        self.c_reglage.setToolTip("Vitesse et écart des tonalités de l'émission")
        self.c_reglage.currentIndexChanged.connect(self._choisir_reglage)
        ligne.addWidget(self.c_reglage, 1)
        self.b_accorder = QPushButton("Accorder")
        self.b_accorder.setToolTip("Cherche dans le spectre la paire de tonalités la plus forte")
        self.b_accorder.clicked.connect(self.accorder)
        ligne.addWidget(self.b_accorder)
        lay.addLayout(ligne)

        ligne = QHBoxLayout()
        self.s_bauds = QDoubleSpinBox()
        self.s_bauds.setRange(20, 300)
        self.s_bauds.setDecimals(2)
        self.s_bauds.setSuffix(" Bd")
        self.s_bauds.setValue(d.bauds)
        self.s_shift = QSpinBox()
        self.s_shift.setRange(50, 1200)
        self.s_shift.setSuffix(" Hz")
        self.s_shift.setValue(int(d.shift))
        self.s_shift.setToolTip("Shift : écart entre mark et space")
        self.s_centre = QSpinBox()
        self.s_centre.setRange(int(F_MIN), int(F_MAX))
        self.s_centre.setSuffix(" Hz")
        self.s_centre.setValue(int(d.centre))
        self.s_centre.setToolTip("Milieu des deux tonalités dans l'audio")
        self.s_bauds.editingFinished.connect(self._reglages_manuels)
        self.s_shift.editingFinished.connect(self._reglages_manuels)
        self.s_centre.editingFinished.connect(lambda: d.regler(centre=float(self.s_centre.value())))
        for t, s in (("Vitesse", self.s_bauds), ("Shift", self.s_shift), ("Centre", self.s_centre)):
            ligne.addWidget(QLabel(t))
            ligne.addWidget(s)
        lay.addLayout(ligne)

        self.vue = VueTonalites(d, self._clic_spectre)
        lay.addWidget(self.vue)

        ligne = QHBoxLayout()
        self.c_multi = QCheckBox("Réception multicanal")
        self.c_multi.setChecked(self.multi_actif)
        self.c_multi.setToolTip(f"Décode jusqu'à {MAX_CANAUX} émissions RTTY à la fois entre "
                                f"{F_MIN:.0f} et {F_MAX:.0f} Hz, une ligne chacune ; "
                                "un clic sur une ligne y cale le décodeur principal")
        self.c_multi.toggled.connect(self._basculer_multi)
        self.l_multi = QLabel("")
        self.l_multi.setStyleSheet("color: gray")
        ligne.addWidget(self.c_multi)
        ligne.addStretch(1)
        ligne.addWidget(self.l_multi)
        lay.addLayout(ligne)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Centre (Hz)", "État", "Texte reçu · cliquer pour suivre"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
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
        self.zone.setPlaceholderText("USB ou LSB, squelch ouvert : calez-vous sur une émission RTTY puis « Accorder »…")
        self.zone.setMinimumHeight(5 * self.zone.fontMetrics().lineSpacing())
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
        self.c_inverse = QCheckBox("Inverser")
        self.c_inverse.setToolTip("Échange mark et space (émission en polarité inverse, ou mauvaise bande latérale)")
        self.c_inverse.toggled.connect(lambda v: d.regler(inverse=v))
        self.c_afc = QCheckBox("AFC")
        self.c_afc.setChecked(d.afc)
        self.c_afc.setToolTip("Suit une lente dérive de fréquence de l'émetteur ou de la clé")
        self.c_afc.toggled.connect(lambda v: setattr(d, "afc", v))
        self.c_usos = QCheckBox("Lettres après espace")
        self.c_usos.setChecked(d.usos)
        self.c_usos.setToolTip("Revient aux lettres après chaque espace (« unshift on space »), "
                               "l'usage le plus courant ; décocher pour de longues suites de chiffres")
        self.c_usos.toggled.connect(lambda v: d.regler(usos=v))
        self.s_seuil = QSpinBox()
        self.s_seuil.setRange(0, 30)
        self.s_seuil.setValue(int(d.seuil_db))
        self.s_seuil.setPrefix("seuil ")
        self.s_seuil.setSuffix(" dB")
        self.s_seuil.setToolTip("Rapport signal/bruit des tonalités en dessous duquel rien n'est affiché "
                                "(évite les caractères au hasard sur le bruit) ; 0 = tout afficher")
        self.s_seuil.valueChanged.connect(lambda v: setattr(d, "seuil_db", float(v)))
        for b in (self.c_inverse, self.c_afc, self.c_usos):
            ligne.addWidget(b)
        ligne.addStretch(1)
        ligne.addWidget(self.s_seuil)
        lay.addLayout(ligne)

        ligne = QHBoxLayout()
        b_usb, b_lsb = QPushButton("USB"), QPushButton("LSB")
        b_usb.setToolTip("Passe le VFO en USB")
        b_lsb.setToolTip("Passe le VFO en LSB (radioamateurs)")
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

        aide = QLabel("Ondes courtes : clé qui reçoit la HF ou convertisseur · fréquences : survolez ce texte")
        aide.setToolTip("Clé qui reçoit la HF (échantillonnage direct, RTL-SDR Blog V4) ou convertisseur.\n"
                        "Radioamateurs : vers 14,080–14,100 MHz et 7,040 MHz, surtout pendant les concours (LSB).\n"
                        "Météo DWD (programme de 2023, à vérifier sur dwd.de) : 11 039 et 14 467,3 kHz "
                        "en 50 Bd / 450 Hz, 147,3 kHz en 50 Bd / 85 Hz.")
        aide.setWordWrap(True)
        aide.setStyleSheet("color: gray")
        lay.addWidget(aide)

        self.minuterie = QTimer(w, interval=200, timeout=self._rafraichir)
        self.minuterie.start()
        return w

    def _choisir_reglage(self, i: int) -> None:
        if i < len(REGLAGES):
            _nom, b, s = REGLAGES[i]
            self.s_bauds.setValue(b)
            self.s_shift.setValue(s)
            self.decodeur.regler(bauds=float(b), shift=float(s))

    def _reglages_manuels(self) -> None:
        b, s = self.s_bauds.value(), self.s_shift.value()
        if (b, s) != (self.decodeur.bauds, self.decodeur.shift):
            self.decodeur.regler(bauds=float(b), shift=float(s))
            connu = [k for k, (_n, rb, rs) in enumerate(REGLAGES) if abs(rb - b) < 0.01 and rs == s]
            self.c_reglage.blockSignals(True)
            self.c_reglage.setCurrentIndex(connu[0] if connu else len(REGLAGES))
            self.c_reglage.blockSignals(False)

    def _basculer_multi(self, actif: bool) -> None:
        self.multi_actif = actif
        if not actif:
            self.multi.vider()
        self.table.setVisible(actif)

    def _suivre_ligne(self, rangee: int, _colonne: int) -> None:
        item = self.table.item(rangee, 0)
        if item is not None:
            self.decodeur.regler(centre=float(item.data(Qt.ItemDataRole.UserRole)))

    def _remplir_table(self) -> None:
        lignes = self.multi.lignes() if self.multi_actif else []
        self.vue.reperes = [(f, a) for f, a, _t in lignes]
        if not self.multi_actif:
            self.l_multi.setText("")
            return
        actifs = sum(a for _f, a, _t in lignes)
        self.l_multi.setText(f"{actifs} en réception · {len(lignes)}/{MAX_CANAUX} lignes")
        suivi = self.decodeur.centre
        largeur = max(20, self.table.columnWidth(2) // max(1, self.table.fontMetrics().horizontalAdvance("M")))
        self.table.setRowCount(len(lignes))
        for r, (f, actif, texte) in enumerate(lignes):
            valeurs = (f"{f:7.1f}", "● RX" if actif else "○ —",
                       texte.replace("\n", " ")[-largeur:])
            for c, v in enumerate(valeurs):
                item = self.table.item(r, c)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(r, c, item)
                if item.text() != v:
                    item.setText(v)
                item.setForeground(QColor(255, 210, 80) if actif else QColor(150, 160, 175))
            self.table.item(r, 0).setData(Qt.ItemDataRole.UserRole, f)
            suivie = abs(f - suivi) < max(10.0, self.decodeur.bauds / 2)
            for c in range(3):
                self.table.item(r, c).setBackground(QColor(60, 45, 20) if suivie else QColor(0, 0, 0, 0))

    def _clic_spectre(self, f: float) -> None:
        # un clic près d'une tonalité : on cherche la paire la plus proche, sinon on prend le clic tel quel
        trouve = self.decodeur.chercher(f, max(40.0, 0.6 * self.decodeur.shift))
        self.decodeur.regler(centre=trouve if trouve is not None else f)

    def accorder(self) -> None:
        f = self.decodeur.chercher()
        if f is None:
            self.etat.setText("Aucune paire de tonalités au bon écart : vérifiez le shift, le mode et la fréquence")
            return
        self.decodeur.regler(centre=f)

    def _rafraichir(self) -> None:
        d = self.decodeur
        morceau = d.lire_texte()
        if morceau:
            self.ctx.bus.publier("decodage", self.nom, {"morceau": morceau})
            self.zone.moveCursor(QTextCursor.MoveOperation.End)
            self.zone.insertPlainText(morceau)
            self.zone.moveCursor(QTextCursor.MoveOperation.End)
            if self.journal:
                self.journal.write(morceau)
                self.journal.flush()
        if not self.s_centre.hasFocus():
            self.s_centre.setValue(int(round(d.centre)))
        self._remplir_table()
        self.vue.update()
        if self.mode not in ("USB", "LSB"):
            self.etat.setText(f"Mode {self.mode} : passez en USB ou LSB pour décoder")
        elif self.silence:
            self.etat.setText("Squelch fermé : ouvrez-le pour décoder")
        elif d.snr is None:
            self.etat.setText("En attente de l'audio…")
        else:
            f_m, f_s = d.frequences()
            perdus = f" · {self.perdus} blocs perdus" if self.perdus else ""
            calme = ("" if d.snr >= d.seuil_db else " · sous le seuil") + ("" if d.alternance else " · pas d'alternance")
            self.etat.setText(f"Mark {f_m:.0f} Hz · space {f_s:.0f} Hz · S/B {d.snr:.0f} dB{calme} · "
                              f"{d.caracteres} car. · {d.erreurs} err. d'arrêt{perdus}")

    def _basculer_journal(self, actif: bool) -> None:
        if actif:
            nom = time.strftime("rtty_%Y%m%d.txt")
            self.journal = open(self.ctx.dossier_donnees("decodeur_rtty") / nom, "a", encoding="utf-8")
            self.journal.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')} {self.ctx.frequence() / 1e6:.4f} MHz "
                               f"{self.mode} {self.decodeur.bauds:g} Bd {self.decodeur.shift:g} Hz]\n")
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
