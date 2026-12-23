# SPDX-License-Identifier: MIT
"""Décodeur SSTV (télévision à balayage lent) pour SDR Modulaire.

Décode les images reçues dans l'audio du récepteur : ISS sur 145,800 MHz en NFM (PD120),
ondes courtes en USB (14,230 / 21,340 / 28,680 MHz) ou en LSB (7,165 / 3,735 MHz). Une liste de
fréquences préréglées accorde le récepteur dans le bon mode ; l'icône de la barre de titre montre l'image en grand. Le mode est reconnu par son code VIS ;
on peut aussi forcer un mode et démarrer à la main si l'en-tête a été manqué.

Modes : Martin M1, M2 ; Scottie S1, S2, DX ; Robot 36, 72 ; PD50, PD90, PD120, PD160, PD180, PD240, PD290.

Principe (décodeur repris d'une autre application du même auteur) : la fréquence instantanée est tirée de l'audio
(1 500 Hz = noir, 2 300 Hz = blanc, 1 200 Hz = synchro) et chaque ligne se recale sur son top de
synchro, ce qui évite l'image penchée. L'en-tête VIS est reconnu jusqu'à ± 350 Hz d'écart d'accord ;
sans en-tête, quatre tops de ligne réguliers suffisent à reprendre une image en cours. Un filtre réglé
sur le bruit mesuré lisse le grain en gardant les contours. Images en PNG dans
~/.config/sdr-modulaire/donnees/sstv/ ou un dossier au choix, montrées dans une galerie.

Module à télécharger : placez ce fichier dans ~/.config/sdr-modulaire/modules/.
Aucune dépendance en plus de SDR Modulaire.
"""

import json
import os
import re
import threading
import time
from pathlib import Path
from queue import Empty, Full, Queue

import numpy as np

from sdrmod.modules import Module

# Fréquences préréglées : (fréquence en Hz, mode du récepteur, libellé).
FREQUENCES = [
    (145_800_000, "NFM", "ISS (ARISS), PD120"),
    (144_500_000, "NFM", "2 m, appel SSTV (IARU Région 1)"),
    (50_510_000, "USB", "6 m"),
    (28_680_000, "USB", "10 m"),
    (21_340_000, "USB", "15 m"),
    (14_230_000, "USB", "20 m, la plus active"),
    (14_233_000, "USB", "20 m"),
    (7_165_000, "LSB", "40 m"),
    (7_171_000, "LSB", "40 m"),
    (3_735_000, "LSB", "80 m"),
]


def libelle_frequence(f: int, mode: str, nom: str) -> str:
    return f"{f / 1e6:.3f} MHz {mode} · {nom}".replace(".", ",", 1)


# ----------------------------------------------------------------------------- filtre de bruit
# Deux filtres de Wiener locaux, réglés sur le bruit mesuré : le long de chaque ligne (bruit lu sur les tops de
# synchro) puis sur l'image, avec les huit pixels voisins. Une image propre ressort presque inchangée.
VOISINS = 7                     # pixels moyennés le long de la ligne
MEMOIRE = 48                    # lignes servant à mesurer le bruit de l'image
BRUIT_MINI = 1.5                # en dessous (sur 255), l'image n'est pas touchée
BRUIT_CLICS = 30.0              # au-dessus, les pixels aberrants sont remplacés


def bruit_du_top(freq, longueur):
    """Variance (Hz²) de la fréquence moyenne sur `longueur` points.

    `freq` : le milieu d'un top de synchro, où l'émetteur tient 1200 Hz.
    Renvoie None si le top est trop court pour une mesure."""
    pas = max(1, int(round(longueur)))
    n = len(freq) // pas
    if n < 3:
        return None
    moyennes = np.asarray(freq[:n * pas], float).reshape(n, pas).mean(axis=1)
    return float(moyennes.var(ddof=1)) * (pas / longueur) ** 2


def filtrer_ligne(hz, variance):
    """Lisse un balayage (Hz par pixel) selon la variance du bruit d'un pixel."""
    if not variance or len(hz) < VOISINS:
        return hz
    fenetres = np.lib.stride_tricks.sliding_window_view(
        np.pad(np.asarray(hz, float), VOISINS // 2, mode="edge"), VOISINS)
    moyenne = fenetres.mean(axis=1)
    totale = fenetres.var(axis=1)
    gain = np.maximum(totale - variance, 0) / np.maximum(totale, 1e-9)
    return moyenne + gain * (hz - moyenne)


def bruit_image(rgb):
    """Écart type du bruit de chaque couleur, sur 255 (0 si trop peu de lignes).

    La différence seconde dans les deux sens efface les aplats, les dégradés
    et les bords droits ; la médiane ignore les détails qui restent."""
    if len(rgb) < 8:
        return np.zeros(3)
    x = rgb.astype(np.float32)
    d = x[:, :-2] - 2 * x[:, 1:-1] + x[:, 2:]
    d = d[:-2] - 2 * d[1:-1] + d[2:]
    return 1.4826 * np.median(np.abs(d).reshape(-1, 3), axis=0) / 6


def filtrer_image(rgb, debut, fin, bruit):
    """Lignes `debut` à `fin` (exclue) de `rgb`, filtrées ; `rgb` reste intacte."""
    if np.max(bruit) < BRUIT_MINI:
        return rgb[debut:fin].copy()
    haut, bas = max(0, debut - 2), min(len(rgb), fin + 2)
    x = np.pad(rgb[haut:bas].astype(np.float32), ((1, 1), (1, 1), (0, 0)), mode="edge")
    if np.max(bruit) >= BRUIT_CLICS:
        v = np.lib.stride_tricks.sliding_window_view(x, (3, 3), axis=(0, 1))
        mediane = np.median(v, axis=(-2, -1))
        centre = x[1:-1, 1:-1]
        clic = (np.abs(centre - mediane) > 2.5 * bruit) & (bruit >= BRUIT_CLICS)
        x = np.pad(np.where(clic, mediane, centre), ((1, 1), (1, 1), (0, 0)), mode="edge")

    def moyenne9(a):
        a = a[:-2] + a[1:-1] + a[2:]
        return (a[:, :-2] + a[:, 1:-1] + a[:, 2:]) / 9

    moyenne = moyenne9(x)
    totale = np.maximum(moyenne9(x * x) - moyenne ** 2, 0)
    # deux fois le bruit mesuré : celui de la FM n'est pas blanc
    gain = np.maximum(totale - 2 * bruit ** 2, 0) / np.maximum(totale, 1e-6)
    y = np.clip(moyenne + gain * (x[1:-1, 1:-1] - moyenne), 0, 255)
    y = np.where(bruit < BRUIT_MINI, x[1:-1, 1:-1], y)
    return np.rint(y).astype(np.uint8)[debut - haut:fin - haut]


# ----------------------------------------------------------------------------- décodeur
SYNC_HZ, BLACK_HZ, WHITE_HZ, LEADER_HZ = 1200.0, 1500.0, 2300.0, 1900.0
CENTER_HZ = 1700.0              # milieu de la bande utile (1100 à 2300 Hz)
WORK_RATE = 12000               # fréquence de travail du décodeur (Hz)
MS = WORK_RATE // 1000          # échantillons par milliseconde
VIS_MAX_DETUNE = 150            # écart d'accord audio accepté par voie, en Hz
# Voies d'écoute de l'en-tête, décalées en Hz : ensemble elles acceptent
# ± 350 Hz, chacune avec un filtre étroit (un seul filtre large laisserait
# entrer plus de bruit). La voie retenue sert ensuite à décoder l'image.
VOIES = (0, -200, 200)


def lowpass(cutoff, rate, taps):
    """Filtre passe-bas RIF (sinus cardinal fenêtré), gain 1."""
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff / rate * n) * np.hamming(taps)
    return h / h.sum()


class Mode:
    def __init__(self, name, vis, width, height, segments, family,
                 rows_per_period=1, first_sync=0.0):
        self.name = name
        self.vis = vis
        self.width = width
        self.height = height
        self.segments = segments    # [(type, durée en ms)]
        self.family = family        # rgb, robot36, robot72, pd
        self.rows_per_period = rows_per_period
        self.first_sync = first_sync  # top de synchro avant la 1re ligne (Scottie)
        self.period = sum(d for _, d in segments)
        self.periods = height // rows_per_period
        offset = 0.0
        self.sync_offset = None
        self.sync_length = 0.0
        for kind, duration in segments:
            if kind == "sync":
                self.sync_offset, self.sync_length = offset, duration
                break
            offset += duration

    @property
    def duration(self):
        """Durée de l'image, en-tête VIS compris (s)."""
        return 0.91 + (self.first_sync + self.period * self.periods) / 1000


def _martin(name, vis, scan):
    return Mode(name, vis, 320, 256,
                [("sync", 4.862), ("porch", 0.572), ("G", scan), ("sep", 0.572),
                 ("B", scan), ("sep", 0.572), ("R", scan), ("sep", 0.572)], "rgb")


def _scottie(name, vis, scan):
    return Mode(name, vis, 320, 256,
                [("sep", 1.5), ("G", scan), ("sep", 1.5), ("B", scan),
                 ("sync", 9.0), ("porch", 1.5), ("R", scan)], "rgb", first_sync=9.0)


def _pd(name, vis, width, height, scan):
    return Mode(name, vis, width, height,
                [("sync", 20.0), ("porch", 2.08), ("Y0", scan), ("V", scan),
                 ("U", scan), ("Y1", scan)], "pd", rows_per_period=2)


MODES = [
    _martin("Martin M1", 44, 146.432),
    _martin("Martin M2", 40, 73.216),
    _scottie("Scottie S1", 60, 138.24),
    _scottie("Scottie S2", 56, 88.064),
    _scottie("Scottie DX", 76, 345.6),
    Mode("Robot 36", 8, 320, 240,
         [("sync", 9.0), ("porch", 3.0), ("Y", 88.0), ("csep", 4.5),
          ("cporch", 1.5), ("C", 44.0)], "robot36"),
    Mode("Robot 72", 12, 320, 240,
         [("sync", 9.0), ("porch", 3.0), ("Y", 138.0), ("vsep", 4.5),
          ("cporch", 1.5), ("V", 69.0), ("usep", 4.5), ("cporch", 1.5),
          ("U", 69.0)], "robot72"),
    _pd("PD50", 93, 320, 256, 91.52),
    _pd("PD90", 99, 320, 256, 170.24),
    _pd("PD120", 95, 640, 496, 121.6),
    _pd("PD160", 98, 512, 400, 195.584),
    _pd("PD180", 96, 640, 496, 183.04),
    _pd("PD240", 97, 640, 496, 244.48),
    _pd("PD290", 94, 800, 616, 228.8),
]
BY_VIS = {m.vis: m for m in MODES}
PAR_NOM = {m.name: m for m in MODES}

def _chroma_width(mode, kind):
    """Les modes Robot transmettent la couleur à demi-résolution."""
    if mode.family in ("robot36", "robot72") and kind in ("C", "U", "V"):
        return mode.width // 2
    return mode.width


def yuv_to_rgb(y, u, v):
    r = y + 1.402 * (v - 128)
    g = y - 0.344 * (u - 128) - 0.714 * (v - 128)
    b = y + 1.772 * (u - 128)
    return np.clip(np.stack([r, g, b], axis=-1), 0, 255).astype(np.uint8)


def hz_to_value(f):
    return np.clip((f - BLACK_HZ) / (WHITE_HZ - BLACK_HZ) * 255, 0, 255)


# --- réception

BALAYAGES = ("R", "G", "B", "Y", "Y0", "Y1", "U", "V", "C")


class _Rendu:
    """Monte l'image à partir des balayages (Hz) de chaque période."""

    def __init__(self, mode):
        self.mode = mode
        self.image = np.zeros((mode.height, mode.width, 3), np.uint8)
        self._uv = None
        self._previous_y = None

    def ajouter(self, period, balayages):
        mode = self.mode
        found = {k: hz_to_value(v) for k, v in balayages.items() if k != "csep"}
        row = period * mode.rows_per_period
        if mode.family == "rgb":
            self.image[row] = np.stack([found["R"], found["G"], found["B"]],
                                       axis=-1).astype(np.uint8)
        elif mode.family == "pd":
            for k, y in enumerate((found["Y0"], found["Y1"])):
                if row + k < mode.height:
                    self.image[row + k] = yuv_to_rgb(y, found["U"], found["V"])
        else:
            if mode.family == "robot72":
                u, v = found["U"], found["V"]
            else:                       # Robot 36 : V et U une ligne sur deux
                u, v = self._uv or (np.full(mode.width // 2, 128.0),) * 2
                if balayages["csep"] < (BLACK_HZ + WHITE_HZ) / 2:
                    v = found["C"]
                else:
                    u = found["C"]
                self._uv = (u, v)
            full = lambda c: np.repeat(c, 2)[:mode.width]
            self.image[row] = yuv_to_rgb(found["Y"], full(u), full(v))
            if mode.family == "robot36" and row % 2 == 1 and self._previous_y is not None:
                # la paire est complète : on refait la ligne d'avant avec ses couleurs
                self.image[row - 1] = yuv_to_rgb(self._previous_y, full(u), full(v))
            self._previous_y = found["Y"]


class DecodeurSSTV:
    """Décode en continu ; l'image en cours est dans `image` (RVB uint8). numpy seul."""

    def __init__(self, rate=48000, filtre=True):
        self.rate = rate
        self._filtre = filtre       # filtre de bruit de l'image
        self._decim = rate // WORK_RATE
        self._fir = lowpass(750, rate, 255)
        self._fir_state = [np.zeros(len(self._fir) - 1, complex) for _ in VOIES]
        self._phase = [0.0] * len(VOIES)
        self._decim_count = 0
        self._prev = [None] * len(VOIES)
        self._lock = threading.Lock()
        self.finished = []          # (mode, image) terminées, à enregistrer
        self.version = 0            # change avec l'image affichée
        self.reset()

    def reset(self):
        with self._lock:
            self._freq = np.zeros(0, np.float32)    # fréquence instantanée
            self._base = 0                          # indice absolu de _freq[0]
            self._searched = [0] * len(VOIES)       # VIS cherché jusqu'ici
            self._voie = 0                          # voie qui donne _freq
            self._prochaine_synchro = 0
            self._partielle = False
            self._leader_until = 0
            self._avis, self._avis_until = "", 0
            self._vider_vis()
            self._silence = 0
            self._dernier_son = 0.0
            self._niveau = -120.0
            self.mode = None
            self.image = None
            self.line = 0                           # périodes décodées
            self._start = 0.0                       # début de la 1re période
            self._offset = 0.0                      # recalage par les synchros
            self._missed = 0
            self._rendus = None
            self.attente = None                     # (mode, position) : démarrage à la main demandé
            self.version += 1

    def instantane(self, version, vider=True):
        """(image si elle a changé depuis `version`, version, lignes reçues, mode, images terminées)."""
        with self._lock:
            image = None if self.image is None or version == self.version else self.image.copy()
            lignes = min(self.line * self.mode.rows_per_period, self.mode.height) if self.mode else 0
            terminees = self.finished
            if vider:
                self.finished = []
            return image, self.version, lignes, self.mode, terminees

    def demarrer(self, mode):
        """Image déjà commencée, mode choisi à la main : synchro cherchée sur la prochaine ligne."""
        with self._lock:
            if self.mode is not None:
                self._finish()
            self.attente = (mode, self._base + len(self._freq))

    def _caler(self):
        """Démarrage à la main : place du top le plus net sur une ligne entière."""
        mode, debut = self.attente
        n, p = int(mode.sync_length * MS), 6
        ligne = int(mode.period * MS)
        a = self._at(debut)
        if a < 0 or a + ligne + n + p >= len(self._freq):
            if a < 0:
                self.attente = (mode, self._base)
            return
        seg = self._freq[a:a + ligne + n + p]
        c1 = np.concatenate([[0.0], np.cumsum(np.abs(seg - SYNC_HZ), dtype=np.float64)])
        c2 = np.concatenate([[0.0], np.cumsum(np.abs(seg - BLACK_HZ), dtype=np.float64)])
        k = np.arange(ligne)
        cout = (c1[k + n] - c1[k]) / n + (c2[k + n + p] - c2[k + n]) / p
        top = int(cout.argmin())
        if cout[top] > 300:                     # pas de top sur cette ligne : la suivante
            self.attente = (mode, debut + ligne)
            return
        depart = debut + top - mode.sync_offset * MS
        if depart < debut:
            depart += mode.period * MS
        self.attente = None
        self._begin(mode, depart, 0.0)

    def status(self):
        with self._lock:
            if not self._dernier_son or time.monotonic() - self._dernier_son > 2:
                return "En attente du son"
            if self.attente is not None:
                return f"{self.attente[0].name} · recherche de la synchro…"
            if self.mode is None:
                if self._silence >= WORK_RATE:
                    return "Le son est muet"
                if self._base + len(self._freq) < self._avis_until:
                    return self._avis
                if self._base + len(self._freq) < self._leader_until:
                    return "Signal SSTV détecté, lecture du mode…"
                return f"En attente d'une image · son {self._niveau:.0f} dBFS"
            done = min(self.line * self.mode.rows_per_period, self.mode.height)
            correction = f" · écart corrigé {self._detune:+.0f} Hz" if abs(self._detune) >= 5 else ""
            origine = " · image prise en route" if self._partielle else ""
            return f"{self.mode.name}{origine} · ligne {done}/{self.mode.height}{correction}"

    # -- démodulation FM : fréquence instantanée à 12 kHz

    def traiter(self, samples):
        if not len(samples):
            return
        # Même chemin pour un fichier complet et pour le flux de parec.
        if len(samples) > self.rate // 2:
            for i in range(0, len(samples), self.rate // 2):
                self.traiter(samples[i:i + self.rate // 2])
            return
        first = (-self._decim_count) % self._decim
        self._decim_count += len(samples)
        voies = [self._demoduler(v, samples, first) for v in range(len(VOIES))]
        if not len(voies[0]) - 1:
            return
        with self._lock:
            freq = self._frequence(self._voie, voies[self._voie])
            self._freq = np.concatenate([self._freq, freq])
            self._dernier_son = time.monotonic()
            self._niveau = 10 * np.log10(np.mean(np.square(samples, dtype=np.float64)) + 1e-12)
            self._silence = self._silence + len(freq) if np.max(abs(samples)) < 1e-6 else 0
            if self.mode is None or self._partielle:
                for v, z in enumerate(voies):
                    self._vis[v] = np.concatenate((self._vis[v], z[1:].astype(np.complex64)))[-WORK_RATE:]
                for v in range(len(VOIES)):
                    if self._search_vis(v):
                        break
                if self.mode is None and self.attente is not None:
                    self._caler()
                elif self.mode is None and self._base + len(self._freq) >= self._prochaine_synchro:
                    self._search_sync()
                if self.mode is not None and not self._partielle:
                    self._vider_vis()
            if self.mode is not None:
                self._decode_lines()
            self._trim()

    def _demoduler(self, voie, samples, first):
        """Bande de base à 12 kHz d'une voie, précédée du dernier point d'avant."""
        step = 2 * np.pi * (CENTER_HZ + VOIES[voie]) / self.rate
        mixed = samples * np.exp(-1j * (self._phase[voie] + step * np.arange(len(samples))))
        self._phase[voie] = (self._phase[voie] + step * len(samples)) % (2 * np.pi)
        padded = np.concatenate([self._fir_state[voie], mixed])
        self._fir_state[voie] = padded[len(padded) - len(self._fir_state[voie]):]
        z = np.convolve(padded, self._fir, mode="valid")[first::self._decim]
        if not len(z):
            return np.zeros(1, complex)
        avant = z[0] if self._prev[voie] is None else self._prev[voie]
        self._prev[voie] = z[-1]
        return np.concatenate([[avant], z])

    @staticmethod
    def _frequence(voie, z):
        """Fréquence instantanée (Hz), un point de moins que `z`."""
        return (CENTER_HZ + VOIES[voie] + np.angle(z[1:] * np.conj(z[:-1]))
                * WORK_RATE / (2 * np.pi)).astype(np.float32)

    def _vider_vis(self):
        self._vis = [np.zeros(0, np.complex64) for _ in VOIES]

    def _trim(self):
        """Hors image, on ne garde que les dernières secondes."""
        if self.mode is None:
            drop = len(self._freq) - 4 * WORK_RATE
            if drop > 0:
                self._freq = self._freq[drop:]
                self._base += drop
                self._searched = [max(s, self._base) for s in self._searched]

    def _at(self, absolute):
        return absolute - self._base

    # -- en-tête VIS

    @staticmethod
    def _tons(z, positions):
        """Fréquence du pic et part de l’énergie cohérente sur 20 ms."""
        n = 20 * MS
        blocs = z[positions[:, None] + np.arange(n)]
        # 10 Hz par case après remplissage de zéros. Les tons sont espacés
        # de 100 Hz, donc distincts même avec un décalage d'accord commun.
        puissance = np.abs(np.fft.fft(blocs, n=WORK_RATE // 10, axis=1)) ** 2
        pic = puissance.argmax(axis=1)
        energie = np.sum(np.abs(blocs) ** 2, axis=1) * n
        qualite = puissance[np.arange(len(pic)), pic] / np.maximum(energie, 1e-20)
        hz = CENTER_HZ + ((pic * 10 + WORK_RATE // 2) % WORK_RATE - WORK_RATE // 2)
        return hz, qualite

    def _search_vis(self, voie):
        """Cherche l'en-tête sur une voie ; vrai si une image commence.

        Dans cette fonction, les fréquences sont ramenées à la voie centrale.
        """
        z = self._vis[voie]
        fin = self._base + len(self._freq)
        origine = fin - len(z)
        if len(z) < 120 * MS:
            return
        hz, q = self._tons(z, len(z) - np.arange(120, 0, -20) * MS)
        centre = np.median(hz)
        if abs(centre - LEADER_HZ) <= VIS_MAX_DETUNE and np.count_nonzero(
                (abs(hz - centre) <= 30) & (q > 0.13)) >= 5:
            self._leader_until = fin + 460 * MS

        # Le tampon peut glisser entre deux lectures. Garder les indices
        # absolus et analyser chaque position une seule fois.
        debut = max(self._searched[voie], origine + 120 * MS)
        limite = fin - 295 * MS
        if debut > limite:
            return
        candidats = np.arange(debut, limite + 1, 3 * MS)
        self._searched[voie] = int(candidats[-1]) + 3 * MS
        for i in range(0, len(candidats), 128):
            pos = candidats[i:i + 128] - origine
            depart, qd = self._tons(z, pos + 5 * MS)
            possibles = (abs(depart - SYNC_HZ) <= VIS_MAX_DETUNE + 30) & (qd > 0.12)
            if not possibles.any():
                continue
            pos, depart = pos[possibles], depart[possibles]
            avant, qa = self._tons(z, pos - 30 * MS)
            front = (abs(avant - depart - (LEADER_HZ - SYNC_HZ)) <= 55) & (qa > 0.12)
            for b in pos[front]:
                leaders, force = self._tons(z, b - np.arange(120, 0, -20) * MS)
                detune = float(np.median(leaders) - LEADER_HZ)
                bons = (abs(leaders - LEADER_HZ - detune) <= 35) & (force > 0.12)
                if abs(detune) > VIS_MAX_DETUNE or bons.sum() < 4:
                    continue
                # Le passage 1900 → 1200 Hz recale les dix symboles avant
                # la lecture. Écrêter les impulsions du discriminateur FM.
                lo = max(1, int(b) - 19 * MS)
                f = self._frequence(voie, z[lo - 1:int(b) + 19 * MS]) - VOIES[voie]
                f = np.clip(f - detune, SYNC_HZ, LEADER_HZ)
                cout = np.cumsum(f - (SYNC_HZ + LEADER_HZ) / 2)
                local = lo + int(cout.argmax()) + 1
                edge = origine + local
                if local + 295 * MS > len(z):
                    self._searched[voie] = int(origine + b)
                    return
                tons, force = self._tons(z, local + (5 + 30 * np.arange(10)) * MS)
                tons -= detune
                if (max(abs(tons[0] - SYNC_HZ), abs(tons[-1] - SYNC_HZ)) > 40
                        or force.min() < 0.09 or np.median(force) < 0.16):
                    continue
                data = tons[1:-1]
                if np.any(abs(abs(data - SYNC_HZ) - 100) > 45):
                    continue
                bits = (data < SYNC_HZ).astype(int)
                code = sum(int(bit) << k for k, bit in enumerate(bits[:7]))
                self._searched[voie] = edge + 295 * MS
                if bits.sum() % 2:
                    self._avis = f"VIS {code} · parité incorrecte"
                elif code not in BY_VIS:
                    self._avis = f"VIS {code} · mode non pris en charge"
                else:
                    mode = BY_VIS[code]
                    self._avis = ""
                    if self.mode is not None:
                        # Un vrai VIS prime sur une reprise en cours d'image.
                        self._archive()
                    self._prendre_voie(voie)
                    self._begin(mode, edge + (300 + mode.first_sync) * MS,
                                detune + VOIES[voie])
                    return True
                self._avis_until = fin + 5 * WORK_RATE
                return

    def _prendre_voie(self, voie):
        """L'image vient de cette voie : la fin de `_freq` est refaite avec elle."""
        if voie == self._voie:
            return
        freq = self._frequence(voie, self._vis[voie])[-len(self._freq):]
        self._freq = np.concatenate([self._freq[:len(self._freq) - len(freq)], freq])
        self._voie = voie

    def _search_sync(self):
        """Rattraper une image en cours grâce à quatre tops de ligne réguliers."""
        fin = self._base + len(self._freq)
        self._prochaine_synchro = fin + 150 * MS
        # Un point par ms. Une chute brutale depuis les pixels vers 1200 Hz
        # distingue les tops des zones noires, même avec un décalage d'accord.
        n = len(self._freq) // MS
        if n < 450:
            return
        hz = np.median(self._freq[:n * MS].reshape(n, MS), axis=1)
        debut = max(3, n - 550)
        indices = np.arange(debut, n - 3)
        creux = (np.abs(hz[indices] - SYNC_HZ) <= VIS_MAX_DETUNE + 30)
        fronts = indices[creux & (hz[indices - 2] - hz[indices] > 200)]
        if not len(fronts):
            return
        for mode in MODES:
            # Remonter trois périodes à partir du top le plus récent.
            largeur = round(mode.sync_length)
            tops = fronts[:, None] - np.rint(np.arange(3, -1, -1) * mode.period).astype(int)
            tops = tops[(tops[:, 0] > mode.sync_offset + 3) & (tops[:, -1] + largeur + 6 < n)]
            if not len(tops):
                continue
            centres = hz[tops[:, :, None] + np.arange(1, largeur - 1)]
            frequences = np.median(centres, axis=2)
            accord = np.median(frequences, axis=1)
            stable = np.max(abs(frequences - accord[:, None]), axis=1) < 40
            avant = np.median(hz[tops[:, :, None] - np.arange(2, 5)], axis=2)
            apres = np.median(hz[tops[:, :, None] + largeur + np.arange(1, 5)], axis=2)
            encadres = np.minimum(avant, apres) - frequences > 180
            for i in np.flatnonzero(stable & (abs(accord - SYNC_HZ) <= VIS_MAX_DETUNE)
                                    & encadres.all(axis=1)):
                if np.mean(abs(centres[i] - accord[i]) < 65) < 0.8:
                    continue
                decalage = float(accord[i] - SYNC_HZ)
                pixels = hz[tops[i, 0]:tops[i, -1]] - decalage
                if np.mean((pixels > BLACK_HZ - 130) & (pixels < WHITE_HZ + 130)) < 0.75:
                    continue
                debut_ligne = self._base + (tops[i, 0] - mode.sync_offset) * MS
                self._begin(mode, debut_ligne, decalage)
                self._partielle = True
                return

    def _begin(self, mode, start, detune):
        self._partielle = False
        self.attente = None
        self.mode = mode
        self.image = np.zeros((mode.height, mode.width, 3), np.uint8)
        self.line = 0
        self._start = float(start)
        self._offset = 0.0
        self._detune = detune
        self._missed = 0
        # l'image est montée deux fois : telle que reçue, et lissée ligne à ligne
        self._rendus = [_Rendu(mode), _Rendu(mode)]
        self._bruit_top = None                  # variance (Hz²) sur le pixel le plus court
        self._pixel_mini = min(ms * MS / _chroma_width(mode, kind)
                               for kind, ms in mode.segments if kind in BALAYAGES)

    # -- filtre de bruit

    def regler_filtre(self, actif):
        """Met ou coupe le filtre ; l'image en cours est refaite aussitôt."""
        with self._lock:
            self._filtre = bool(actif)
            if self._rendus is not None and self.image is not None:
                self._montrer(0, tout=True)

    def _montrer(self, debut, tout=False):
        """Recopie dans `image` les lignes reçues depuis `debut`, filtrées ou non."""
        fin = min(self.line * self.mode.rows_per_period if self.mode else self._recues,
                  len(self.image))
        self._recues = fin
        self.version += 1
        if not self._filtre:
            debut = 0 if tout else debut
            self.image[debut:fin] = self._rendus[0].image[debut:fin]
            return
        lissee = self._rendus[1].image[:fin]
        if tout:                        # par tranches, chacune avec son bruit
            for a in range(0, fin, MEMOIRE):
                b = min(a + MEMOIRE, fin)
                bruit = self._bruit(lissee[max(0, b - MEMOIRE):b])
                self.image[a:b] = filtrer_image(lissee, a, b, bruit)
            return
        # la ligne d'avant attendait ses voisines ; au début, le bruit se précise
        debut = 0 if fin <= MEMOIRE else max(0, debut - 3)
        bruit = self._bruit(lissee[max(0, fin - MEMOIRE):])
        self.image[debut:fin] = filtrer_image(lissee, debut, fin, bruit)

    def _bruit(self, lignes):
        """Bruit de l'image, plafonné par celui des tops de synchro : au-delà,
        ce sont des détails de l'image et non du bruit."""
        plafond = np.sqrt(self._bruit_top or 0) * 255 / (WHITE_HZ - BLACK_HZ)
        return np.minimum(bruit_image(lignes), plafond)

    def _mesurer_bruit(self, begin):
        """Bruit de la fréquence au milieu du top de synchro de la ligne."""
        a = self._at(begin + self.mode.sync_offset * MS)
        n = self.mode.sync_length * MS
        top = self._freq[max(0, int(a + 0.2 * n)):max(0, int(a + 0.8 * n))]
        v = bruit_du_top(top, self._pixel_mini)
        if v is not None:
            self._bruit_top = v if self._bruit_top is None else 0.85 * self._bruit_top + 0.15 * v

    # -- lignes

    def _decode_lines(self):
        mode = self.mode
        period = mode.period * MS
        margin = 8 * MS
        while self.line < mode.periods:
            begin = self._start + self._offset + self.line * period
            if self._at(begin + period + margin) >= len(self._freq):
                return                  # la période n'est pas encore arrivée
            self._resync(begin)
            begin = self._start + self._offset + self.line * period
            if not self._missed:
                self._mesurer_bruit(begin)
            self._decode_period(begin)
            self.line += 1
            self._montrer((self.line - 1) * mode.rows_per_period)
            if self._partielle and self._missed >= 3:
                break
            if self._missed > 12 and self.line > 20:
                break                   # plus de synchro : fin du signal
        self._finish()

    def _resync(self, begin):
        """Cherche le top de synchro autour de sa place prévue (± 6 ms).

        Juste après un top, la fréquence ne descend jamais sous le noir
        (1500 Hz) : on l'exige de 1 à 3 ms après sa fin, ce qui écarte les
        places trop tôt (et, pour la 1re ligne, le bit d'arrêt de l'en-tête,
        lui aussi à 1200 Hz).
        """
        mode = self.mode
        length = int(mode.sync_length * MS)
        expected = int(round(begin + mode.sync_offset * MS))
        best, best_cost = 0, None
        for shift in range(-6 * MS, 6 * MS + 1, 2):
            a = self._at(expected + shift)
            if a < 0:
                continue
            sync = self._freq[a:a + length] - self._detune
            after = self._freq[a + length + MS:a + length + 3 * MS] - self._detune
            cost = (np.mean(np.minimum(np.abs(sync - SYNC_HZ), 400))
                    + np.mean(np.clip(BLACK_HZ - 50 - after, 0, 400)))
            if best_cost is None or cost < best_cost:
                best, best_cost = shift, cost
        if best_cost is not None and best_cost < 150:
            # 1re ligne : on prend tout ; ensuite on lisse pour ne pas sauter
            self._offset += best if self.line == 0 else 0.5 * best
            self._missed = 0
        else:
            self._missed += 1

    def _scan(self, start_ms, ms, count, begin):
        """Fréquence moyenne (Hz) sur `count` pixels d'un balayage."""
        a = begin + start_ms * MS
        edges = np.round(a + np.arange(count + 1) * (ms * MS / count)).astype(int)
        edges = np.clip(edges - self._base, 0, len(self._freq) - 1)
        lo = edges[0]
        part = self._freq[lo:edges[-1] + 2]
        sums = np.concatenate([[0.0], np.cumsum(part, dtype=np.float64)])
        starts = edges[:-1] - lo
        widths = np.maximum(edges[1:] - edges[:-1], 1)
        values = (sums[starts + widths] - sums[starts]) / widths
        # le dernier pixel déborde sur le segment suivant (synchro…) : liseré
        values[-1] = values[-2]
        return values - self._detune

    def _decode_period(self, begin):
        mode = self.mode
        found = {}
        offset = 0.0
        for kind, ms in mode.segments:
            if kind in BALAYAGES:
                found[kind] = self._scan(offset, ms, _chroma_width(mode, kind), begin)
            elif kind == "csep":
                a = int(self._at(begin + offset * MS))
                found["csep"] = float(np.median(self._freq[a:a + int(ms * MS)])) - self._detune
            offset += ms
        lisses = dict(found)
        if self._bruit_top:
            for kind, ms in mode.segments:
                if kind in BALAYAGES:       # le bruit baisse comme le carré de la durée
                    pixel = ms * MS / len(found[kind])
                    lisses[kind] = filtrer_ligne(
                        found[kind], self._bruit_top * (self._pixel_mini / pixel) ** 2)
        for rendu, balayages in zip(self._rendus, (found, lisses)):
            rendu.ajouter(self.line, balayages)

    def _archive(self):
        # signal perdu : les lignes sans synchro de la fin ne sont que du bruit
        lignes = self.line - self._missed if self._partielle or self._missed > 12 else self.line
        rows = min(lignes * self.mode.rows_per_period, self.mode.height)
        if rows > 16:
            self.finished.append((self.mode, self.image[:rows].copy()))

    def _finish(self):
        self._archive()
        if self._partielle:
            self.line -= self._missed
        self._partielle = False
        end = int(self._start + self._offset + self.line * self.mode.period * MS)
        self.mode = None
        debut = max(end, self._base)
        self._searched = [debut] * len(VOIES)
        self._voie = 0
        self._prochaine_synchro = self._base + len(self._freq) + 150 * MS
        self._freq = self._freq[debut - self._base:]
        self._base = debut
        self._vis = [z[max(0, len(z) - len(self._freq)):] for z in self._vis]


# ----------------------------------------------------------------------------- module
try:
    from PySide6.QtCore import QFile, QRectF, QSize, Qt, QTimer, QUrl
    from PySide6.QtGui import QDesktopServices, QIcon, QImage, QImageReader, QPainter, QPixmap
    from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDockWidget, QFileDialog, QFrame, QHBoxLayout,
                                   QLabel, QListView, QListWidget, QListWidgetItem, QProgressBar, QPushButton,
                                   QSizePolicy, QVBoxLayout, QWidget)
except ImportError:                                      # décodeur seul (essais sans Qt)
    QWidget = object

VIGNETTES = 40                  # images montrées dans la galerie, les plus récentes
CADRE_LCD = """
#lcd { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #12305c, stop:0.55 #0a1d3d, stop:1 #050f22);
       border: 3px solid #2b3440; border-radius: 12px; }
#lcd QLabel, #lcd QCheckBox { background: transparent; color: #e6f2ff; }
#lcd QListWidget { background: #050d1b; border: 1px solid #2b3f5c; border-radius: 6px; color: #e6f2ff; }
"""


class VueImage(QWidget):
    """Affiche un aperçu compact de l’image, proportions gardées."""

    HAUTEUR_MAX = 230

    def __init__(self) -> None:
        super().__init__()
        self.qimage = None
        self.rapport = 256 / 320
        self.setMinimumWidth(240)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._ajuster()

    def montrer(self, qimage) -> None:
        self.qimage = qimage
        rapport = qimage.height() / qimage.width() if qimage is not None else self.rapport
        if rapport != self.rapport:
            self.rapport = rapport
            self._ajuster()
        self.update()

    def _ajuster(self) -> None:                         # les docks ignorent heightForWidth
        agrandi = isinstance(self.window(), QDockWidget)  # par l'icône de la barre de titre : toute la fenêtre
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Expanding if agrandi else QSizePolicy.Policy.Fixed)
        if agrandi:
            self.setMinimumHeight(180)
            self.setMaximumHeight(16_777_215)
            return
        hauteur = round(max(self.width(), self.minimumWidth()) * self.rapport)
        self.setFixedHeight(min(hauteur, self.HAUTEUR_MAX))

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._ajuster()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        if self.qimage is not None:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            largeur = min(self.width(), self.height() / self.rapport)
            hauteur = largeur * self.rapport
            cible = QRectF((self.width() - largeur) / 2, (self.height() - hauteur) / 2,
                           largeur, hauteur)
            p.drawImage(cible, self.qimage)
        p.end()


class Galerie(QListWidget if QWidget is not object else object):
    """Bande de vignettes : garde sa hauteur dans la fenêtre agrandie, la place va à l'image."""

    HAUTEUR = 136

    def sizeHint(self):
        return QSize(240, self.HAUTEUR)


def vignette(chemin) -> "QPixmap":
    """Image réduite pour la galerie, sans garder l'image entière en mémoire."""
    lecteur = QImageReader(str(chemin))
    taille = lecteur.size()
    if taille.isValid():
        lecteur.setScaledSize(taille.scaled(QSize(96, 72), Qt.AspectRatioMode.KeepAspectRatio))
    return QPixmap.fromImage(lecteur.read())


def legende(chemin: Path) -> str:
    """« sstv_20261201_172001_PD120.png » → « 01/12 17h20 » et « PD120 »."""
    m = re.match(r"sstv_\d{4}(\d\d)(\d\d)_(\d\d)(\d\d)\d\d_?([^_]*)", chemin.stem)
    return f"{m[2]}/{m[1]} {m[3]}h{m[4]}\n{m[5]}" if m else chemin.stem[:16]


class SSTV(Module):
    mode_conseille = "NFM"     # pris à l'ouverture si le récepteur est dans un mode numérique (comme SDR Web)
    nom = "Décodeur SSTV"
    description = ("Images SSTV (ISS en PD120, Martin, Scottie, Robot, PD) décodées depuis l'audio : reprise d'une image "
                   "déjà commencée, filtre de bruit, galerie, enregistrement en PNG.")

    def demarrer(self) -> None:
        self.habituel = self.ctx.dossier_donnees("sstv")
        self.fichier = self.habituel / "reglages.json"
        self.options = {"filtre": True, "auto": True, "dossier": ""}
        try:
            lu = json.loads(self.fichier.read_text(encoding="utf-8"))
            self.options.update({k: v for k, v in lu.items() if type(v) is type(self.options.get(k))})
        except (OSError, ValueError, AttributeError):
            pass
        choisi = Path(self.options["dossier"]) if self.options["dossier"] else self.habituel
        self.dossier = choisi if self._utilisable(choisi) else self.habituel
        self.annonce = "" if self.dossier == choisi else f"Dossier {choisi} introuvable : images dans le dossier habituel."
        self.decodeur = DecodeurSSTV(filtre=self.options["filtre"])
        self.file: Queue = Queue(maxsize=200)            # ~10 s d'audio
        self.ordres: Queue = Queue()
        self.fin = threading.Event()
        self.perdus = 0
        self.fil = threading.Thread(target=self._travail, name="SSTV", daemon=True)
        self.fil.start()
        self.abonner("audio", self._sur_audio)

    def _sur_audio(self, echantillons, taux) -> None:   # fil DSP : on passe le bloc et on rend la main
        try:
            self.file.put_nowait(echantillons.copy())
        except Full:
            self.perdus += 1

    def _travail(self) -> None:
        d = self.decodeur
        while not self.fin.is_set():
            try:
                while True:
                    ordre = self.ordres.get_nowait()
                    if ordre[0] == "demarrer":
                        d.demarrer(PAR_NOM[ordre[1]])
                    elif ordre[0] == "abandonner":
                        d.reset()
                    elif ordre[0] == "filtre":
                        d.regler_filtre(ordre[1])
            except Empty:
                pass
            try:
                bloc = self.file.get(timeout=0.1)
            except Empty:
                continue
            d.traiter(bloc)

    # --------------------------------------------------------------- interface
    def creer_widget(self):
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)
        w.setProperty("agrandissable", True)

        def bouton(texte, aide, action, ligne):
            b = QPushButton(texte)
            b.setToolTip(aide)
            b.setStyleSheet("padding: 5px 6px")
            b.clicked.connect(lambda _=False: action())
            ligne.addWidget(b)
            return b

        def cadre(etire):
            c = QFrame()
            c.setObjectName("lcd")
            c.setStyleSheet(CADRE_LCD)
            pile = QVBoxLayout(c)
            pile.setContentsMargins(7, 7, 7, 7)
            pile.setSpacing(5)
            if not etire:                                # agrandi : toute la place va à l'image
                c.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
            lay.addWidget(c, etire)
            return pile

        # --- réception
        haut = cadre(1)
        self.c_freq = QComboBox()
        self.c_freq.addItem("Prérégler une fréquence…")
        for f, mode, nom in FREQUENCES:
            self.c_freq.addItem(libelle_frequence(f, mode, nom))
        self.c_freq.setToolTip("Accorde le récepteur sur une fréquence SSTV, dans le bon mode "
                               "(ondes courtes : clé qui reçoit la HF ou convertisseur)")
        self.c_freq.activated.connect(self._preregler)
        haut.addWidget(self.c_freq)
        self.avertissement = QLabel()
        self.avertissement.setWordWrap(True)
        self.avertissement.setStyleSheet("color: #ff7043")
        self.avertissement.hide()
        haut.addWidget(self.avertissement)
        self.vue = VueImage()
        haut.addWidget(self.vue, 1)
        self.avance = QProgressBar()
        self.avance.setTextVisible(False)
        self.avance.setFixedHeight(6)
        haut.addWidget(self.avance)
        self.statut = QLabel()
        self.statut.setWordWrap(True)
        self.statut.setStyleSheet("color: #ffb300; font-weight: bold")
        haut.addWidget(self.statut)

        ligne = QHBoxLayout()
        ligne.setSpacing(5)
        self.b_garder = bouton("Garder l'image", "Enregistre tout de suite l'image, même incomplète", self.garder, ligne)
        self.b_abandonner = bouton("Abandonner", "Abandonne l'image en cours et attend la suivante", self.abandonner, ligne)
        self.b_sauver = bouton("Enregistrer…", "Enregistre l'image affichée sous un nom au choix", self._enregistrer_sous, ligne)
        haut.addLayout(ligne)

        ligne = QHBoxLayout()
        self.anti_bruit = QCheckBox("Filtre de bruit")
        self.anti_bruit.setToolTip("Lisse le grain d'un signal faible en gardant les contours.\n"
                                   "Décoché : l'image telle que reçue. L'image en cours est refaite aussitôt.")
        self.anti_bruit.setChecked(self.options["filtre"])
        self.anti_bruit.toggled.connect(lambda oui: (self.ordres.put(("filtre", oui)), self._garder_option("filtre", oui)))
        ligne.addWidget(self.anti_bruit)
        self.auto = QCheckBox("Enregistrer chaque image")
        self.auto.setChecked(self.options["auto"])
        self.auto.toggled.connect(lambda oui: self._garder_option("auto", oui))
        ligne.addWidget(self.auto)
        ligne.addStretch(1)
        haut.addLayout(ligne)

        ligne = QHBoxLayout()
        ligne.setSpacing(5)
        self.choix = QComboBox()
        self.choix.addItem("Mode automatique")
        self.choix.addItems(sorted(PAR_NOM, key=lambda n: (n[0], len(n), n)))
        self.choix.setToolTip("Rien à choisir d'habitude : le mode est reconnu tout seul, même en cours d'image.\n"
                              "Sinon, choisir le mode puis « Démarrer ».")
        ligne.addWidget(self.choix, 1)
        self.b_demarrer = bouton("Démarrer", "Commence l'image maintenant dans le mode choisi", self._demarrer, ligne)
        self.choix.currentIndexChanged.connect(lambda i: self.b_demarrer.setEnabled(i > 0))
        self.b_demarrer.setEnabled(False)
        haut.addLayout(ligne)

        # --- galerie et dossier
        bas = cadre(0)
        self.galerie = Galerie()
        self.galerie.setViewMode(QListView.ViewMode.IconMode)
        self.galerie.setFlow(QListView.Flow.LeftToRight)
        self.galerie.setWrapping(False)
        self.galerie.setMovement(QListView.Movement.Static)
        self.galerie.setIconSize(QSize(96, 72))
        self.galerie.setGridSize(QSize(112, 116))
        self.galerie.setWordWrap(True)
        self.galerie.setFixedHeight(Galerie.HAUTEUR)
        self.galerie.setMinimumWidth(200)
        self.galerie.setToolTip("Images reçues : clic pour choisir, double-clic pour ouvrir")
        self.galerie.itemDoubleClicked.connect(lambda it: self._ouvrir(it.data(Qt.ItemDataRole.UserRole)))
        self.galerie.itemSelectionChanged.connect(self._maj_boutons)
        bas.addWidget(self.galerie)
        self.chemin = QLabel()
        self.chemin.setStyleSheet("color: #9cc8ff")
        self.chemin.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        bas.addWidget(self.chemin)
        self.message = QLabel(self.annonce)
        self.message.setWordWrap(True)
        self.message.setVisible(bool(self.annonce))
        bas.addWidget(self.message)
        ligne = QHBoxLayout()
        ligne.setSpacing(5)
        bouton("Ouvrir", "Ouvrir le dossier des images", lambda: self._ouvrir(self.dossier), ligne)
        bouton("Changer", "Choisir où enregistrer les images", self._choisir_dossier, ligne)
        self.b_habituel = bouton("Habituel", f"Revenir à {self.habituel}", lambda: self.changer_dossier(self.habituel), ligne)
        self.b_copier = bouton("Copier", "Copier l'image choisie dans la galerie", self.copier, ligne)
        self.b_corbeille = bouton("Corbeille", "Mettre à la corbeille l'image choisie dans la galerie", self.jeter, ligne)
        bas.addLayout(ligne)

        self.charger_galerie()
        self.version_vue = -1
        self.minuterie = QTimer(w, interval=250, timeout=self._rafraichir)
        self.minuterie.start()
        self._rafraichir()
        return w

    def _preregler(self, i: int) -> None:
        if i <= 0:
            return
        f, mode, _ = FREQUENCES[i - 1]
        avant_f, avant_mode = self.ctx.frequence(), self.ctx.mode()
        self.ctx.regler_mode(mode)
        self.ctx.regler_frequence(f)
        if abs(self.ctx.frequence() - f) > 1:
            # Hors de la plage de la clé : la fenêtre a laissé le VFO au bord de la bande. On revient
            # où l'on était et on dit pourquoi, plutôt que d'écouter une fréquence qui n'est pas la bonne.
            self.ctx.regler_mode(avant_mode)
            self.ctx.regler_frequence(avant_f)
            self.c_freq.setCurrentIndex(0)
            self.avertissement.setText(
                f"{f / 1e6:.3f} MHz est hors de la plage de la clé : réception impossible. ".replace(".", ",", 1)
                + "Ondes courtes : convertisseur HF (réglage « Convertisseur »), clé RTL-SDR Blog V4 ou "
                  "échantillonnage direct.")
            self.avertissement.show()
        else:
            self.avertissement.hide()

    def _demarrer(self) -> None:
        if self.choix.currentIndex() > 0:
            self.ordres.put(("demarrer", self.choix.currentText()))

    @staticmethod
    def _qimage(img: np.ndarray):
        h, l, _ = img.shape
        return QImage(np.ascontiguousarray(img).data, l, h, 3 * l, QImage.Format.Format_RGB888).copy()

    def _rafraichir(self) -> None:
        self.vue._ajuster()                              # agrandi ou remis dans la colonne
        d = self.decodeur
        img, version, lignes, mode, terminees = d.instantane(self.version_vue)
        if version != self.version_vue:
            self.version_vue = version
            self.vue.montrer(None if img is None else self._qimage(img))
        for m, image in terminees:
            self.ctx.bus.publier("decodage", self.nom, {"type": m.name, "largeur": image.shape[1], "lignes": image.shape[0]})
            if self.auto.isChecked():
                self.enregistrer(image, m)
            else:
                self.annoncer(f"Image {m.name} reçue, non enregistrée.")
        if mode is not None:
            self.avance.setMaximum(mode.height)
            self.avance.setValue(min(lignes, mode.height))
        elif self.vue.qimage is None:
            self.avance.setValue(0)
        texte = d.status()
        if self.perdus:
            texte += f" ({self.perdus} blocs audio perdus : processeur trop chargé)"
        self.statut.setText(texte)
        self.b_garder.setEnabled(mode is not None and lignes >= 16)
        self.b_abandonner.setEnabled(mode is not None or self.vue.qimage is not None or d.attente is not None)
        self.b_sauver.setEnabled(self.vue.qimage is not None)

    # --------------------------------------------------------------- images
    def annoncer(self, texte: str) -> None:
        self.message.setText(texte)
        self.message.setVisible(bool(texte))

    def enregistrer(self, img: np.ndarray, mode) -> Path | None:
        nom = time.strftime("sstv_%Y%m%d_%H%M%S_") + mode.name.replace(" ", "")
        if len(img) < mode.height:
            nom += "_partielle"
        q = self._qimage(img)
        for dossier in dict.fromkeys((self.dossier, self.habituel)):   # disque plein ou débranché : dossier habituel
            chemin, k = dossier / f"{nom}.png", 1
            while chemin.exists():
                k += 1
                chemin = dossier / f"{nom}_{k}.png"
            if self._utilisable(dossier) and q.save(str(chemin), "PNG"):
                self.charger_galerie()
                self.annoncer(f"Image enregistrée : {chemin.name}" if dossier == self.dossier else
                              f"Dossier {self.dossier} indisponible, image enregistrée dans {dossier}")
                return chemin
        self.annoncer(f"Image NON enregistrée : écriture impossible dans {self.dossier}")
        return None

    def garder(self) -> None:
        img, _v, lignes, mode, terminees = self.decodeur.instantane(None, vider=False)
        if mode is not None and lignes >= 16:
            self.enregistrer(img[:lignes], mode)

    def abandonner(self) -> None:
        self.ordres.put(("abandonner",))

    def _enregistrer_sous(self) -> None:
        q = self.vue.qimage
        if q is None:
            return
        q = q.copy()
        chemin, _ = QFileDialog.getSaveFileName(self.vue, "Enregistrer l'image SSTV",
                                                str(self.dossier / time.strftime("sstv_%Y%m%d_%H%M%S.png")),
                                                "Images PNG (*.png)", options=QFileDialog.Option.DontUseNativeDialog)
        if chemin:
            if not Path(chemin).suffix:
                chemin += ".png"
            self.annoncer(f"Image enregistrée : {chemin}" if q.save(chemin)
                          else f"Image NON enregistrée : écriture impossible dans {chemin}")
            self.charger_galerie()

    # --------------------------------------------------------------- galerie et dossier
    def charger_galerie(self) -> None:
        self.galerie.clear()
        try:
            images = sorted((p for p in self.dossier.iterdir() if p.suffix.lower() == ".png"),
                            key=lambda p: p.name, reverse=True)
        except OSError:
            images = None
        for p in (images or [])[:VIGNETTES]:
            it = QListWidgetItem(QIcon(vignette(p)), legende(p))
            it.setData(Qt.ItemDataRole.UserRole, str(p))
            it.setToolTip(p.name)
            self.galerie.addItem(it)
        nombre = "introuvable" if images is None else f"{len(images)} image{'s' if len(images) > 1 else ''}"
        self.chemin.setText(f"{nombre}  ·  " + str(self.dossier).replace(str(Path.home()), "~", 1))
        self.chemin.setToolTip(str(self.dossier))
        self._maj_boutons()

    def _maj_boutons(self) -> None:
        choisie = bool(self.galerie.selectedItems())
        self.b_copier.setEnabled(choisie)
        self.b_corbeille.setEnabled(choisie)
        self.b_habituel.setEnabled(self.dossier != self.habituel)

    def _choisie(self) -> str | None:
        choix = self.galerie.selectedItems()
        return choix[0].data(Qt.ItemDataRole.UserRole) if choix else None

    def copier(self) -> None:
        if chemin := self._choisie():
            QApplication.clipboard().setImage(QImage(chemin))
            self.annoncer("Image copiée.")

    def jeter(self) -> None:
        """À la corbeille du bureau (récupérable), jamais d'effacement définitif."""
        chemin = self._choisie()
        if not chemin:
            return
        if Path(chemin).exists() and not QFile(chemin).moveToTrash():
            self.annoncer(f"Mise à la corbeille impossible : {Path(chemin).name}")
            return
        self.charger_galerie()
        self.annoncer(f"À la corbeille : {Path(chemin).name}")

    @staticmethod
    def _utilisable(dossier: Path) -> bool:
        return dossier.is_dir() and os.access(dossier, os.W_OK | os.X_OK)

    @staticmethod
    def _ouvrir(chemin) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(chemin)))

    def _choisir_dossier(self) -> None:
        depart = self.dossier if self.dossier.is_dir() else self.habituel
        choix = QFileDialog.getExistingDirectory(self.vue, "Dossier des images SSTV", str(depart),
                                                 QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontUseNativeDialog)
        if choix:
            self.changer_dossier(Path(choix))

    def changer_dossier(self, dossier: Path) -> None:
        """Les images déjà reçues restent où elles sont ; les prochaines vont dans dossier."""
        if not self._utilisable(dossier):
            self.annoncer(f"Écriture impossible dans {dossier} : dossier inchangé.")
            return
        self.dossier = dossier
        self._garder_option("dossier", "" if dossier == self.habituel else str(dossier))
        self.charger_galerie()
        self.annoncer(f"Images enregistrées désormais dans {dossier}")

    def _garder_option(self, cle: str, valeur) -> None:
        self.options[cle] = valeur
        try:
            self.fichier.write_text(json.dumps(self.options, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def arreter(self) -> None:
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
        self.fin.set()
        self.fil.join(timeout=1)
