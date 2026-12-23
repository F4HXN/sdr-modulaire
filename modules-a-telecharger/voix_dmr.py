# SPDX-License-Identifier: MIT AND GPL-2.0-or-later
# (module : MIT ; vocodeur mbelib-neo embarqué en fin de fichier : GPL-2.0-or-later)
"""Voix DMR pour SDR Modulaire : écoute des appels DMR (relais et direct) avec la voix.

Sur la fréquence du VFO, quel que soit le mode : la voix AMBE+2 des appels est décodée et jouée
(sortie son à part, le son du récepteur peut être coupé pendant ce temps), avec le choix du slot
et du groupe (TG) écoutés, le volume et le timbre. Le journal des appels donne slot, color code,
groupe ou appel privé, ID et alias de l'appelant, durée ; un clic sur l'ID ou l'alias ouvre la
fiche RadioID.net de l'appelant. Les appels chiffrés sont signalés et restent muets.

Décodeur repris du Récepteur DMR (dmr.py 1.8, F4HXN) : synchro par corrélation, suivi des deux
slots, burst A cherché à ±8 symboles pendant un appel, LC (en-tête et LC intégré), alias.

Vocodeur (chargé au démarrage) :
  - mbelib-neo (bits « souples », meilleure voix) est embarqué pour Linux x86-64 : rien à installer. Il est
    déposé dans ~/.config/sdr-modulaire/lib/ au premier démarrage, et son empreinte est vérifiée ;
  - une libmbe-neo.so placée à côté du module ou dans ce dossier passe avant (autres processeurs) ;
  - à défaut la libmbe du système (mbelib : paquet ou compilation de github.com/szechyjs/mbelib).
mbelib-neo est sous licence GPL ; le vocodeur AMBE+2 peut être couvert par des brevets selon les pays.
"""

from __future__ import annotations

import base64
import collections
import ctypes
import hashlib
import json
import lzma
import os
import platform
import queue
import sys
import threading
import time

import numpy as np
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QGridLayout, QHBoxLayout,
                               QHeaderView, QLabel, QPushButton, QSizePolicy, QSlider,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from sdrmod.audio import Anneau
from sdrmod.dsp import Decimateur, NCO, plan_decimation
from sdrmod.modules import DOSSIER_CONFIG, Module

CHEMINS_NEO = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "libmbe-neo.so"),
               str(DOSSIER_CONFIG / "lib" / "libmbe-neo.so")]
FICHIER_EMBARQUE = DOSSIER_CONFIG / "lib" / "libmbe-neo-integree.so"

# ======================================================================= décodeur (dmr.py 1.8)
SPS = 10                    # échantillons par symbole à 48 kHz
FRAME = 2880                # 60 ms : deux bursts d'un même slot
TAIL = 80 * SPS             # échantillons nécessaires après le début de la synchro
HEAD = 68 * SPS             # … et avant (54 symboles + 12 de CACH + marge)
TOL = 8 * SPS               # décalage admis du burst A pendant un appel (±8 symboles)
DIBIT = {1: 3, 0: 1, 2: -1, 3: -3}


def _pattern(hexa):
    v = int(hexa, 16)
    return np.array([DIBIT[(v >> (46 - 2 * i)) & 3] for i in range(24)], np.float32)


# synchros « voix » ; la synchro « données » est la même, inversée
SYNCS = [('relais', _pattern('755FD7DF75F7')), ('mobile', _pattern('7F7D5DD57DFD')),
         ('direct slot 1', _pattern('5D577F7757FF')),
         ('direct slot 2', _pattern('7DFFD5F55D5F'))]
_PM = np.array([p.mean() for _, p in SYNCS], np.float32)
_PC = np.array([p - p.mean() for _, p in SYNCS], np.float32)
_PV = (_PC ** 2).sum(axis=1)

TYPES = {0: 'en-tête chiffrement', 1: 'début d\'appel', 2: 'fin d\'appel', 3: 'signalisation',
         4: 'signalisation', 5: 'signalisation', 6: 'données', 7: 'données',
         8: 'données', 9: 'repos', 10: 'données'}


def rrc(alpha=0.2, span=8):
    t = np.arange(-span * SPS // 2, span * SPS // 2 + 1) / SPS
    h = np.empty(len(t))
    for i, x in enumerate(t):
        if abs(x) < 1e-9:
            h[i] = 1 - alpha + 4 * alpha / np.pi
        elif abs(abs(x) - 1 / (4 * alpha)) < 1e-9:
            h[i] = alpha / np.sqrt(2) * ((1 + 2 / np.pi) * np.sin(np.pi / (4 * alpha))
                                         + (1 - 2 / np.pi) * np.cos(np.pi / (4 * alpha)))
        else:
            h[i] = (np.sin(np.pi * x * (1 - alpha))
                    + 4 * alpha * x * np.cos(np.pi * x * (1 + alpha))) \
                / (np.pi * x * (1 - (4 * alpha * x) ** 2))
    return (h / h.sum()).astype(np.float32)


# ---------------------------------------------------------------- codes ---

def _cyclic(k, poly, deg):
    """Mots [k données | deg contrôle | parité] d'un code cyclique raccourci."""
    out = np.zeros((1 << k, k + deg + 1), np.uint8)
    for d in range(1 << k):
        r = d << deg
        for b in range(k + deg - 1, deg - 1, -1):
            if r >> b & 1:
                r ^= poly << (b - deg)
        w = (d << deg) | r
        w = (w << 1) | (bin(w).count('1') & 1)
        out[d] = [(w >> (k + deg - i)) & 1 for i in range(k + deg + 1)]
    return out


GOLAY20 = _cyclic(8, 0xC75, 11)         # type de slot (20,8)
QR16 = _cyclic(7, 0x139, 8)             # EMB (16,7)


def nearest(table, bits):
    d = (table != np.asarray(bits, np.uint8)).sum(axis=1)
    i = int(d.argmin())
    return i, int(d[i])


def _hmat(eqs, k):
    """Équations de parité -> matrice de contrôle (une ligne par équation)."""
    h = np.zeros((len(eqs), k + len(eqs)), np.uint8)
    for i, e in enumerate(eqs):
        h[i, list(e)] = 1
        h[i, k + i] = 1
    return h


_E15 = [(0, 1, 2, 3, 5, 7, 8), (1, 2, 3, 4, 6, 8, 9), (2, 3, 4, 5, 7, 9, 10),
        (0, 1, 2, 4, 6, 7, 10)]
H15 = _hmat(_E15, 11)
H16 = _hmat(_E15 + [(0, 2, 5, 6, 8, 9, 10)], 11)
H13 = _hmat([(0, 1, 3, 5, 6), (0, 1, 2, 4, 6, 7), (0, 1, 2, 3, 5, 7, 8),
             (0, 2, 4, 5, 8)], 9)


def hamming(h, w):
    """Corrige au plus un bit de w sur place ; False si incorrigeable."""
    s = h @ w & 1
    if not s.any():
        return True
    m = np.flatnonzero((h.T == s).all(axis=1))
    if len(m) == 0:
        return False
    w[m[0]] ^= 1
    return True


_BPTC = np.arange(196) * 181 % 196


def bptc196(raw):
    """196 bits reçus -> 96 bits utiles, ou None."""
    m = np.asarray(raw, np.uint8)[_BPTC][1:].reshape(13, 15).copy()
    for _ in range(4):
        before = m.copy()
        for c in range(15):
            hamming(H13, m[:, c])
        for r in range(9):
            hamming(H15, m[r])
        if (before == m).all():
            break
    if (H15 @ m[:9].T & 1).any() or (H13 @ m & 1).any():
        return None
    return np.concatenate((m[0, 3:11], m[1:9, :11].ravel()))


def to_bytes(bits):
    return np.packbits(np.asarray(bits, np.uint8)).tobytes()


_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _EXP[_i + 255] = _x
    _LOG[_x] = _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)


def rs129_ok(cw):
    """Reed-Solomon (12,9) : syndromes nuls en alpha^1..3."""
    for r in (1, 2, 3):
        s = 0
        for b in cw:
            s = (_EXP[_LOG[s] + r] if s else 0) ^ b
        if s:
            return False
    return True


_EPOS = []
_b = 0
for _i in range(128):
    _EPOS.append(_b)
    _b += 16
    if _b > 127:
        _b -= 127


def embedded_lc(raw):
    """4 fragments de 32 bits -> LC de 9 octets, ou None."""
    m = np.zeros(128, np.uint8)
    m[_EPOS] = raw
    m = m.reshape(8, 16)
    for r in range(7):
        if not hamming(H16, m[r]):
            return None
    if (m.sum(axis=0) & 1).sum() > 1:       # une erreur dans la ligne de parité : sans effet
        return None
    lc = to_bytes(np.concatenate((m[0, :11], m[1, :11], m[2:7, :10].ravel())))
    crc = int(''.join(str(int(b)) for b in m[2:7, 10]), 2)
    return lc if sum(lc) % 31 == crc else None


_TACT = [0, 4, 8, 12, 14, 18, 22]
H74 = np.array([[1, 1, 1, 0, 1, 0, 0], [0, 1, 1, 1, 0, 1, 0], [1, 1, 0, 1, 0, 0, 1]], np.uint8)

# ------------------------------------------------------------- vocodeur ---

_W = [0, 1] * 11 + [0, 2] * 7
_X = [23, 10, 22, 9, 21, 8, 20, 7, 19, 6, 18, 5, 17, 4, 16, 3, 15, 2, 14, 1, 13, 0,
      12, 10, 11, 9, 10, 8, 9, 7, 8, 6, 7, 5, 6, 4]
_Y = [0, 2] * 4 + [0, 3] * 2 + [1, 3] * 12
_Z = [5, 3, 4, 2, 3, 1, 2, 0, 1, 13, 0, 12, 22, 11, 21, 10, 20, 9, 19, 8, 18, 7, 17, 6,
      16, 5, 15, 4, 14, 3, 13, 2, 12, 1, 11, 0]
_HI = np.array(_W) * 24 + np.array(_X)      # place du bit fort de chaque dibit
_LO = np.array(_Y) * 24 + np.array(_Z)      # place du bit faible
_mbe = None


def vocodeur_embarque():
    """Chemin de la bibliothèque embarquée, déposée au besoin ; None si elle n'est pas faite pour ce PC."""
    if not sys.platform.startswith("linux") or platform.machine() != "x86_64" or sys.maxsize < 2**32:
        return None
    def bon(donnees):
        return hashlib.sha256(donnees).hexdigest() == VOCODEUR_SHA256
    try:
        if FICHIER_EMBARQUE.is_file() and bon(FICHIER_EMBARQUE.read_bytes()):
            return str(FICHIER_EMBARQUE)
        donnees = lzma.decompress(base64.b85decode(VOCODEUR))
        if not bon(donnees):
            return None
        FICHIER_EMBARQUE.parent.mkdir(parents=True, exist_ok=True)
        provisoire = FICHIER_EMBARQUE.with_name(f"{FICHIER_EMBARQUE.name}.{os.getpid()}")
        provisoire.write_bytes(donnees)
        os.replace(provisoire, FICHIER_EMBARQUE)
        return str(FICHIER_EMBARQUE)
    except (OSError, ValueError, lzma.LZMAError):
        return None


def ouvrir_neo():
    """Première bibliothèque mbelib-neo qui se charge : celle de l'utilisateur, puis celle du module."""
    for chemin in (*CHEMINS_NEO, vocodeur_embarque):
        chemin = chemin() if callable(chemin) else chemin
        if chemin and os.path.exists(chemin):
            try:
                return ctypes.CDLL(chemin)
            except OSError:
                pass
    return None


def load_mbe():
    """mbelib-neo (bits souples) si possible, sinon la libmbe du système (mbelib classique). OSError si aucune."""
    global _mbe
    if _mbe is None:
        import ctypes.util
        P = ctypes.c_void_p
        lib = ouvrir_neo()
        if lib is not None:
            lib.neo = True
        else:
            name = ctypes.util.find_library('mbe') or 'libmbe.so.1'
            try:
                lib = ctypes.CDLL(name)
            except OSError:
                lib = ctypes.CDLL('/usr/local/lib/libmbe.so.1')
            lib.neo = False
        lib.mbe_initMbeParms.argtypes = [P] * 3
        lib.mbe_initMbeParms.restype = None
        if lib.neo:
            lib.mbe_processAmbe3600x2450SoftFramef.argtypes = [P] * 7
            lib.mbe_processAmbe3600x2450SoftFramef.restype = ctypes.c_int
        else:
            lib.mbe_processAmbe3600x2450Framef.argtypes = [P] * 9 + [ctypes.c_int]
            lib.mbe_processAmbe3600x2450Framef.restype = None
        _mbe = lib
    return _mbe


class Vocoder:
    def __init__(self):
        self.lib = load_mbe()
        self.p = [ctypes.create_string_buffer(8192) for _ in range(3)]
        self.lib.mbe_initMbeParms(*self.p)
        self.out = np.zeros(160, np.float32)
        self.e1, self.e2 = ctypes.c_int(), ctypes.c_int()
        self.es = ctypes.create_string_buffer(256)
        self.d = ctypes.create_string_buffer(64)
        self.env = 0.0
        self.gain = None

    def frame(self, bits72, rel72):
        """72 bits reçus + fiabilité (0-255) -> (160 éch. à 8 kHz, erreurs)."""
        if self.lib.neo:
            sb = np.zeros((96, 2), np.uint8)        # mbe_soft_bit[4][24]
            sb[:, 1] = 255
            sb[_HI, 0], sb[_LO, 0] = bits72[0::2], bits72[1::2]
            sb[_HI, 1], sb[_LO, 1] = rel72[0::2], rel72[1::2]
            e = self.lib.mbe_processAmbe3600x2450SoftFramef(
                self.out.ctypes.data, self.es, sb.ctypes.data, self.d, *self.p)
            if e < 0:
                raise RuntimeError(f'mbelib-neo : code {e}')
            return self._level(np.nan_to_num(self.out) * 7.0), e
        fr = np.zeros(96, np.uint8)
        fr[_HI] = bits72[0::2]
        fr[_LO] = bits72[1::2]
        self.lib.mbe_processAmbe3600x2450Framef(
            self.out.ctypes.data, ctypes.byref(self.e1), ctypes.byref(self.e2),
            self.es, fr.ctypes.data, self.d, *self.p, self.UVQ)
        return self._level(np.nan_to_num(self.out) * 7.0), self.e2.value

    UVQ = 16                    # finesse des sons soufflés (1-64 ; 3 = métallique)
    TARGET = 4500.0             # niveau moyen visé pour la voix

    def _level(self, a):
        """Volume automatique : suit le niveau de la voix (montée 60 ms, descente
        ~2 s), figé dans les silences pour ne pas remonter le souffle."""
        r = float(np.sqrt(np.mean(a * a)))
        if r > self.env:
            self.env += (r - self.env) * (0.3 if self.env else 1.0)
        elif r > self.env * 0.1:
            self.env += (r - self.env) * 0.01
        want = min(12.0, self.TARGET / max(self.env * 0.6, 50.0))
        old = min(want, 3.0) if self.gain is None else self.gain
        self.gain = old + (want - old) * 0.3
        return a * np.linspace(old, self.gain, 160)


class Limiter:
    """Limiteur à anticipation : le volume baisse en douceur (±10 ms) autour des
    crêtes au lieu d'écraser l'onde. Retard : 22 ms. Blocs multiples de 48."""
    MAX, B, C = 28_000.0, 48, 22

    def __init__(self):
        self.tail = np.zeros(2 * self.C * self.B, np.float32)
        h = np.hanning(23)[1:-1]
        self.h = h / h.sum()

    def process(self, x):
        b = np.concatenate((self.tail, x))
        self.tail = b[-len(self.tail):]
        pk = np.abs(b).reshape(-1, self.B).max(axis=1)
        g = np.minimum(1.0, self.MAX / np.maximum(pk, 1.0))
        m = np.lib.stride_tricks.sliding_window_view(g, 23).min(axis=1)     # ±11 blocs
        s = np.convolve(m, self.h, 'valid')         # lissé, centré sur les blocs 21…
        n = len(x)
        pos = (np.arange(n) + 0.5) / self.B - 0.5 + self.C - 21
        y = b[self.C * self.B:self.C * self.B + n]
        return y * np.interp(pos, np.arange(len(s)), s)


# timbre : points (Hz, dB) de la réponse du filtre de sortie
TIMBRES = {
    'Clair': [(0, -60), (100, -30), (220, 0), (3400, 0), (3700, -70)],
    'Normal': [(0, -60), (80, -30), (180, 0), (1500, 0), (2500, -3), (3200, -5), (3650, -70)],
    'Doux': [(0, -60), (70, -30), (150, 0), (1200, 0), (2200, -5), (3000, -8), (3600, -70)],
    'Très doux': [(0, -60), (70, -30), (150, 0), (1000, 0), (2000, -8), (2800, -14),
                  (3400, -70)],
}


def tone_filter(name):
    """Interpolation 8 -> 48 kHz (481 coefficients) avec la réponse du timbre."""
    f = np.fft.rfftfreq(9600, 1 / 48_000)
    p = TIMBRES[name]
    db = np.interp(f, [x[0] for x in p], [x[1] for x in p], right=-120)
    h = np.roll(np.fft.irfft(10 ** (db / 20)), 240)[:481] * np.hamming(481)
    return (h * 6).astype(np.float32)


# ------------------------------------------------------------- décodeur ---

class Track:
    """Un slot temporel : sa cadence, son niveau et l'appel en cours."""

    def __init__(self, t):
        self.t = t                      # début de la dernière synchro / burst
        self.dc, self.k = 0.0, 1.0
        self.kind = 0
        self.vote = 0                   # slot d'après la CACH (relais) : <0 = 1, >0 = 2
        self.next = None                # burst de voix attendu
        self.n = 0                      # rang dans la superframe (0 = A … 5 = F)
        self.cc = None
        self.end()

    def end(self):
        self.next = None
        self.ok = False                 # voix confirmée (EMB valide)
        self.missed = 0
        self.frames = 0
        self.lc = None                  # (groupe ?, destination, source)
        self.crypt = False
        self.crypt_lc = None            # bit « chiffré » du dernier LC lu (contrôlé)
        self.pi = 0
        self.bad = 0
        self.emb = []
        self.raws = []                  # 3 derniers LC bruts (vote majoritaire)
        self.alias = {}
        self.alias_txt = ''
        self.voc = None
        self.rec = None                 # ligne du journal des appels
        self.ccs = collections.Counter()    # codes couleur lus (le plus fréquent compte)
        self.t_start = 0

    def maj_crypt(self):
        """Le LC (code correcteur et somme de contrôle) fait foi ; sans LC, le bit
        PI des EMB confirmé sur plusieurs bursts. Revu à chaque burst : un burst
        abîmé ne rend plus muet tout le reste d'un long appel."""
        self.crypt = self.crypt_lc if self.crypt_lc is not None else self.pi >= 3

    def slot(self):
        if self.kind == 0:
            return 0 if self.vote == 0 else (2 if self.vote > 0 else 1)
        return {2: 1, 3: 2}.get(self.kind, 0)


class DmrDecoder:
    THR = 0.87                          # corrélation minimale d'une synchro

    def __init__(self, on_audio):
        self.on_audio = on_audio        # reçoit la voix à 48 kHz (float, ±30 000)
        self.h = rrc()
        self.tones = {k: tone_filter(k) for k in TIMBRES}
        self.tone = 'Doux'
        self.slot_sel = 0               # 0 = tous, 1, 2
        self.tg_sel = 0                 # 0 = tous les groupes, sinon n° du TG écouté
        self.scan_sel = None            # Scan TG du module Mémoires : [(slot, TG), …] (0 = tous), sinon None
        self.freq = 0                   # fréquence écoutée (notée dans le journal)
        self.log = collections.deque(maxlen=300)    # appels, gardés après reset()
        self.log_n = 0
        self.reset()

    def reset(self):
        self.fh = np.zeros(len(self.h) - 1, np.float32)
        self.buf = np.zeros(HEAD, np.float32)
        self.base = -HEAD               # indice absolu de buf[0]
        self.scan = 0                   # synchros cherchées jusqu'ici
        self.tracks = []
        self.playing = None
        self.up_tail = np.zeros(480, np.float32)
        self.lim = Limiter()
        self.sync_t = 0.0
        self.voice_t = 0.0              # dernière voix envoyée aux haut-parleurs
        self.info = ''                  # « Slot 1 · CC 1 · voix »
        self.call = ''                  # dernier appel
        self.ecart_hz = 0.0             # écart de fréquence du signal (Hz, moyenne)
        self.ecart_t = 0.0              # dernière mesure (0 = aucune)
        self.stats = {'sync': 0, 'voix': 0, 'err': 0, 'lc': 0, 'types': {}}

    # -- signal -------------------------------------------------------------
    def process(self, hz):
        x = np.concatenate((self.fh, np.asarray(hz, np.float32)))
        # les claquements du bruit FM écraseraient le filtre : on borne
        x = np.clip(x, -6000, 6000)
        self.fh = x[-(len(self.h) - 1):]
        self.buf = np.concatenate((self.buf, np.convolve(x, self.h, 'valid')))
        end = self.base + len(self.buf) - TAIL      # bursts complets avant cet indice
        if end - self.scan < SPS * 2:
            return
        ev = self._find(self.scan, end - SPS)
        self.scan = end - SPS
        while True:
            tr = min((k for k in self.tracks if k.next is not None),
                     key=lambda k: k.next, default=None)
            te = tr.next if tr else 1 << 62
            tol = self._tol(tr)
            if ev and ev[0][0] <= te + tol:
                e = ev.pop(0)
                if e[0] >= te - tol:
                    self._sync(e, tr)
                else:
                    self._sync(e, None)
            elif te + tol < self.scan - SPS:
                self._follow(tr)
            else:
                break
        self.tracks = [k for k in self.tracks if k.next is not None
                       or self.scan - k.t < 48_000]
        drop = self.scan - SPS * 4 - HEAD - 3 * TOL - self.base
        if drop > 0:
            self.buf = self.buf[drop:]
            self.base += drop

    @staticmethod
    def _tol(tr):
        """Écart admis entre une synchro et la place attendue du burst de voix."""
        return TOL if tr is not None and tr.ok and tr.n == 0 else SPS // 2

    def _corr(self, a, b):
        """Corrélation normalisée avec les 4 synchros, pour t dans [a, b[."""
        i = np.arange(a, b)[:, None] - self.base + np.arange(24) * SPS
        m = self.buf[i]
        mu = m.mean(axis=1)
        sd = np.sqrt(((m - mu[:, None]) ** 2).sum(axis=1)) + 1e-6
        cov = m @ _PC.T
        return cov / (sd[:, None] * np.sqrt(_PV)), cov / _PV, mu

    def _find(self, a, b):
        r, k, mu = self._corr(a - SPS // 2, b + SPS // 2)
        q = np.abs(r)
        best = q.max(axis=1)
        out = []
        for j in np.flatnonzero(best >= self.THR):
            lo, hi = max(0, j - SPS // 2), j + SPS // 2 + 1
            if not SPS // 2 <= j < len(best) - SPS // 2 or j != lo + int(best[lo:hi].argmax()):
                continue
            c = int(q[j].argmax())
            g = float(k[j, c])
            if not 250 <= abs(g) <= 1200:           # ±1944 Hz -> 648 Hz par unité
                continue
            out.append((int(a - SPS // 2 + j), c, float(r[j, c]), abs(g),
                        float(mu[j]) - g * float(_PM[c])))
        return out

    def _symbols(self, tr, t, first, n, soft=False):
        i = t - self.base + (first + np.arange(n)) * SPS
        s = (self.buf[i] - tr.dc) / tr.k
        bits = np.empty(2 * n, np.uint8)
        bits[0::2] = s < 0
        m = np.abs(s)
        bits[1::2] = m > 2
        if not soft:
            return bits
        rel = np.empty(2 * n, np.uint8)             # distance au seuil de décision
        rel[0::2] = np.clip(m * 128, 0, 255)
        rel[1::2] = np.clip(np.abs(m - 2) * 128, 0, 255)
        return bits, rel

    # -- bursts -------------------------------------------------------------
    def _sync(self, e, tr):
        t, kind, r, k, dc = e
        if tr is None:
            for x in self.tracks:
                d = (t - x.t + FRAME // 2) % FRAME - FRAME // 2
                if abs(d) <= self._tol(x) + 1:
                    tr = x
                    break
        if tr is None:
            # fausse synchro au milieu d'un appel déjà suivi : ignorée
            if any(x.next is not None and x.ok for x in self.tracks) and abs(r) < 0.93:
                return
            tr = Track(t)
            fresh = True
        else:
            fresh = False
            if tr.next is not None and tr.ok and tr.n and abs(r) < 0.95:
                if abs(t - tr.next) <= self._tol(tr):
                    self._follow(tr)                # burst B-F : ce n'est pas une synchro
                return
        old = (tr.t, tr.kind, tr.k, tr.dc)
        tr.t, tr.kind, tr.k, tr.dc = t, kind, k, dc
        if r > 0:                                   # voix : burst A
            self._cach(tr, t)
            tr.n = 0
            tr.missed = 0
            if tr.voc is None:
                tr.voc = Vocoder()
                tr.t_start = t
            tr.emb = []
            if fresh:
                self.tracks.append(tr)
            self._voice(tr, t)
            return
        bits = self._symbols(tr, t, -5, 5), self._symbols(tr, t, 24, 5)
        v, d = nearest(GOLAY20, np.concatenate(bits))
        if d > 2:                                   # fausse synchro
            if not fresh:
                tr.t, tr.kind, tr.k, tr.dc = old
            return
        self._cach(tr, t)
        if fresh:
            self.tracks.append(tr)
        self._data(tr, t, v >> 4, v & 15)

    def _cach(self, tr, t):
        if tr.kind != 0:
            return
        c = self._symbols(tr, t, -66, 12)[_TACT]
        if not (H74 @ c & 1).any():
            tr.vote = max(-4, min(4, tr.vote + (1 if c[1] else -1)))

    def _seen(self, tr, what):
        self.stats['sync'] += 1
        self.sync_t = time.time()
        # écart de fréquence : composante continue du discriminateur (Hz)
        if self.sync_t - self.ecart_t > 2:
            self.ecart_hz = tr.dc
        else:
            self.ecart_hz += (tr.dc - self.ecart_hz) * 0.1
        self.ecart_t = self.sync_t
        s = tr.slot()
        parts = ['DMR', f'slot {s}' if s else '', f'CC {tr.cc}' if tr.cc is not None else '',
                 what]
        # un slot au repos ne cache pas l'appel suivi sur l'autre slot
        if self.playing is None or tr is self.playing:
            self.info = ' · '.join(p for p in parts if p)

    def _data(self, tr, t, cc, typ):
        tr.cc = cc
        self.stats['types'][typ] = self.stats['types'].get(typ, 0) + 1
        if typ == 1 and (tr.ok or tr.voc):          # nouvel appel
            self._stop(tr)
        if typ in (1, 2):
            raw = np.concatenate((self._symbols(tr, t, -54, 49), self._symbols(tr, t, 29, 49)))
            b = bptc196(raw)
            if b is not None:
                cw = bytearray(to_bytes(b))
                for i in (9, 10, 11):
                    cw[i] ^= 0x96 if typ == 1 else 0x99
                if rs129_ok(cw):
                    self._lc(tr, bytes(cw[:9]))
        elif typ == 0:                              # en-tête de chiffrement
            tr.pi = 5
            tr.maj_crypt()
        if typ not in (0, 1):                       # fin d'appel, repos, données
            self._stop(tr)
        self._seen(tr, TYPES.get(typ, 'réservé'))

    def _stop(self, tr):
        tr.end()
        if self.playing is tr:
            self.playing = None

    def _follow(self, tr):
        """Burst de voix attendu, sans synchro détectée."""
        t = tr.next
        if tr.n == 0:                               # la synchro A aurait dû être là
            tr.missed += 1
            a = TOL if tr.ok else 0                 # synchro trop faible pour _find :
            r, _, _ = self._corr(t - a, t + a + 1)  # la plus forte à ±8 symboles
            j = int(np.argmax(r[:, tr.kind]))
            if tr.missed > 2 or r[j, tr.kind] < 0.5:
                self._stop(tr)
                return
            if r[j, tr.kind] >= 0.8:                # synchro nette : pas manquée
                tr.missed = 0
            t = tr.next = t - a + j
            tr.emb = []
        tr.t = t
        self._cach(tr, t)
        self._voice(tr, t)

    def _voice(self, tr, t):
        n = tr.n
        if n:                                       # EMB : code couleur + fragment de LC
            mid = self._symbols(tr, t, 0, 24)
            v, d = nearest(QR16, np.concatenate((mid[:8], mid[40:])))
            good = d <= 2
            if good:
                tr.ccs[v >> 3] += 1         # un burst abîmé peut donner un faux CC
                tr.cc = tr.ccs.most_common(1)[0][0]
                # bit « chiffré » confirmé sur plusieurs bursts (un burst abîmé
                # peut passer pour un EMB valide)
                tr.pi = min(5, tr.pi + 1) if v >> 2 & 1 else max(0, tr.pi - 1)
                tr.maj_crypt()
                tr.ok = True
                tr.bad = 0
            else:
                tr.bad += 1
                if not tr.ok or tr.bad > 8:         # fausse synchro ou signal perdu
                    self._stop(tr)
                    return
            if n <= 4:
                tr.emb.append(mid[8:40])
                if n == 4 and len(tr.emb) == 4:
                    raw = np.concatenate(tr.emb)
                    tr.raws = tr.raws[-2:] + [raw]
                    lc = embedded_lc(raw)
                    if lc is None and len(tr.raws) == 3:
                        lc = embedded_lc((sum(r.astype(int) for r in tr.raws) >= 2)
                                         .astype(np.uint8))
                    if lc:
                        self._lc(tr, lc)
        b1, r1 = self._symbols(tr, t, -54, 54, True)
        b2, r2 = self._symbols(tr, t, 24, 54, True)
        pay, rel = np.concatenate((b1, b2)), np.concatenate((r1, r2))
        tr.next = t + FRAME
        tr.n = (n + 1) % 6
        tr.frames += 1
        if not tr.ok:
            return
        self._seen(tr, 'CHIFFRÉ' if tr.crypt else 'voix')
        self._note(tr)
        pcm = []
        for i in range(3):
            a, e = tr.voc.frame(pay[72 * i:72 * i + 72], rel[72 * i:72 * i + 72])
            self.stats['voix'] += 1
            self.stats['err'] += e
            pcm.append(a)
        # muet tant qu'on ignore si l'appel est chiffré (LC : 0,3 s au plus, en
        # arrivant au milieu d'un appel), sauf LC illisible depuis 2 superframes
        if tr.crypt or (tr.lc is None and tr.frames < 12):
            return
        s = tr.slot()
        if not self._wanted(tr, s):
            if self.playing is tr:
                self.playing = None
            return
        if self.playing is None or self.playing.next is None:
            self.playing = tr
        if self.playing is tr:                      # un seul appel à la fois
            self._play(np.concatenate(pcm))

    def _wanted(self, tr, s):
        """Slot et groupe choisis. Avec un TG choisi, la voix reste muette tant que
        le groupe de l'appel n'est pas lu (en-tête ou LC des bursts)."""
        if self.scan_sel:               # Scan TG : l'appel passe s'il correspond à l'un des couples
            return any((not sl or not s or s == sl) and (not tg or (tr.lc is not None and tr.lc[0] and tr.lc[1] == tg))
                       for sl, tg in self.scan_sel)
        if self.slot_sel and s and s != self.slot_sel:
            return False
        if self.tg_sel and (tr.lc is None or not tr.lc[0] or tr.lc[1] != self.tg_sel):
            return False
        return True

    def _note(self, tr):
        """Journal : une ligne par appel, complétée au fil des bursts."""
        if tr.rec is None:
            if tr.lc is None and tr.frames < 12:    # peut être une fausse synchro
                return
            self.log_n += 1
            tr.rec = {'n': self.log_n, 't': time.time() - tr.frames * 0.06,
                      'freq': self.freq}
            self.log.append(tr.rec)
        grp, dst, src = tr.lc or (None, '', '')
        tr.rec.update(slot=tr.slot() or '', cc='' if tr.cc is None else tr.cc,
                      type={True: 'Groupe', False: 'Privé'}.get(grp, '?'), dst=dst, src=src,
                      alias=tr.alias_txt, dur=tr.frames * 0.06, crypt=tr.crypt,
                      ecoute=not tr.crypt and self._wanted(tr, tr.slot()))

    def _play(self, a):
        z = np.zeros(len(a) * 6, np.float32)
        z[::6] = a
        x = np.concatenate((self.up_tail, z))
        self.up_tail = x[-480:]
        self.voice_t = time.time()
        self.on_audio(self.lim.process(np.convolve(x, self.tones[self.tone], 'valid')))

    def _lc(self, tr, lc):
        self.stats['lc'] += 1
        if lc[0] & 0x80:                            # LC protégé : contenu illisible
            return
        flco, fid = lc[0] & 63, lc[1]
        if flco in (0, 3):                          # voix : groupe / privé
            tr.lc = (flco == 0, int.from_bytes(lc[3:6], 'big'), int.from_bytes(lc[6:9], 'big'))
            tr.crypt_lc = bool(lc[2] & 0x40)
            tr.maj_crypt()
        elif 4 <= flco <= 7 and fid == 0:           # alias de l'appelant
            tr.alias[flco - 4] = lc[2:]
            self._alias(tr)
        else:
            return
        if tr.lc:
            grp, dst, src = tr.lc
            s = tr.slot()
            self.call = ((f'Slot {s} · ' if s else '')
                         + (f'groupe {dst}' if grp else f'privé → {dst}') + f' · ID {src}'
                         + (f' · {tr.alias_txt}' if tr.alias_txt else '')
                         + (' · CHIFFRÉ' if tr.crypt else ''))

    @staticmethod
    def _alias(tr):
        if 0 not in tr.alias:
            return
        raw = b''
        for i in range(4):
            if i not in tr.alias:
                break
            raw += tr.alias[i]
        fmt, n = raw[0] >> 6, raw[0] >> 1 & 31
        if fmt == 0:
            v = ''.join(f'{b:08b}' for b in raw)[7:]
            s = ''.join(chr(int(v[7 * i:7 * i + 7], 2)) for i in range(min(n, len(v) // 7)))
        elif fmt == 3:
            s = raw[1:1 + 2 * n].decode('utf-16-be', 'ignore')
        else:
            s = raw[1:1 + n].decode('latin-1' if fmt == 1 else 'utf-8', 'ignore')
        tr.alias_txt = ''.join(c for c in s if c.isprintable()).strip()


# ======================================================================= sortie son
class SortieVoix:
    """Son continu (sounddevice) : silence quand rien n'attend, réserve de 120 ms ajoutée
    quand le tampon se vide, pour que la voix ne hache pas (comme le Récepteur DMR)."""

    def __init__(self):
        self.anneau = Anneau(TAUX)
        self.verrou = threading.Lock()
        self.volume = 1.0
        self.flux = None
        self.erreur = ""

    def ouvrir(self):
        try:
            import sounddevice as sd
            flux = sd.OutputStream(samplerate=TAUX, channels=1, dtype="float32",
                                   blocksize=960, callback=self._rappel)
            flux.start()
            self.flux = flux
        except Exception as e:          # pas de carte son : le journal marche quand même
            self.erreur = f"Son indisponible : {e}"

    def fermer(self):
        if self.flux is not None:
            self.flux.close()
            self.flux = None

    def attente(self) -> int:
        with self.verrou:
            return self.anneau.n

    def ecrire(self, voix: np.ndarray):
        with self.verrou:
            if self.anneau.n < 400:
                self.anneau.ecrire(np.zeros(5760, np.float32))
            self.anneau.ecrire((voix / 32768.0).astype(np.float32))
            if self.anneau.n > TAUX // 2:
                self.anneau.jeter(self.anneau.n - TAUX // 4)

    def _rappel(self, sortie, n, _temps, _statut):
        with self.verrou:
            sortie[:, 0] = np.clip(self.anneau.lire(n) * self.volume, -1, 1)


# ======================================================================= module
TAUX = 48_000
COLONNES = ("Heure", "Slot", "CC", "TG / vers", "ID", "Alias", "Durée", "État")
C_ID, C_ALIAS = 4, 5
ROUGE, GRIS = QColor("#ff8a65"), QColor("gray")


class VoixDMR(Module):
    nom = "Voix DMR"
    description = ("Voix des appels DMR (relais et direct) sur la fréquence du VFO : choix du slot et du "
                   "groupe (TG), volume, timbre, journal des appels avec fiche RadioID.net. Vocodeur "
                   "intégré (Linux 64 bits), rien à installer.")

    # ------------------------------------------------------------- démarrage
    def demarrer(self) -> None:
        self.fichier = self.ctx.dossier_donnees("voix_dmr") / "reglages.json"
        try:
            self.reg = json.loads(self.fichier.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.reg = {}
        self.reg = {"slot": 0, "tg": 0, "volume": 50, "timbre": "Doux", "couper": True,
                    "tgs": [], **self.reg}
        self.vocodeur = ""
        try:
            lib = load_mbe()
            self.vocodeur = "mbelib-neo" if lib.neo else "mbelib"
        except OSError:
            self.vocodeur = None
        self.dmr = DmrDecoder(self._voix)
        self.dmr.slot_sel = int(self.reg["slot"])
        self.dmr.tg_sel = int(self.reg["tg"])
        self.dmr.tone = self.reg["timbre"] if self.reg["timbre"] in TIMBRES else "Doux"
        self.sortie = SortieVoix()
        self.sortie.volume = self.reg["volume"] / 50
        self.sortie.ouvrir()
        self.frequence = self.ctx.frequence()
        self.blocs: queue.Queue = queue.Queue(maxsize=64)
        self.etat = {"couvert": False, "perdus": 0, "calcul": 0.0, "instant": 0.0}
        self.lignes: dict[int, int] = {}
        self.durees: dict[int, tuple] = {}      # appel : (durée, instant du dernier changement, 0 une fois publié)
        self.muet_avant = None
        self._actif = True
        if self.vocodeur:
            self._fil = threading.Thread(target=self._boucle, name="voix-dmr", daemon=True)
            self._fil.start()
            self.abonner("iq", self._sur_iq)
            self.abonner("vfo", self._sur_vfo)
        self._couper(self.reg["couper"])

    def arreter(self) -> None:
        self._actif = False
        try:
            self.blocs.put_nowait(None)
        except queue.Full:
            pass
        self.sortie.fermer()
        self._couper(False)
        self._enregistrer()

    def _enregistrer(self) -> None:
        try:
            self.fichier.write_text(json.dumps(self.reg, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _couper(self, oui: bool) -> None:
        """Coupe le son du récepteur (bouton Muet) pendant l'écoute DMR, le rétablit ensuite."""
        f = getattr(self.ctx, "_fenetre", None)
        b = getattr(f, "b_muet", None)
        if b is None:
            return
        if oui and self.muet_avant is None:
            self.muet_avant = b.isChecked()
            b.setChecked(True)
        elif not oui and self.muet_avant is not None:
            b.setChecked(self.muet_avant)
            self.muet_avant = None

    # ------------------------------------------------------------- traitement (fils)
    def _sur_vfo(self, f: float, _mode: str) -> None:
        self.frequence = f

    def _sur_iq(self, iq: np.ndarray, centre: float, taux: int) -> None:
        try:
            self.blocs.put_nowait((iq, centre, taux))
        except queue.Full:
            self.etat["perdus"] += 1

    def _voix(self, y: np.ndarray) -> None:
        self.sortie.ecrire(y)

    def _boucle(self) -> None:
        bande = None
        while self._actif:
            try:
                tache = self.blocs.get(timeout=0.5)
            except queue.Empty:
                continue
            if tache is None:
                break
            iq, centre, taux = tache
            debut = time.perf_counter()
            f = self.frequence
            couvert = abs(f - centre) + 8_000 < 0.42 * taux
            self.etat.update(instant=time.monotonic(), couvert=couvert)
            if not couvert:
                bande = None
                continue
            if bande is None or bande[:2] != (centre, taux):
                d1, d2 = plan_decimation(taux, TAUX)
                inter = taux / d1
                nco = NCO(taux)
                dec1, dec2 = Decimateur(d1, taux, 0.42 * inter), Decimateur(d2, inter, 6_250)
                prec = 0j
                self.dmr.reset()
            if bande is not None and bande[2] != f:
                self.dmr.reset()            # autre fréquence : autre émetteur
            nco.freq = f - centre
            bande = (centre, taux, f)
            self.dmr.freq = f
            canal = dec2.traiter(dec1.traiter(nco.melanger(iq)))
            if not len(canal):
                continue
            z = np.concatenate(([prec], canal))
            prec = canal[-1]
            hz = np.angle(z[1:] * np.conj(z[:-1])) * (TAUX / (2 * np.pi))
            self.dmr.process(hz.astype(np.float32))
            e = self.etat
            e["calcul"] = 0.9 * e["calcul"] + 0.1 * (time.perf_counter() - debut) / (len(iq) / taux)

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)
        self.l_appel = QLabel("—")
        self.l_appel.setWordWrap(True)
        self.l_appel.setStyleSheet("font-size: 14pt; font-weight: bold; color: #ffd54f")
        lay.addWidget(self.l_appel)
        self.l_statut = QLabel("")
        self.l_statut.setWordWrap(True)
        lay.addWidget(self.l_statut)

        g = QGridLayout()
        g.addWidget(QLabel("Slot"), 0, 0)
        self.c_slot = QComboBox()
        self.c_slot.addItems(["Tous", "Slot 1", "Slot 2"])
        self.c_slot.setCurrentIndex(self.dmr.slot_sel)
        self.c_slot.currentIndexChanged.connect(self._slot)
        g.addWidget(self.c_slot, 0, 1)
        g.addWidget(QLabel("TG"), 0, 2)
        self.c_tg = QComboBox()
        self.c_tg.setEditable(True)
        self.c_tg.setToolTip("Groupe écouté : un numéro (tapé puis Entrée, ou choisi), ou Tous")
        self.c_tg.setMinimumWidth(90)
        self._liste_tg()
        self.c_tg.activated.connect(lambda _: self._tg(self.c_tg.currentText()))
        self.c_tg.lineEdit().returnPressed.connect(lambda: self._tg(self.c_tg.currentText()))
        g.addWidget(self.c_tg, 0, 3)
        tous = QPushButton("Tous")
        tous.setToolTip("Écouter tous les groupes")
        tous.clicked.connect(lambda: self._tg("Tous"))
        g.addWidget(tous, 0, 4)
        g.addWidget(QLabel("Volume"), 1, 0)
        self.s_vol = QSlider(Qt.Orientation.Horizontal)
        self.s_vol.setRange(0, 100)
        self.s_vol.setValue(int(self.reg["volume"]))
        self.s_vol.valueChanged.connect(self._volume)
        g.addWidget(self.s_vol, 1, 1)
        g.addWidget(QLabel("Timbre"), 1, 2)
        self.c_tim = QComboBox()
        self.c_tim.addItems(list(TIMBRES))
        self.c_tim.setCurrentText(self.dmr.tone)
        self.c_tim.currentTextChanged.connect(self._timbre)
        g.addWidget(self.c_tim, 1, 3, 1, 2)
        lay.addLayout(g)
        self.k_couper = QCheckBox("Couper le son du récepteur (bouton Muet) pendant l'écoute DMR")
        self.k_couper.setChecked(bool(self.reg["couper"]))
        self.k_couper.toggled.connect(self._basculer_couper)
        lay.addWidget(self.k_couper)

        self.table = QTableWidget(0, len(COLONNES))
        self.table.setHorizontalHeaderLabels(COLONNES)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setMouseTracking(True)
        h = self.table.horizontalHeader()
        for i in range(len(COLONNES)):
            h.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(C_ALIAS, QHeaderView.ResizeMode.Stretch)
        self.table.cellClicked.connect(self._clic)
        self.table.cellDoubleClicked.connect(self._double_clic)
        self.table.cellEntered.connect(self._survol)
        self.table.setMinimumHeight(8 * self.table.fontMetrics().lineSpacing())
        lay.addWidget(self.table, 1)
        bas = QHBoxLayout()
        aide = QLabel("Clic sur l'ID ou l'alias : fiche RadioID.net · double-clic sur un groupe : écouter ce TG")
        aide.setWordWrap(True)
        aide.setStyleSheet("color: gray")
        bas.addWidget(aide, 1)
        effacer = QPushButton("Effacer")
        effacer.clicked.connect(self._effacer)
        bas.addWidget(effacer)
        lay.addLayout(bas)

        self.minuterie = QTimer(w)
        self.minuterie.timeout.connect(self._rafraichir)
        self.minuterie.start(250)
        self._rafraichir()
        return w

    def regler_canal(self, slot: int, tg: int) -> None:
        """Slot (0 = tous, 1, 2) et TG (0 = tous) écoutés, par exemple depuis une mémoire DMR."""
        self.dmr.slot_sel = self.reg["slot"] = int(slot) if int(slot) in (0, 1, 2) else 0
        if hasattr(self, "c_slot"):
            self.c_slot.blockSignals(True)
            self.c_slot.setCurrentIndex(self.dmr.slot_sel)
            self.c_slot.blockSignals(False)
            self._tg(str(int(tg)) if int(tg) else "Tous")
        else:
            self.dmr.tg_sel = self.reg["tg"] = int(tg)
            self._enregistrer()

    def regler_scan(self, paires) -> None:
        """Scan TG du module Mémoires : écoute à la fois tous les couples (slot, TG) donnés (0 = tous) ;
        None ou liste vide : retour au slot et au TG choisis dans le module."""
        self.dmr.scan_sel = [(int(sl or 0), int(tg or 0)) for sl, tg in paires] if paires else None

    def appel_entendu(self):
        """Appel dont la voix sort en ce moment : (slot, TG ou None si appel privé / groupe pas encore lu), sinon None."""
        d = self.dmr
        tr = d.playing
        if tr is None or time.time() - d.voice_t > 0.5:
            return None
        lc = tr.lc
        return tr.slot() or 0, (lc[1] if lc and lc[0] else None)

    def signal_present(self) -> bool:
        """Salves DMR reçues il y a moins d'une demi-seconde."""
        return time.time() - self.dmr.sync_t < 0.5

    def _liste_tg(self) -> None:
        texte = str(self.dmr.tg_sel) if self.dmr.tg_sel else "Tous"
        self.c_tg.blockSignals(True)
        self.c_tg.clear()
        self.c_tg.addItems(["Tous"] + [str(t) for t in self.reg["tgs"]])
        self.c_tg.setCurrentText(texte)
        self.c_tg.blockSignals(False)

    def _slot(self, i: int) -> None:
        self.dmr.slot_sel = self.reg["slot"] = i
        self._enregistrer()

    def _tg(self, texte: str) -> None:
        texte = texte.strip()
        v = int(texte) if texte.isdigit() else 0
        self.dmr.tg_sel = self.reg["tg"] = v
        if v and v not in self.reg["tgs"]:
            self.reg["tgs"] = ([v] + self.reg["tgs"])[:20]
        self._liste_tg()
        self._enregistrer()

    def _volume(self, v: int) -> None:
        self.reg["volume"] = v
        self.sortie.volume = v / 50
        self._enregistrer()

    def _timbre(self, t: str) -> None:
        if t in TIMBRES:
            self.dmr.tone = self.reg["timbre"] = t
            self._enregistrer()

    def _basculer_couper(self, oui: bool) -> None:
        self.reg["couper"] = oui
        self._couper(oui)
        self._enregistrer()

    def _effacer(self) -> None:
        self.dmr.log.clear()
        self.dmr.call = ""
        self.lignes.clear()
        self.table.setRowCount(0)

    def _rec(self, ligne: int) -> dict | None:
        item = self.table.item(ligne, 0)
        n = item.data(Qt.ItemDataRole.UserRole) if item else None
        return next((r for r in list(self.dmr.log) if r["n"] == n), None)

    def _id(self, ligne: int, col: int) -> str | None:
        if col not in (C_ID, C_ALIAS):
            return None
        item = self.table.item(ligne, C_ID)
        t = item.text() if item else ""
        return t if t.isdigit() else None

    def _survol(self, ligne: int, col: int) -> None:
        forme = Qt.CursorShape.PointingHandCursor if self._id(ligne, col) else Qt.CursorShape.ArrowCursor
        self.table.viewport().setCursor(forme)

    def _clic(self, ligne: int, col: int) -> None:
        rid = self._id(ligne, col)
        if rid:
            QDesktopServices.openUrl(QUrl(f"https://radioid.net/database/view?id={rid}"))

    def _double_clic(self, ligne: int, col: int) -> None:
        r = self._rec(ligne)
        if r and r.get("type") == "Groupe" and str(r.get("dst", "")).isdigit():
            self._tg(str(r["dst"]))

    def _rafraichir(self) -> None:
        d, e = self.dmr, self.etat
        if not self.vocodeur:
            self.l_appel.setText("Vocodeur introuvable")
            self.l_statut.setText("Le vocodeur intégré ne convient pas à ce PC. Copier libmbe-neo.so dans ~/.config/sdr-modulaire/lib/ (ou installer "
                                  "la libmbe du système), puis recharger le module.")
            return
        voix = time.time() - d.voice_t < 0.5
        if voix and d.playing is not None and d.playing.lc:
            grp, dst, src = d.playing.lc
            self.l_appel.setText((f"groupe {dst}" if grp else f"privé → {dst}") + f" · ID {src}"
                                 + (f" · {d.playing.alias_txt}" if d.playing.alias_txt else ""))
        elif time.time() - d.sync_t > 2:
            self.l_appel.setText("—")
        filtre = " · ".join(p for p in (f"slot {d.slot_sel}" if d.slot_sel else "",
                                        f"TG {d.tg_sel}" if d.tg_sel else "") if p)
        if time.monotonic() - e["instant"] > 1.5:
            st = "En attente des échantillons du récepteur (démarré ?)"
        elif not e["couvert"]:
            st = "Fréquence du VFO hors de la bande reçue"
        elif time.time() - d.sync_t < 1:
            st = d.info or "Signal DMR"
        else:
            st = "Pas de signal DMR"
        st += f" — voix : {filtre or 'tous les appels'} — {self.vocodeur}"
        if e["perdus"]:
            st += f" — {e['perdus']} blocs perdus"
        st += f" — calcul {e['calcul'] * 100:.0f} %"
        if self.sortie.erreur:
            st += f" — {self.sortie.erreur}"
        self.l_statut.setText(st)
        for r in list(d.log):
            self._ligne(r)
            duree, depuis = self.durees.get(r["n"], (None, 0.0))
            if duree != r.get("dur", 0):
                self.durees[r["n"]] = (r.get("dur", 0), time.monotonic())
            elif depuis and time.monotonic() - depuis > 3:       # appel terminé : publié une fois, complet
                self.durees[r["n"]] = (duree, 0.0)
                self.ctx.bus.publier("decodage", self.nom, {
                    "frequence": int(r.get("freq") or 0), "mode": "DMR", "debut": r["t"], "duree": round(r.get("dur", 0), 1),
                    **{c: r.get(k, "") for c, k in (("slot", "slot"), ("cc", "cc"), ("type", "type"), ("destination", "dst"),
                                                    ("source", "src"), ("alias", "alias"))}, "chiffre": bool(r.get("crypt"))})

    def _ligne(self, r: dict) -> None:
        if r["n"] in self.lignes:
            ligne = len(self.lignes) - 1 - self.lignes[r["n"]]
            if ligne >= self.table.rowCount():
                return
        else:
            self.lignes[r["n"]] = len(self.lignes)
            self.table.insertRow(0)
            ligne = 0
            if self.table.rowCount() > 300:
                self.table.removeRow(self.table.rowCount() - 1)
        etat = "chiffré" if r.get("crypt") else ("écouté" if r.get("ecoute") else "filtré")
        vals = (time.strftime("%H:%M:%S", time.localtime(r["t"])), r.get("slot", ""), r.get("cc", ""),
                r.get("dst", ""), r.get("src", ""), r.get("alias", ""), f"{r.get('dur', 0):.1f} s", etat)
        for col, v in enumerate(vals):
            item = self.table.item(ligne, col)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(ligne, col, item)
            if item.text() != str(v):
                item.setText(str(v))
            if col == 0:
                item.setData(Qt.ItemDataRole.UserRole, r["n"])
            item.setForeground(ROUGE if etat == "chiffré" else GRIS if etat == "filtré"
                               else self.table.palette().text().color())


# ======================================================================= vocodeur embarqué
# mbelib-neo 2.6.13 pour Linux x86-64, GPL-2.0-or-later (PFFFT : licence de type BSD). Sources complètes et
# recette : https://rtl-sdr.fr/sources/vocodeur-dmr-2.6.13.tar.gz
VOCODEUR_SHA256 = "4d23824c97421bda040451581b4b2a5fd550b7bd29cde0086942f7373e9ffb13"
VOCODEUR = (
    "{Wp48S^xk9=GL@E0stWa8~^|S5YJf5;sV9*|6Kq-kwt`PJ&C5;is6GYPT2&MwhMG5!ROrfBl=HirJj^M1gDdzV?R8M^!;|kt^B>`yGbh^swp0%"
    "SCTA&i10lP2Zy4^nm|l+)lWS0xMRXu@KR7^RF(G>4v$XEDZKvCY@ey5DYiJVA{tkOz0(X=v16It&zGZJEvcQVCDndmHlyo?Rt=wZ^A_<87F!<>"
    "CWPH>q!(6!WHZWWy+V+W+SszzzYRyD?`g;ozTEPO_2gm(hBm-##{FJW%Z9L*2Z30Dj=siNM$axvqW>?`3-(>#<%NofrAuA5QkzPI8`wmNdD_>3"
    "Hq4`Qos!CLhkxm#>UXVx*6QxD;r%Utaq4L8*#wFvS?jY-cJFIMGD#Zm*Bnm_L4+}ux2K^Zb5ASVDBEIBehV0LgB;|pJkl?sK}ixzf>Og3#wV}b"
    "RwrFiVE|a}(rJs&`u$Biq!SkF=Tc$ud2{-_%2SjZI|W7-dRKHKO2caiufq+P;N(Wpr%>q#n#hnkj58Fe<))jIhRT>36(!PtQ;9XXQuDA{5KhSY"
    "K?hqByPtg)l~+Sf_!*KKBB{T)3X3uw;+2P4%rVF-a3;o-W9cY|Uh0`1jOxG3hI$}?Ao})Z+K8hQz^h!>?nU-r=<;t&nl)CS=I!-AlAl$8IF@Z7"
    "yj0A?G5|AAC*6({-R)Id&(Zhlg+}{koV!$i{yueAz>DEPCK=F`@`LluZrSI2SiC$JE!a)t5$XX*urvh>n`4OfH4c&;vX)z46>1Xnb=N%;>bARF"
    "KJ>Qurox-*?7OF~O?bE)q!f`aL3pjtt)2XQzQR~Ry7U*`>xh?ECL^P0x1h!&e)nQBi$6;ymJ!BU24Ydg0t+J@dd!Aax)W2J_iBp}9<THxQx{mO"
    "vi4%iTD~D_%J!nHiXIwNT$8==SUX<)Kbk(1xlN=)chDQWNHT8vt4aZ>Bh*jo__D%=`?(+&W+SeF4`*aKpY8*Q1}7}W)sQw{_bNYDl)y{U#Pt2h"
    "BVoZ&PU9&QV3t-|NCM+dUZge-!#zcpzUSzs?l;+X#3Opayj$TwuBY9x)Sh^nwz<hK%9^SVCr_DxL(;tPSbb`@-~Z0JaT{Oj#f}kJnBFrv-0W&t"
    "DaaU1;p<8A6(l?XSj;D76bWiL3?k~zUF7caRY%hLF6mmU+_5kepR#<><9Gk4J$N|=Zr#tVxlsZ#BS{lSTs)5V1SI9aUQM80Su^f{qVkB!nP6($"
    ">vED*d~ppz5SaXMpHWqZqnE-!g42O9UPLijXKGJR*(>cT<G5-I<#8cV-cOr-t8^0Th2;bus&-Nz^+|W$7QMlb*NB^;#>(-Q_3nq?Z#HQ+AiK=F"
    "bO;m{jssa9&aa4+WWn<zCs&9(i&5r=A~Mbp(yNX%s)$CgjavStd(bvB<o3^e538}R!ZoUeLs42;7%g|z8(9GII<P%>9%!@iLaU+`aiiJ`;gfpK"
    "-**wFo9m{bT!S2wSjWZ7T*L5vnhu`@U@v-~hc}!gx64di3z^b!&~(O-Gu>-kCg1k6G4K>R+zW2H`A7_p0rsjxdz&G%jba|S`c4Lpu1J?x;4ctL"
    "gH{Z85983(%o=x|aww<GiS{|7+M#%n5O_=(-RYO9sS$c}{8xJVj(nFaL6K=ceYt+!zWtiSC6-Nn>{T|ByhFP)TUAnHWYJqH%7_}QJW^^gl=q3="
    "H=-M%=SUOucaC0MF+8!-j`s@{aae)PXjpZgv*A{^cu;dZ(u5tWb!PP0MS60-O_7@Rk2_>Pr|Z)Gn{qVQ)2bp2A_@SMHIZ0V$(P;kb~F^wZLk`x"
    "HshS?k1#Eb5B<SOVLit8Z8WMrEcl8GWE-ORbM#_(7{UR%*cDPaRStQWB~_z#y2N1{)7S<))lS4U&jy%j!`}PqQix--%i@QAe$9Rxz5h88aLnNZ"
    "WX>BMb0Pt93&VAsk!BWU<2ofw4ln%SvQ3Q;3_|QZBJ9qE=iGXqpLGOv54M;$Gc5@gw=^9a2WoSUhG@w%Z+0$UYUTjr*t?rehC;_cpgz51ZV7dr"
    "QdU5Xb_s6v!Hov>$p-9vL$*B_l3NG(((F`QK3ddH??;vmCY#uc$|=s1jYJ1#QoK3YT)E-H-dEb;*7{DL-p|5Vql-KL^3+i1)VaaP@2aUH)r24R"
    "2JvartXSoWy*gNYTu1m}Y_MXHEl(T(uI3m*H|Eo{$ouvqH*dE3mZdI6lYr8Yn?3~7p8{dAJ3|*T$E2^or~$k%#z5yi8lTk(R#5zyFrEvgUi-?z"
    "(nx$dJWfp%Jtg%&KSaK8`J6MICN8Q(+w+KoMhOaW<2duVoluQ{6=m#3HHRUmsYk9l-bq>KVk-A?a*F$A%`vJyQV#B<Lrg8WI5Btet{cwfdOVs|"
    "Qp!8Hp3x^D#+gt({$}N&CV`^Pa9QOh_T2Xhh=}jRa7^nhQI^|(61_}75{NX^g*a}(zPbHmwx%N5x)%Ec<IPcW8bfli1a8P${x>7^G^GQ8WWKK7"
    "6vFAqXrio~?I?1Go%uhk+({I2`N&llBVIe?=n^N=P>WXc0TI9LO!g2|asQq_Y(Fzf``l5-xv`WBCL6a}VGv-oA`?%fIvG&VHT>-gDP+waI&uG!"
    "^tcTE-Y{CURXFWZ^RCMR1emVf+2}oTUX&e<RU%Kmm{Zo5B3EF>Nyr;cGMHP$w|I(B*P+kG#yTv7K5_k(Wf6LQ)_Nw&aUF1GqEo>osS$&xl9RBX"
    "-t|Nb#yuF$Ua-!YYMW@KrvWTa2AdYFzd>&IHOulbH~)x#=;450dxxC@3zG0Le8#*$Fg5W83c2-EPH3qY+#PAuvO}RrQkhkMQA?Qo@#4gUXZ)~^"
    "HW!8KcQ~<Ef95=3>zug?Mce{P&H0nc?ye6d)x4EU6#a-DN*nc90R$>Ya)f+Z7(NR9=M0_}9+zi0_EX^;Xz;et-jW>nxhM({;H$rF0AW9SsBg<>"
    "Ho?ztBf9Ci@!(kTw}8ohQ1ttdH5C6fZHV{D#^Nh0Ix6EF@*d+82l^{N0rrMG6LcQ<ZHAfv*6Zp;oRJT<YJrJO0KNHMLxf`}+`EVSxyLIqce3Y8"
    "nTc>~1zBTGSF|u7vbcvya3|-1u{7Yx*YaJY@#Vu_+VN<>AImfO=R1pNo>E{)F@+a$e_J6mQ0eI#3iVE^<|q{IFO2)cwTD%cB1(WXrvZ%WS)|iY"
    ">K4lM0dC*BWVs#PpyGnJ!b*0|5mv6bq3+Qj5i>FrmQ4P0orhZQD)lX`?Pk~wjF;zQ1kp$3WprT9#jNhRHuI0iDA;8;J@B%-BnHc_?KMA9fnv-_"
    "@jnZD{}aO+qp?ic;k@@q9L4c-{l7l@;X!&u18IDfvC$+`c7Vv9H+zp5p^oXN0LkYc9n4rMUo_Y&sW?#lb}G(h)8mmD=v=ljaky))DN+W9ttXaQ"
    "?^k9T#R2EIZx)`ynw)c#tWZ(-TRD`^F<|V#tN`BZL0)$|-{z)GgPiy`v}m18O3=&%du{8@mf(}698a_Y**cuaNUY@tmRN6U9#r2~-kWekkqU8B"
    "yirSa&**dyeM;x^^Ka(fgQpO<e*dYQ4d^H?ZS7u*)#Yyk0!){!y^h)txvG4VL6A0VhOmhOj--(n{77Nyzw$SPRpxNk-ej*;A1ff|gk&^5jFp+!"
    "dpFV<xCRnyfZE%e7upgZ46bN_v=uxUgzDYx*Cr8I6*jTGD|HK%aGh@_)sfx5qmy!WQgTm>3_4(i&1mY|;NPK^-#oA;>GOf7h30$kj}r(+8x$@*"
    "GXx?|$St5Bf<Qpv5&|$N7WyVgtg+9+aXM{_5<q6ViO2V52Odygmw^}@_cm1PIRmem^M&1b;|p{b-`sD7&KU%K{9R<0L|{nz7$>_4{MTHY_?*D&"
    "TwFoZNrBG@XB`6Eei15&D!Eyx94ACfN%XDwnBuRNiOB=)V#a<+!%1jc4rOWtE!tlM-N6m}%L8QHCzH|vgT;qCDyl5kkgj9QyXHN{?cd6_n{V23"
    "pwtFMQ8%x$t2cYe=CqnjwnLuL<*wZAAexvx>FV`7gWm&4c54p=dd_z;zi^M2J`jnfH~oLFnmihxh=t`jxbA(O;O~GFLvd)Z<4avJG(<=lAi4M<"
    "9;E49I4^3fyWA8w5rGR3d{D#?-EwQB^M?H`s$9hqqXO%Nf26FWa`m@fIsn-%Q|ivKrWugBT`6S9hT$g0m=)FvjCKWgt(%U1&uDnqME)xaBZamb"
    "BE;eVFYr9L1BKZt#<Dm8Q*?DXl5!cFhhGn=W8O;y!9=-2>m9fp$l^knDaCe?@fVn;SvR?G%#Xw=|6=%e!Z$_R|Gt?lAPXn~e=28%J<!B`uhZl9"
    "nDg^mh!P<FibbG0i+?K&YThr+itr3g?F2Tx%jV;BoQu%U@Y_M$2n}D{d~=5`HIh<%hh+C&X4#C?1qQ-Va}({*$vl;HYXnc6_74yc;29q5_8769"
    "6#!36>zZcfBZJqeZ9e<~V~W<-ae_+T)S~MCEqG0M$wMa3$V3ur6qzac@tqiW!L0@Ccs1Hdz<|mUIWsjc=@$*lT7?2EdV0Qx@CxY5;QiWOKEbdS"
    "^1nE6*KcWVS&>~O4Q1J2`~*rK9<*xK2OL*OvOlOao!XG2PzwCsKR~oq;ysQ;E5;MuNsXeALfa`gtf0^#l*u-aYU~ba<V4;K3Y$Ez2}(oLysLpB"
    "l>2+SX{MQk3wVfYS6h$Q58uuvkCrAV=liee>2{?};zWYDa5%tMgP|1U`u7_7M5#90F~g^=l>=%Sy%!D&{;_BKW3XoA?j@@4fb#?C-1(@<l8HU="
    "2cV75c;fRVW{m`{z?2q{Ng_pu8qS?4V=+fIi}7|JE3uY<w)K_|v2sTyT-Ct{0QEX&dG<4Z|5{~F;GL4b4%3GwZf)X#=zeZ8*NISUG|o>}62d3z"
    "z5GoZ=p8Ih_K_RpZ(GbdF|o(17S>UH!N~fBE?Vcd6l;Lnx#gTA`MC)RCXynY52c5#f9qf+y8p0Rz8Se3%rNIhhO@sVxh++32{;R;T&N`5KZo~{"
    "9B%;KW1<Qm0o?X~r8hEQ)D?<Osy(V6$qizDgLS|~D5pvBh&FlGqJ#=q;QuUtlhHc-TlFFyh*aN*pJ}EWCBOr%$?hzbkkfloj7}^pSfPlYsel7H"
    "JO$dt?rNV-j;+6X;pDlVP=4>r(fSZz_Ay`t3~bnSjV7w^8H`$jzWRT(5OquZz<Bw&Z3wLtg@g0EmMjI>B->sVt7MnIvvd_t3vA(&;`SFPkBp;Y"
    "UbU$fLDVHoX+duiz6;Q>T5s;5eSafmzOk?#3}{jPT&9w(@8`C>Qrn~QVRw~bwt4MZ2MHo$S`<4@j4l!=5I&DE1nKWP+Un`GJ6`l2O|cuf5JFP6"
    "FPx7sfwc54bliU*I%mV^hxnZ$4{Bx7dJag@-gXupywB}4M+Ecg628o{2-P(criCF&(`9qNj=A`9Ee#D}a<#(i_*#b2rW$y+lk>+-Y9h!nLI03<"
    "L9}aR1P%^qa_#WUQXI3E<PX5{S!{)apAvIjVqv<G8zKlN@*(j<mpE)k{h#2INml!t@`~szxFDUaq!#eQBb9~8AoHWv0)g+zFFB&+js$Me<{qB("
    "NV+?moLHTaHEcw7kiVTNM0@5gb1p@v#la$WPtc#E<<Ip{*4$qG3Zi5MqYu(J$SfIyeYI9m-28A1Tr|^x%-be1HR!Qj9%k!gAxbjhsjx?!H~dxF"
    "gW@@!N$EK2X07=xV<!{LP=&P*8daHw1rwA__ZvV9v{>PCu6!_PQ|~pPKGFK}n6`fLo5^_OZ&h;J?S`R{lmgHw0ifr?`uL6Z{9~Wd2F|)Jz1smq"
    "Q(5;>zWR-5*RKw+$jOFVvWQUD*}IxAh8rJOcIa8}NmO<yQIc>4*N7J{|1^dWp~pIjVAvaT-WOG)XT<zS9nEs>2G_S%`O)R#Pk~!19K4$e%~_U+"
    "_GBZxhyvei*P#_xBz?wB3A>VNg8bHas%jPWxYG4Np_eU=DLfp!RMENC7rPdT`DqcvfO|LhgPAIO=gg-GX!p8{VLu@~QYkR!dlt*_G03ifxR@68"
    "L`Dls%IOTI{RTqvy!zAWEh`G*(YcY1&CuHxW0+VTr=`u(IKEgbxBPZa4FgSUGHSrAif9EE{fnvWJWH`{$$ct0ld8=~a|55SmIjO<A|2)<e;>{p"
    "iNu!2$9b2SaV?ou^axQHjBEbjdmAd@ePH0la683j=JAAS0fh+DR-#o2Em}WOHz>%oaJ)!QPc9BFuM>>aGzU0GrGrj25pG?0s(Qt^qdeC2MW83O"
    "qT6Lss_B-@FyH?)NFeO_X)k$F`>f&4ezMS)rY>D9u+`2KVD(ttlr|XM@Km@3@k&*Q&6Edj&22<6**q#axu;gVh+&cFF9;R<RSNIqID4}If3Xt!"
    "%)8yd)!s{7BJp?lC#2l5TIB=<-}=0A4WRB}Q?elJ)!OaN9yfwkee@Q0lRqhcc6=1N*7==(LOgl3y)sCgGLb2Ojxm8)86m_5x_81td@f9zEz_wp"
    "rZB}_$xap`AVA?K|E}0hrkFQ(obU_^v-@++!ib(1f7HLiv=Jz{0{Oi@_Reuy90#Y3JOkJo(kdW^hRfP^pV?^eSNVqrOluMR{k-@Z^b%f`J)8P<"
    "J|5|(GB=I%PhF_|ArBAr1skG!ENzzdMuiExSHldD=9o(WU`fMljxbxRp9f2*Kqk=sp_??J4U(772M`fSe<cpD%gP;_0egT)lO%{&$(=c+?e9|b"
    "tFDq=N-|sfJQn0h9ljE0NK<5<kqM+$a>+dG+u8RLK?ur$f*XdsH~;(R4F(r!oD0FioJ}7m$xB_R+%cH4q4Kxt4fWQDOlrsftupmz8XU?b1`Z*("
    "lH=B8J%kmfS=v4zM(sTwV;DDvx0Z$HLxJAn%+<N=r2j*Ew(jjzDl42$K+siDqu=72)^w*qPBHu<2E!_)h%`-f3=e6#tbWlZMNyPH2^M{)syQBu"
    "gc8%FYki}3)47swkCz42Z9c3N=6(W058ZpK0A)*MRQqCb|JvK$iVQS_lpS$LNT4ud*om@9-^X{ckb-<5d4d~du$^qJW;Nl5O}DS=Z=R@>V%r}<"
    "IsMYwAR0?=lXlo?uTSHH0%Ab$8&8>6@OYq1N&rHrzVIhk!v9Hq2V}qc^$B&nq0kqHY)9czwHLNqo@V)Zh3nDnH?%f*=EDs@(NGSSiLsNT)Et4~"
    "q{BC}`Tur3_;92Or)d+2G)SsiU2;J@X}HHE5UFOt@gxs~bbvn|=3CfM7T2Z}oDbI;_%Brr9DB|$rKyb_vg=p&!)yP~RPQpio!_bfN9ns0n$-Nu"
    "zA>gxX|+^!#4(&)dOihMecgGjAK0?wqk_6IR>~Bxl?bS2>#Ru=w`?fa<enSTu6mP&h4VDmy5l!Mj(fOxdy6m&3nnSjBqNVPKP?Gw37?!Pd`nf3"
    "b2hck`^YK4qbzgld*MXprH#B=X?k5Bc~u&;Ev~YvP68k*OP^&z;odb}x4%|xmA(xtR6L8*N#7a7TTN1y^pJx9A)_Dzba_1It3>_m68-PNOSN^1"
    "%=VesPuSpLwF$MG5gluVi1#g?*d19<yBq~cr=u8U((&4C;pj!m6emDzGbI9%#9-7{Uwk`jy%ynjPRh@)NyYQ-XeML_e0sqZoQ7V8c`Y+RgbJ5`"
    "x@JpQ6}`*$Zk6vsjZ1P9CAm0IxyAvOEl^g66z|X$(Cg|GaGJ&L?VGS$)x%I<E$*RVr8?0TFy_l#K;La6`wI#5-_j5!toymW@#W_;<!hx*Tk5z*"
    "r2ulbIGw>~HgFyY>}HrvWx+U#Ac9|8mWES)c%Qwr2%poVxzHC9uYG)F61tE{f-a7@nZgT+*|G!(o(-=`zRP9-Ig?(R^d2&cJPeyVP2Qh>nDWx&"
    "I1Xz|SEJ|i?+1{gBbT%{pk^vGs(hXgq7n3HjXvzMrC^+5^7zvK0mRk8#_gJ_V>@V0gJ9t3HxjJHhoO?k1JSj+7)ouh+ebizI_R67T+79t?IK0H"
    "p+|yOjVw<n<Prku&Xy+*aqTo2z#Yb;Bp<f4wHZSeq>-Blc1YoMHL(?J=4D3rwrLnNHOTT$wb)q#in=_AAC{9I3W!Ym2+v^3UE4ie`Um&;A6)Q9"
    "z?$fZqH3?M*AgeHi6i&(KUUeLk~pO#S28_GkioBDa1k_4JgD!7x8;()P>}$~Csl{=uW<|k)|pF7z5@bos#uFHbd+$Q<96vvO14#`6`Ur#*OJN<"
    "`<`q1IzY+pFE};>$&Ou--#&Y1=#$TtP$Lv(&Y}T3q(Jt~NU8aO0eiClYyG%7r!~H_?k|X-=GC5Il<Br6-{P%a>wHQ5P{;&?<I6|Fa4IMngUrL)"
    "Sr&=*zw`3_O=~FPEag8do;X6(JSqQ6S>SQjY4X80%ii{lSDD4mnDuKiAcg$c9mD(UzW@aefWsm+mO|ibQ4gd2kMXWZ5WgjTN6@UP;ZhxW*$&AL"
    "dc=W8<r#cZi@<U1)H`N=J=iyO<yx{aq~S#)$$HiSX<|vcD4?*u;YsfOH?yDm?{uNG03k<0staZCZOp^b=}pSe{lkO@0|tG1Ql%5LQ(FN!`b7NS"
    "Q&9+cbA7~^gNr>6BP;UTC`BaEWm2axHARv|0fXs+P+xu*hXFTnCqAj-1NX!w+?ik5a>bGYN64%G+h?}#^}Sq2Z1GhFUqqEfsguv++H;JoRE@E9"
    "0J8j&$I-euZNwIVl@hjlbP&!{ajuGw7&}S&4u_+g#F3a{mrWARRaMI)w;oYCa{d0ta_Y(ZKmlr2Igi_R8{bf)OZ-5gdLYCB!;EwQ#4Y1j;OAx6"
    "U#&5LZUOEJMg@NiLK*w(O+!<ti9NEukCW^IFhxc6_BcA{4)>ietn3Jvp|f$AOr|B5iARtCPGA=Pp8KYetIwJuE|M*DR~fa#OlTv?j+3Wf7g@|g"
    "9Ly>Cu^4|;q%H376`2c>8%Y9B#iOvav=yeAOBx}KvU>%dL$yu<)9xC0C@fN?a4K%rK-BlXjxXVyU4*5eOd#d|)xHi?FSHrbafvBQCsNzGI2kfk"
    "MQ(tgvUb_7QP4Cn`R%NZ|F;(E>!43ESrixG=B<8_H^ggLwucjfZaUbPD{VhSq2ws!*$ulw*JdjO>}d`{F%D92o1lE4n=rZ{oPv!0xLFZUaU$lf"
    "o(5G-s+=&3Mvp%L8ma}+r1I4Ot_ez0DG)TE-hfgxQek`6f`U(wi#c^%>ha`Qq&W|xE*r;!+>+@uesA`gL&sa*NdXZ7BCfe|xfCR{@BiQcsgQp1"
    "#F9n=FwCb_Ny1!#b8L#SoH@RW4ln_2msp6*2z)=Ji~aFXQHz-U7Gw;BYHDXea)!4&f|tAq3+kxsaiV3Kr;}tg9N%Z{>{p@79xT23bX<rJ6{)L9"
    "M_=LmpL9TAxoq%(*%rL;zslZL=;A}qluZ6WFN60sRel`!+Uury;3>4;>pN2~VSxNU#D<!8%mH0oau}vdy{y(s7sxIbh`Px*p60pCJbpOk1AS;c"
    "IWq1$;%X4~4AvU@xS%s~8}SV)6|Wq<=f0P2itujTxv)6^ey-9;BIbKLbLJM$7-;lE$?PGNTvo1iZ!u&_F^|-lyFqWi&WIutSPww^+U7!;9(0*H"
    "%hr{!V!c@)WeX+ym~2+z0^>fz5m*>pBi25B>3I0G%E^Go*<t*A@x{u_UG|ij_PYIa-kwK|9lC|gk}3Qb`yLUV>WB4-sA_qm^ki|0;k6#3lv?7@"
    "qt@Hq1%QQG9?LDDPV=quGbBcc*S_;jTT2B8%Po>`+;WD(2<3xjzc6FN7hm;Ik(#-mClt(TjNh>IVLawG+i*l!pnT&~5jACuYauKl=G33*T4&j>"
    "4sVY{-dfk91?hmO1I}MY#{Jf-vO&8`w)-JUSfg%-+$lRE@5mb?oCcmVAp@pv2+kWqAOK!8;nG_Kg`@vl0%V&eq^51bkI|woSglEv-p(3fD2|)<"
    "PGL9Z%tN5#ui?z7rjm1^L*47SSxM#9ah7fCBp>qd@H-xBq9F{S5GHPu22>%l5lZq=jStw#qIaTt*D7bRr1aPUa;>K^ghq_##*q;_SHzl87}Xpf"
    "f?B>ZhC@p~-!$0*E2_xmGdbs9x+=Pyh`msQbtnr?#v)#Y+UifCU70&pzifhS?t+CtJ~7G=W(z0{nj2*mtzmw^JUj5UqP8X4G|{LBW@os=7w_-a"
    "w9f}YDDp%AnwYH#Nvh^iD&h4u+lP$6zgR_XZIU>y!sSnwBWi9?y<7N<Fl&xqtZX{!5o`i!(U5A4-X8;R>BY1g6-g|^d*`86hj^4?g|tlw2W-wV"
    "JvNH##<3QMVyz$l)mvaLS<Q@qv&MPyx*gI?6l`|5PLoDPX6eE^Xf-(e@nAQZNO-yUjyBQ|YbH@CAA{)PDYzxB@ql!z95ljdlJm~jen_+142KNG"
    "Pg>>o%T#t$VupQ2jsYql&Xy`{Nje_LM~ts<2&c?NcCdIG_V-?cGAI{GZq7#*6Dc=_g&FbZw+Sgb$_sbg=P!`R_?neW8g$4#G~x|%AUV9ksx}wO"
    "!PSE54d%8wY^a8J*FrxjGYU0(N`8+FkLX}CpBU~rcZY&k5D6+f!B)6?2Tu$b<hugI5v>B}n`DOX@WUihO0FjjC9xN4=B-LqR*LA)Ezx<TBdTY<"
    "E^!FPfFin2!y{n5-JDM?3?I{A>Q%dOF4u;UwQ0r5Dae|fazdU@Z1BG#J7`3dGVk~#R>#IEErV>dm>Ak$EQELDVG3SgXNf>)s`HF0`0oWKr7p~7"
    ")+6<zznd0vUXu7&Xr;(k!X7mVXpl;dIs{(np);!R2-g!6y9p@Ibj!5tnWF5pLi;U!TlY?{xpJ<YdxoQCYh$UolV>VJ*9`Tm6Ij>**QO2rC@`fl"
    "gpbRKq~Qibqtr0GB1ll_>_&P;#uUB@i4{R3&q%wR+%(-mi+Z08E=MK?e+bhdg9BJi&PM3<FQT7^>Kjvde>T#4BVcRHgyfynj^i%4U%Ohq&bU`X"
    "fef&2p9@XEs~>OlW+>Os0<PgjZr<f>Z`uW5YK@#h)<IbpyOuVoX~NWIX>DAm_)b|vIhU#mSXgj64BqSYiJQ2+DF#JWVTvqWJf`oHhWDz0gxW}>"
    "oel!+ls9^X4D00_VCjLanaB(=zsI53yTadW(ntBQnc$VCOZp&-IDaJ;Zrhf_PU?2@x98iJtpu|LPGa&EK|mOO$%r*-HPttG*fKkYiE7|t<%hxF"
    "y1MGexAd(3ItgwrR$IY-T>%tWQC%O_?C<7YW@p+|w1C@V_zfdOO}H&cu*C52n$32t(OkM^ph-qm7go>ln^~4`9T6hU^B-~Q_iWZ42WZ*TBe@1P"
    "E>p|B3KTCVaN+gcq{YsuAR>VCuE>kQd!e>ykr+o2-2tf#BE^uRY`vrq3QNoBZV12uwQAp|lF~#*`~W_EBb@kQpRs6UZ>+=s;~c9<jW2e~lT?=l"
    "LL3d?FfR8-HH0`*4sX~+0*3b|Z<}S~<*8_TJD-5JC38jK&9WkIkFQ$p+VaU&0`H3DWR^x4<i|^pZD69Rc-nujaTFT^Aisf`IX#H)KNcD5Kd%7!"
    "e%vy(4{!}C`Hv5|nv2#QW|198!VNNBW+<HW^Bo!9MvojGmPP+xGzM+S^SGlAx(P(y`o<efKX#x6MCYE1Vx%_AxE3f2zauf-<7hR@%c;o97E*Y6"
    "?zog5Q_HMqB}-=ZY;;<oUg2E3?AJs&46gjmw3BO8#_w15i(E@z(E|H&0P}x4*L}I(x3u|glw46NePF;?4)krWoq{B$O4JUqM%;3w9Z)kl2<U5K"
    "34=6B&HtQt_yhg1g%>eqlqUIaOL^8amukWkP2s}=#6}4P$e%sR+UQp_Ehj3;PmUUlL$;rP@wa8v$V6vFOukTHhW-J+$wl$btThDYr=!8V60g8t"
    "<-{5L1)Fg&-v}Nho)5`QD;L{K4sK+%*%kZ1d~*tI42(BjzcRn$i6lECn>gC<#Y~GbKoqcA6m`-E<Ii)aT;$iiGYEY<(t9Ar&Ry?a^T4Wrm22}H"
    "a=tUKFkS*anLbP2J?!;`;!kWmXmY5~#m7y1;(1`*+k4)`o{8MqRo1b9G!I3w2F`a0?q)u`fiN;P9j1R@vfgt_(QlbIt$8VGsU(jKwg24ncZ!f>"
    "J6pid(D5_SL74a=k>4>Gnr}=89Yq3{Yd%_Ws?9Pb4meHTLYD!Cm$NFm+}eptGYTC$qKEp$0LakSDEFgF!skS4<$1M*>^_fC=sq{sa8ws2jf+wf"
    "+@)c2j%=qfpZAEc7>@TBeDY)xXq_xzRH1_!zAqP(-t57+j$AdkBEygPb^0;iehSXJXZz!RN@(V#;Ht+FJezm{iFA+%0SWR3-2-7^g6Orj@+o|8"
    "0EGg1@TEDH;>`8SYFTsB1Px*Aq*K*XTiWt?lH%ZBo74Yg$cQ$HE(4-hdpU80lM!EIJA_zFmH@Q}8t$uJa^1T-)^bBp{^a5o4nv_6Pk+gXxZR(%"
    "K;e%7FlQ#`8%`s;5Z`=6$YX0qTk@({4~so_|Awq&k2liyO;Q#oe}!U?{k^z}o<c7_m<e5Y7cLo^PA~Oh$t?UkLU&yWdAQ}F_A=YX=Cripw{CJY"
    "{oaCjSwgAL;ECtfGziSal7}xSRWZ4QNROHMwTt>MC6rqS-?#Cx=@cGYFIN<&_)TE0Y<a;OF67a*?76o>H-bbVt2^^CL(2m|@Xx4*oG6XN{}pAW"
    ";Z?c!mS?Q<#mZTcw|K6KdA?4P@5wI<$01b&b?Qz0b$7n=G}LAwBa{m!`YkD&oyDqz`3N1;Y?9DCDCkKnAYmZL(GWW^mndp_m}R)qG&jV0;Lf6Q"
    "f!Bae+#Z}9jMCsvz*0`?pLS}`RZB*!vGcAn%j^Bl1*&p6>u8C{b`$qYbK$l!ruw_%Bg2G`jb1!e-mH{c3!JTb!Xo(|R^Pl$f%6OH@<bF~Ydh@K"
    "qyEv?cXkg;Z;lsN1#<H95ycZ}K8a2^zCU*4a4Y$QMcrt;bcU>r1jo)}R}faVG|`Gn6;N_6YW~9~ZG!TXECAp34(oFcFWiR%0kK8|SmsjruV(~L"
    "-<7VMX*ZRjp$?qst1ptm?8OhiIwOb+y~dA@G~;oR&6Kcw9ObL6C>}={P1`Fp>`)~z$-tb}*f(wW0<krl!}el{Rr=8XqRhG$T~hx<pg!q9YHh>u"
    "A<GG|J@5U=Nb+w#7+3o;vTl+=|4c{C`gb2<q1iC~XH}h;7+9zzg8Qa7z4U4>hqZKL;=&aWh!vO&BdPFu$IRhD+w68HV!iohQFw6i{f$TRZl5H0"
    "7mlde<t`0psOsc`y(??v!OPi&garj$GispWy#kWxYCDmyxggN43&DY^9|IrB;1hb&XZ>yhT!;S~=g`P4)Y!df?t>DXL9LU?&@;3C+R-AniUY3H"
    "yX8!Xy;kf?EAj9BZe-)l`ZVtNo8ZwPVitf47phmR+$YkUBrN&;58;zt7am$En8%&aRl3x$#ks|KfuV^eVrmj8IlB_r9<9>#369Zo2nr4*JVMks"
    "OADI!d;^R8$dq8$(<@q5cXHEDB0P9*X)YlKFGR`}<Z)fKDaL<@tzf>YxI^M}SCC=?&;!7wkqSOU%twFU6BizlJ&=6gtKO^8luumUXx)#^HXBA?"
    "d<iTpGWJ*-hh;71wh=Go5Ryuzq4sF}Pn-j{ixLCSwl@~=(*W^xb>um456r~r6qsESbgRFrAnDWq5->Y$+fU)>v>g^^2l9)TCr{AQf2KUa#58e{"
    "=!8%3abK2%zv9%`<^!HBSm|0~2g>P~A)SbRF|BmM9tvRPGc1qgrKEgoPXyNzg=S;X<Q=1?U{h8X<qc*m<J%W&LT-v>FvQEe*Mr!Y?Ral}?{ehT"
    "09bCYhd!i0^*E1j))?J)z&!=Ga|^qdS9A2u(eT|kH+^1;kdTdt!%%lj-WWW1Re(@Qt*gSe*p;&S=puT=g^k+Pt$Xo?`88Nx;23+T-x5$AJ35G`"
    "p#53u+i&n&zPuZ}q+nZ~DcOFhUIJy0e4fQ#FcZZOwQ!0h@lVndAd2I{EH+<+WRG%Kv)+7i?B1E564Pgwdp^r7aqn&rjAzo^V`gF_B4Q<uU2s!4"
    "51P%KWG?E!fVEHwm9WFWS_?(fQi09II(0-q5J!M68!%t>0Qy^N<>Z@D^ccs4G;kVYtLZ%g{(_j)J=dkmMX@FRJ*W=_c@n6FlMz-`&S*-SY`?sz"
    "vVMTeuteKBya=nIRX~|O7SPdYZ3k<SWWX~?YK5~TK=TN!*8+ls6&_phSQ)FJrrsg!w4VlyG-HMq=aU9UVk5*8{<Bp0O-VCP$--}@sznU?bZ#Ll"
    "akB(a_-5*Gd&+};Zc!?kxD;Yipv(Q`)sD<sUr~nR6Zpavn{<I*r<+kZe%HrVqx>gdC$EvHgH|q9e}25uTaAM7`Oc<)F1IFqiZk}vn(7(E4$K9!"
    "pHTx*3w@(dE$B_kU88T_elH13N3dGa##Q?YH^-VV!%c`1qTamXx{S|vv~1jSX_Nwvy0^pzs2G%T5{idHD?-)EPX-)RH$h|z@X>=@+O;o4AK##M"
    "zrgu*{a@k^1P4}P42FiU9;Vla_pCK`f&73sssrAwZ}R@c{C4m>yl)=?sd8vl1T7sCqg`L=LKWb{tfmkL@Z&=^tj-c>9)Qtk2a?Cqx0M>$cfcY@"
    "!SLP4_cPDG=C2(b)B|_Lw#};S#Og}Z!QO`()8I77B$BD<q3WIbCp|WSN;`OP4sch{#MSN+shvTErz!LyB<XyIJ=s^}Ph8GPzxxyuBp=J%hra50"
    "hu)qXvUj?vs45Mhz&JJb=3J*_q0}HnBr~-9CKb4my;~fm(lNA2Xtm=F1K?&2{*&l67MbZ0`*l(QuNS_II40!N`y;?>rX`B_s8@sbF)aS4y16^V"
    "w%wbh&r0boc84!Vmrkjp$HyoR;=!-%=~SIAlX{|Pl5kI*0oJc`7mZD98+^1PCY{Wd@;=J>;u)gZU)Y@bK+6cmiK1S*03SFs$CQDJ;1?ywd0l6X"
    "MJI4#_CR@YK$eItbd%p#Q5*q{$6TC8NGiaSL6BXv{PKrPR~iy==J|;}Ll9n!pc6yB%k=7)up?ldBILadwYj_$t}1rS)&Pmk$)Nxh@-0_t1o5xI"
    "d{~>J>cNL#(eH)5FyYrsN1k{<O-mT=FKhT4`c(Dg+IiG=8%XS?9;mlGfK~=`4>8gjIgeBAId-b{S{C;vw5>sU)3S$TWQ6l$e3%J=-(D&;;3K5|"
    "1*Ibyt*L4pqx~2J64GFzVskc|_FQiNDea-7WL{z#@z;brgvbz0Y*Y9}r0-R!gir6#vE?BI?U9O+M=!M?xA4#cYz^AJnIyAPsQpaP{y^`Xj=j<I"
    "oin!M!>t?@r4;J%3aV4;fOS@EQdgM%SA%O%ZTS2Pyi!{cR>GE$qwJ7w`I|;Y$y}Q{yvkcYqY_D}20R&P^m8>PPAwb8*0~Y!rW{ZilDCgFBj{0o"
    "L!gI0#we<fmo`?Jgt2fte{icN^X*in_|W3`zo1y#q^Ke&qcswkzY^)PAj_U0#?<Ws-p!9V3aJI7Cbib1zs}=$>vQ@(0NZM)*X4JdA(lhq6UV1^"
    "zx*y>=6X1h0cp^x<%#T+g3hlzH57e8jhxwy_S~&l*2|~lxZ{RMLVT5FKiVe}l%!?s->l;<Nvd3BYUWU^cgqHc-+j#(t$n_KUj@nLlg|mF>ki!n"
    "553ixuH*DAnO&qIFQW2UEHO+YTud`~A?1<CLZ0&e&KrZNuZxXqyx^2kk>{(^Gg~lDhwjvuD>k%`<YprdB5~Dg`R_1sJ2$&nqYg@@(Qn75k3|8z"
    "qPpCtBHpMuR+$KbY|X6BRodnK5JtN5KL>+yUpJ>wy!b%GOt+k{tvWZ*qFFty%*Cnk<)PV{SC?vzevhw*Xq0~C-t`HriqjPo`!-Z$?mcM<5b(eV"
    "+)%ad43VK1yiR%C-Uwl9ep17MTrU*3QM`k4b5$6p=0ktk3Ya82IX2k)6Ask~Gt1SowB^fL>WEV2Z#j@;rF++@w68WQ2Ygr)?0m(^T?gX2-Kq}w"
    "WN`e<2BiCo1>iygxd3;6U=U4$R)qmA{bwf+ei8fI@h8W3p+$iE-iK*0BYx`aB7>r|=rr)5>pk|xOC<$-Z*R*3REW6k(VRd)!$!QgjkFhJPX%ZB"
    "&qCQT5@b)nnQQ?OAQA^1N};{NFb4ZBrG#8n)c7I7ismhrJY7UTuW>N6_$z>+gsW;Jb~CrSO}83xUWtmaK#n3NCg=<<xuV;C?(){eobXlMi+E-4"
    "?^mzg;DZn!PxMT{9OV_oTL9BWOR?^g=cZYC@a!4h;V^CZ(o+BqvNMJgxX5=CZ0(I0(YWnJw>1*F&z5lBa#|NF98D&5!)^FBvD%m+BKr%=XHMgJ"
    "ZP8t<k8^x9o$zCvniC}vUjc~eJmvdgz-_0`NDA$S;1nldbvf7;WXd;|M>nw`B_w4!BHY)+-rfWBn`bY`T!Ll9cWTnTfaC6?J;M-HU`VQFEm%AN"
    "3v)%_tnWEjJkJ<Ve0_wP3=!^SXgou1n<L|es;9Gfk3=ts&2h%tZj1Oz5VKrdY=G*h9;L-dhCoJOxhKD4Omj9bJ;?Iq5K$^PA*-QiyMHt4>Qfjo"
    "HNI4qdXou4uhja}u8xScY-2mIyS5dV&>xvCJRZ4Ho=lVAe!WLV(HE(|PF(=>I*Rn`?*}~kbDMk!c6d10lCYYbe%Q#nVj5$3&J|Jl(q{K=3_J#A"
    "{ZGj-=Z{Pu*AFce0w(w@r7q*JH?t@LUqo7qqi6=WEgZ%hw$efKv0#<AFG2mRd+qrFNYF<LS*)7aoZO~Lo`yG6J#;u7_8et<8;JoF$rGiDmQb@U"
    "b8!jL4zG4-9;MLh&d;5MiM@Bk$f+0zo*t`ge=z(hPF$rAeX}|=&cQ*x!xZ!yES-qf-nTkb6HF*R9{cjQd<qpMHj-b`g1lm8J&Sq`%79uT*uKw3"
    "3L<APCH1s4w}f%BAPr6bjlb}DD4lV`+i_B@jyDTrauTRFpePLqBQ&0oLj&a%z+!^x9Ry#-WTPIb7{aUUS3q@Dg_>ZI6gBh_GrbP6?rK2hL2(`l"
    "-ms%86g7N|_RP=mmy3@Cpk_nB7|HxHHx3}HqRZ*5r_QNW(lyb{Le9irmOfe?%#9<YLC{3wE<eJf0z&x}dA}D_14?0MEnQafw7*pTb1<W_Z+}*L"
    "ihd|K`${c?w@Gl7rUI+bgJi<(zjMwe!z?IFk!m16v|ZtSuWg;FQZ%?9u$=yQUx3x%c`bFLc4ccfB{4+7y^!Mb3Niq5Qs(-^K~Rh!t=a6m@3Pho"
    "d7(rQ2IaDv)XysW(X+)p9$@5OHL^iu{IEQURU7B3z~2@+X1z*7I-?RmVV}3W0}YTj^o+2)cNSnk@%*}n?wK5PJgZp&?^YEW<<CBJwBK@tsZjvX"
    "O?4Q<?fuCm#sFH(2#o^+a@x@Ds&_$TK`p~XD!|v^@<z5!PIuvLwrp(>-FH|b?!NfWmmntKe^=B`ZWvM_rf}$n!+?&LGBNu4cMMO=y1b<L@Gfv$"
    "*1V3j%($M?5Cm;)&lS$`uh#AmbNs>ZcocRMC8=a!dKRWVZXG%>0jKVyz!fHFi18QV+73kQFAU~t>tIs(FqvczJrqjDkO(A89(^GWnz7Yh4;{1Y"
    "@YBHyBPxq6o9tI!V0jRaOCEy8a+div1=t`kVOTVMR=g_D*TgTcu~?TuyS)JoE4)rZ3pT+g0d=tI1NK6iZdAlx-d~Zu{@1Sedl2DQxDH*a#BBDV"
    "ekh=`n0}V&d0&*=7`)2$CjbqW-ntj>Gp4H-_g>BOzXfbfPo8$74ChjZX0oo<NQF-M*Jzb-4@<>;iYQ#yb|>C`^e%B<q)5eNYr}M)<4PTF7MYrm"
    "-evmp8!R{Pfyq((L@^{Qk$DlNC7UDO*b-jnM)PkvXe#T}viQJOO7?=kAMubd$XnovcliH^YB^oM`-_q?$^?L)a=79+ic<}#-AUEYJR_$55`Fsb"
    "qx{@&B9<n$G);8tm>okpA;<Q43?YQKf~|*}A)eSI)SK}&43kq?r*x>;lnJ9?$OW%tfDMo*92a1FMKzm_$wa$I$i-`CK0D-FUp5N8)Br5(;@Q-b"
    "A69I#whSj!WG>jf*_$MPc*wFpuCz;VsJzh#G&UvmlGWFSxsjbHa15UAT0Ss;jw<!bG^H6CjAzV|!!=aq21Yk+VMUyd=FeylN-#QP-x}o%nVl0J"
    "ca7lBtNj*mV<HCyn8$7}xPp~~M6`x!Oq!E)yXxHV8G(q^K5x+Q9w=l~*K6s1Qf9i4j)c?R?DSU5%MYytVxi+Z@-Le*vXC8$(-q5j#SlsHL=aAp"
    "gXhr&sgIxCw{oH!9-KOP^3h0lkzKetNJi0ZGDKUcq~KufE(wTmu~lNtFI@`rUR;3I@|%+LlXAeQ9zga&xeK)&A^=E5E`nro<ZBNW)YIb50YKg*"
    "T_G=39{Td(v?E0Hu^DfWfl#C;5B;V70qZ|dHxynAoIy4ttHUGPn2*V{=0dQ`NE%%2M6zMt!jCA-4oxh_ym6I?XIXgr=j752_jQm(QAHF|O!`w8"
    "AL&@0ERZMW=>}=n@GE?`f_jo>%$?an!&%teHqz%5A2LAubNAo2gLmD3b6|@H7VKQ9PV3$^XZ;z(jr3pB<CBsSGk?ovgOa&QRNlC)QO=Mg90|_%"
    "Vq^T)rD>1r8iB_lby@QqIlcly>2qj_WEDpbwEQByK`_C(VZ=TBe78#g!50L2<cvh555~fQ{D#9`ty1~1t$3IYNd;45$hFfp&PC-bA9ylwWZO2f"
    "x2}D86M`W(wZ^g75aj$>PY@oW(7B`bK~&2b9>iqi9f0m{!t-$3>#>BCa;a6gPrG=CdgHmhT>jttx|oH7RKru6JRO=U0Mu1CrxNMgy$@G`GMCFP"
    "!O>F_+?&))BOtAo+5l6;U*Caty6keffPVlKepvd$z^enHcyr^P>WIHRa<GNA#p9WtU*h+zZNTtE{c+Gyb`g%ND%i$*%I%3NjoF1$z;mmrTvdBn"
    "c?N54{e=COX46KHW`2lU!rZz$8BtmMYAS<G;mvIO{a>K<sP}11?Zd+F)cp&}A`|<=^ia?2Aom)+uVw1p2+fP%9C1j|^cI~INrQM19AQOIpoKGW"
    "9sN?<scbYYb&|BT<b9dG^ujjs`N9v^713FajB5!?w-g#6QcoitWWXoXF6XS2;H5ts+BNbeH`n?>%Fp-ihL4>Ta=xZiwhKuwnaHK)pA2CWZr-(z"
    "GYNyyWV<^CfUZ3gm%`lpe?Wq%_Lj)8r6ZG2mO}^GcT3mQ#x-CoC*x)(0==Dc@n`dtjOdwgqB9O`bhubGH7h1HxzxoSK&@qthouv#=Be*U3Oo>C"
    "gg9-=s7+l%_52dO+bM69a<JIt^KUB}L=c+j1YC0y42Noe)D&M-V7wugayWie4if|a-pFn?PtQ&bh7obZjL@-OD;$`bjRLzkH5|l2p{sFuGwGDs"
    "`^qhTe!e|<GFtQzG{FuE5n;fyaj6P9b(&s<egGeOFUhdhLuQ&~SV!BbSjow)rv^iLvoitU*KHCJmA%<C3pi|nx&x_t-e+e7*}<I|SxAk0)XvMa"
    "?FW>Sw*mMaa`owm;ITm7X9I^k6gZ&0B_{Atmv!|hoqyjCDW(w&LvM;3A1wRCLUo{q_;$g04h^YY6r)7GQJAW<rni5;=_Hb5-$nud@Gk>HDOB}&"
    "2jb4Y{~VulOy&M1OxGp!QXOE{dCTcIW-|4fb>=&vgLoG4QOt|A6RR~CFeepOfjC*B9+M{{8e5zNY|Sx#7~ebWoD0Ah04qZ&?;b?ywwyj%SI0Bn"
    "E@t|Q0aLHXfuB})lz|!&FGKZ8%;%`1=?KELiwz<=<c2N3oxJa~CbF4=<^$JkAXK;Bj{lZ3srY>^KPbsU^41f~>u>)(;#jiUG%bE%XyN*5JXI|*"
    "5b}2|^N7n>nYRd|2_1YcwHzRv1mO0^do+K#yzSfoxfob8)iFUUZ{ku(ifIev;qkpGFU%uN$(!0@u`{G#H6jFYCddx3<$zm{rF7M}Q*I8$>K9cm"
    "m140BrpeKW5oDS(4o&{m%F}81f757Ylu>=~4XK+NY3H{1q`8YwIHCKu5&hh^8|^xdJXT4m(kwhX+pt^^sMSO01s_pD3mt~cfdd#8(~cjC!4jTV"
    "e4A}yp7D)^nk%S)Rm86#T~N{=wGg%c8*JRfo$@71@7O}D?G8rPoKIroRii{*wgKurV^4ZSGUptk@cj<owwGFiA=JWjnk(`ZxHuE+;>hmYA2w!R"
    "1O7=@tSi&Ak-n`T9BES=3H!C#PQ!i{2ZH>=@K0t}lFUykG9jyMfDnEaIC1=II>$PsBzE`sMRf&!@mB(G(KiYYWW+5J3&V5~$sa6gqkq91Wn^1B"
    "fc<&v>zyM+jT{{$EKvzfz5n7=nT7{2>_m;l>E=7jx%~9UXpj24o=4=MN%x5ER_a=V*~BraCs4kdP&~t+!~l``yY=QG=~{05w+$}L^U~w?mcNul"
    "FD?9?`l%GC5ltV%e^)AumAN{dFZ<!Ho+u_PFiB51tO{xaNVFgZ1413FwkFO*Gu>7XK67QgBbUYa8gu!PUF+i*54>k{V&d7}tY&$5LacF>8W=AT"
    "KBP3KXjdB?F;gBZF@AQarkeE5zF2>6ErF6lRNF*i-5I;>+HS}BDk>&V<tUM*33}j`A}nRYMs_O=$DhYGGCBhI#8Kr$v22OhWu^MyhUVNH5oD`9"
    "{yGy)-h^FMVaC2phC8|~-|4sLUrFdsEnFDp;uH=;ab_bo9ss^<M;V+Y{~{HLhwh&#Jcte*v79nNu5al+Gm+GCqTv}tp3}51H@l{$#~bk<{eV7<"
    "m{JOQZfpY5(7BO^b(<OkE%W-@V-7NFrB0&Ucjms-S}q!DH4fH1*0&q6ZO~-xGFf%m;cY-b|EPsI@JQ>*_`8k?I%5PoF0o84{k&~wzlR~LTC(SZ"
    "J99_C@DI-!9&Xauviq8p;3RINT@iaQ<yH7wO0!RD_cj_F%Q3-B=oI|N-3WK<VygTNGX5Ja;#vkIovlVOEBx4dtQ5d2I<eF%(L9p(0V^Jd#>+V*"
    "N;{r_9U4^PkeZ0?*NA)Gx($U_!bbEKgppXaBvBJ_Ca;w*F<Jm`pS5|N5Ws?9E|y0}C!WV`N^ZzFWX@2K;)mq4<K<}i@5X`5_C|N)II;8C{2!vF"
    "LBrCrn#NgR#d%k!9^$&~S59C_F3jCP;uy%*cZFxYvUY0ihMYeOR50a{ZiNoMJV=wcB5_?A018CNtajrZzy1tOSD_!P3g!r7ix<xRoX#)rO(4>N"
    "K93)iaT(U|kmrsy)XHyVAK>DR|7Uy<aaK@AJo75G->nMI8g-2ps0`N7Fu*R|R72G50(O}LBzA^-F}X~`SHqv9cw4_BUhIl#Tf=bQ1IgL$l}o`|"
    "hD*<3?fXYN*nQ`3XZ#gkGHuPxsWQ*Y)f}q4z>~eG8DbQ2J||?H#s{%#@Bh2ObTzKC^unU&?}siT1z3AaB<9{w&JkIjM|SU5iIvv&$q9Auo;;l<"
    "9__LE)ENRCH;}NBUbWfR#FNAy7Te)9Fyni-ZZ{9$|1EB}MeRm?&oz{+w#2spp1T-G{ubiaItBfuy^j{rLJAYXt&G}@M0zyLO-ayy4D^O5R}WCS"
    "Cz3_w$>yfT_>k6N7~Q)JVLsT^ij&zB^mFc9D&$D*i)Wdl*T>O!5+1RRVY0faS@arL8yEJBl1U2_|J)7gE@CZ+mk&Si0u_<^7Y<hM$FUnIs7{fF"
    "yHUzhSW^)r&>kO(KhE+8<7iJRuTf&&Ifo-{ANj-GPBrE4W9(Zzc%?~#YIkQRO#&X_Y|0(<xf<L{PKEJpqA;VHE$YIykn=6%`QAy(fK@N5(s@}5"
    "1nEfw67|Ymy62O@?_i1`!e{0S{(99n$mcW?WGr3Ux9cq%MBeK%tJL@S_I8JCf$>O~=^R?nCHX`TZ&TN#FilwX1IrSB5a{SUF2ri+Swz*=%VAZl"
    "ZbQGJMI8aHC%QMyW)qj?-q*HtP(9dO5tIG?IG5rxOeq0e?An3|t4&r3LGh*k^cNwPNllZ1b$(k_!lJxE+o>{JRmmrq_qPNi_>6>xT}yy}4ghoi"
    "KAQnVU6gdf*HTNDMTFs7QbYOZDs4B!d37;*vMJ~2)3zHMay~eygmTx*hj3<*Lw@81f)Aq*3tD8@Pj7!6lk7MoK3#?cpGH9ob)pE=Vdy8R)VN>y"
    "(6gqXks`yfL%m0C$H?58t?N9>W#9{Wb{no0lIF`_Hl>luSknQJWDJ@PKI=w^_blx@!99%vB4+vgK)`t@Zp?T>hE_=u>RER>PZ7HfGWIZ`VqQoz"
    "t7=d87)!`0#74OST)&&PuTMIBfQoI=tPOVMNSAqqGI?9;-uPTiAGEu`k^@1dcDl|_KhwdbNiY3QOnogxQFWs}LMAI7gkRKhr;<_a<3cBemA+EC"
    "@6Yfwf$L4*W;E*L3#-D{-8gX=cq(YrdGc=D^MoX}IO_M>P;ZffAGamI&nA44&k0woB26uE_K6rT$ust)tql0wdnebCS(RUajMBPRq)YabE}ELx"
    "wHg)b986~4lWQIa#*((ye3c1cKi#)M_cI$JJ>mz;sak3qbhYi4CA_rQN@B4i^B6zEdv;9fg&%s8b+yQGc9t6gOJSHZUgZM~_rENNrQ|>ZBn!rj"
    "W9#V%FKpHwA(o9YXt6a{xd-2UO5~sSe^7iq+E$}w9~S!nYY~1qTILz|F#k<mp|R<1OQ=#%N4}ey2%_YmU>XMPC_tu|XGjtAXB?p4j;?tFH^mo>"
    "Do6=2Mqef|9Y(aqM0iL6wC-}p;UHKIGRl9i+XbL_i_H#|Noc2Xt<JY{{>6Iqg37jUX+KD^aHR152mysXpD)LLJo}%WZf^-w7Jop3_PNp6?o|G="
    "YLUpc#DUc?2!fs0{|TZe<v`2n?295t1ARQ)B?n*nm1=I|CY|p81r*O;^W`zTqLu%T>IK9$`L$$zXQ0PbU6*W7!N+0(>;+5(`53E>Cs${`N*wx~"
    ">3xA{Jo*}sq-)B>m_OACRZ!8?<L(1O)oRUzQX$Z<;GXG|>o&CpS$TKN4q6*AjAsJZ2{0)xcAu0H<>|-X0IwjS>son<1@+5sY+qK}HbImoNTpsQ"
    "OH>564VB!oT{M(VF(bKdamiyOPpbr>DdO88qY1A*^eF$wG_bd$abrss)b(_a+TL3Jgc6B?NBF*_wrWr;=G8I9uhs_<Y=l?T-d^B+wf^ueF`wR&"
    "yTJNvuDPtMN4rIVzRWBU`R-h_iN+(Hs%vCQ<;{SC3qXIy)OV)Y&^LA1M=v7hI-)Tj9=eZS4CNsN(a-{%-vaHC>Fai=`hr%F*;x|_02@@^tAS6M"
    "jxb4*l0XbKL>>XeA1k5h_@AcoJ8I=VVOypf_L=FZH|*k-16HT|UK!>-{;At-*Ez%rW(L~<#6!zzyxoC%W(;oTzTuYV1OO>}nP97Uf1#@Yc#I>r"
    "Ay@PV&nB3em#fbifpo_rId6WyaFUh2K!g!dmB01Ou){!Jwxdl#vb{jV&5d*w5drQWa<3lM!ooGsN-kpB7FohcKp2@>)#Um5pbqGcAUekptHlD7"
    "MOayG31tJX=ls%0R!U2I;sBo5rPd``k(|FUnG;FT2b3rPPSii%;mOh;2&%z(obpC;?KU*_?hs$yNbN{gf$BwqA47Y~KK=Y!STv7!%u-=#P8*vw"
    "=^!v8=|nV0tm$cCdX&_#@9#_->c&&;`DCOGjUfu9e%0pc*=SbQG$^_3nOy_5vOZI6nMD;SVA$q*7FyNTr7@Qan&X{ADTqc{*4wCON88qkqc=cC"
    "z>VFZ>#TX?77M(0Gy+R)l+<_SMmuplBZ-fBi4ZUprLgmicY!SvN3^9|@n-^{kj;4afe^8;MK`AI<V?~D-g|g%F?y-)7HvUP84HBT<p>M@@jGcs"
    "AOm<tou=Qi;hm%LJ97`)g+|}tXLeyBgwik)Kp**(CdxA0=o9W<q$FBPH*eW||Jny$-f*PiXUl-1-p_OTfTwpUG><eUyn6`aF+z2BL<nUwtvJh}"
    "4{}K_#rDK%9ijy%1QG+U<+L*2adrTuPwIJv#Dw#9E)^`5jY%&Es)1(YstTOkb&StHp0p4luAIE}(lL;rax2#G8!;Lfk|T~bZ6@KoDBZ2!C~HG?"
    "qgtavvO%~V0!-OHKPe3K&JVV2mbYP}_iM%TV?V0-P<6Sq!!;Od8{u?*l5Cr35frz4zFJ#Jj!Yp6L`tg%>tn)>vG!3Uo~!LJ3z5Hc7lL>xz71N8"
    "UsX3ddCE+-(5v<xB}DCn`xrauok&G!VQ#FNmFY1kJne)C-7UKSC8<}Y>JG!}h7{$`#;2JUN&wMaQ8B8Yxc~0RJ>!bwN$j-&RxmD1lW!TtTHfZ9"
    "IDbs(d9O%)4C$uBPG2(jiQhE#zmNsz(6YN^cx20hTn3SHq|C0Du@X1aqmxA}Cij)aY<Bt3YSjf9>uIi6avrZZ3Wos*^ff@8=9u(6n7tpBgc~Cu"
    "4>vs&QLmY-<;3+_C+0!HZq_oE=EXWR`dZj|)1M#5ztjIFPq6G(cXuO?br_nHwKirI+E2ra?bLIsliW=L4-y4&#HM^(CZ;~<MAN?1i|RfQR($Ar"
    "pfW@Gpd2Ij_KvFZ1l^-bu8A-xu7fDm@|;k)U~b)*4<Wf>bcIVPl912_A0K2$iq@F=ZaD{{Uly5St^mQlB#Qz}+2jo1%1*;+>|M4GTRv7ero*S7"
    "V%RGW{XzsE`oWcqo#@nN=^Z7Tt_{$22BRH^4LudSmjn{Rm`bZRae6z6j<lP>PTZ0W`D0SBjl=6Y@^oXo{Ja`tcB9<(^!43jRRaaNz8@;ir{ciG"
    "H(*SIake<@`!SM=%M`|)KeFloOPd=;vr@rHtSKpDUqHV!s$?2hTtzh0l~x&tikIiRVrLGcn|ze(4Fr7@j^E`F2om)nVV+4zTu~Jv&DDM{5lwlz"
    "BVBWpeSjeCsl5M=HK|zWlk932s@Tkzd%jGgWi0R7q}IgvcZc(RyVow8VX4A*_Ee;rvBNtkiXqJ^s^PmX*AYK!36{CkEdzCNvdx<Oz0fqKm-<OP"
    "=Nn8cic6BF#T#}{#}m6y42Su}AGm~0U8rMJMr}IwIJJ%_=z}q@q2xD<0QrwKz1%X+gDJbeH~*1@o0A5kg~HD8DzfLX*e^h?SG|z&O29+})yRm$"
    "xP96v*CvxbSj<G%t1;h@CPS@v%}Cba3QZkS#woGW3Rw%~WiaSJRIUdxd4jo%=}m=lf*Sl8pF14Zq(Q{Qw`uAfxB$OeA}eIk?10;ltDt@T-df0v"
    "?P7vd--GtwwAgnyTz1BX`RaEwcqHlhgYA(BGDJSG3K-<6<2EvBz*eEL$5Je_Ry(rEWR0jQO2ZPr$fA)koS^DZtxCGAm0U6Jv02k6e;m|2Xc093"
    "{F!A3vGVRY{)Y}*V-E^lpN^uBIb5q$bAOlf{H!8QW_?`+6u=}7g&bKg$}1JMHGOvp&hA*~54@^F?kOtydTiW$sPE{Ug5A+;K(3B!IMAwGkp7N)"
    "G4LP3iSb<9tmp~-AyTlUVz<d%NYT#mt-ln8acxXzsF58R%ib-+;c<Du^rhR&?zdrmdb7ZWZ#Ko>9R8)|t`H06owllawAX(ame@c@A*d)n1pQ0V"
    "NLo3<$CbzSkVe?2qZ{bYRZ-AExslKD325@K_<_-?E`pZ^iGX8Iz=)F48Pm}Ybng|^2wz9St4i-<^j*VU0>Y}v8ePB88fcpH$AL3IeLExvssP5c"
    "kp`%V9W%}aGc{O89^dEA0mT#erqV;Y_e+7pBM^fFgL1RVlUa_{;AK68v=wSo>|5TtUQ-)S8KLSW*)~G2pL?(*=$)k{8s^WpQ`-Tu1DVOvCBC62"
    "B2?LG__-R5Wv;G_oLb*SZ}p?uqrH1IFZeL<W6A8cvGd#5(G|p6X(pzrBQil0Yh#R)kO-q~L0A~w+nv;?xPsWbmq~ZO&C9J{i+i7TVC``Lw*Dl)"
    "si~dZ)`HOO_GUo;!5D60ts+@<PsgL=+Oaq1Sm=rPRW)BMvB@VHKH{9QZW?xU7KQd~lplR3tJRk)o7|kCk*R7mIBsCnTo;<363k}=$|AH|;E1K2"
    "I1vTG&S*=ulP0yjBouWs=SjYo&X-jH9Qi<HUL5~%;U$nQo)KC-zv^Y;3^T9%2(fR`^WA|}%Pa8VCB|868JeY%UINy_7g5LK@-;{vK4Ci;YMa6j"
    "5PT8IA2Lecm&Op9DQ*>EQDYOU{Aqcclm56}`z{<RHrrM1JXQF%Ci5k2wag}y`aO6Et}~~Vams{58TZjN+DP{vF;5-@o_1X3@{&Zd_I!}OGdkG{"
    "-?VrLTLo;;6-NEY*~A><9lN<8v#G9)n41zHoz33<loxEk;(@CxSs)lFgBLaxem;3MuYJ;Lo!ty3Q%+WjOCt8$0G~!c+35|;@g2#Z%ZIM9K_TD%"
    "PH<9Dw5>Ht7ZgiK6nK*4!<GwD;jQP$hInH#P7l_1_?XJgS{~*Tjwcl`rkG}5AmnL@0#{V2vunxhh3fB;5*dYREBm{uy;%^4SLQaS3+X=&<;ys%"
    "L@o3x(nJhpgKttY5ZOw*T-hetJ!oSYfA4F7fdR7n&sNyL>S9sMUt9_|mqgfw0t~@0I<4_`9V-94QFH~b?*)0UPd{$#!{k^j!9b%4I^6|I$uSBz"
    "^z_KI){qWpU;)H(N@I2@G~e{E<=tcQ@SstZiIfv+9}%_*I0U--cckEa1CZ64V-1G`!-L1PM2$x%UFWyzTT=al4IjLHKG|(<_K)~?ujId3mZ>K-"
    "R*iVAydf2jNH6Qh9#dj(YsBw8_hldYc@nK9?8pq5kCPN&o@_dhA5AL3%6>a!GT*~Al9wgTH5ONpOlXqCVfBG{pQ?0~pmB4VSEw?e;nPa~KLnL1"
    "`a6zPodf&?3krEbF&PmsOtc;cN4Bmk&}M=M7CS;pUp<B6q1aot<`Lt%e|>}K;9b}Jlv&)kK%1^fH1)NAtIm#ByRKyVPc{&qX!R~|zF)8pd7?n}"
    "9kP0&L=`4t>_^@EasQ6<`try!Q!xx$U|H>`qQ*YKn~MGBvZ$Qabz34G0!?KumzNh=61)%Af>@I!<^_p+K&Y=#BRH|U#s8I(+86^#n5C%Wvjyyc"
    "af7A|&U_U4oAtWbJ<SK}9VR5(uH>x&4jMFC=(?`uG#0?L8)gPS{IDNwQVM?BhQ%8RBt$wUUt>le%T*6o;`zfkMp77x?`YiNoa5VCy$0(g*ti2h"
    "trHk1oXvekO0`zqO)`R6I#4}MIqYR><g~B^$&*pQqsw*$;BsnkTs8I0U~-}9?d^SFE&0F8`<W0pz{X)7P1%6@6H-v=-NB^Z#UyKWU^K#(?}~SN"
    "gHBZ*-yXpU421V)pr9Kj2^u7A4)z1Bwk|QTwn>{1Bs?oRRG37!sd#ojWYn;Yud!5d1y557AFBfto~7*2437j?EjkO4&JWHw*1b)vF0)(c`o|`j"
    "t-wjO$Rv#_&lkCQG29E!@Sdn_5OQ+c*h@=>Z9?-pYvGC@NwjYA2hD4cTfg^@fNBy-04am<m>_O++aGrxVa@a4cU}jpu#_{lC>b-`VeTb&&-5}x"
    "q!e_2qww8F;_B;qg0-5Y9u%=WK;K;2mU!hrhdWLdQdhHnwo<%LUu=PvA8ec*nQErZH@Z9Ov_UAYj$~YcoVDXM3|A)%puh0dC?NAw`C+?+$ejCB"
    "PTyu3(t6BG_!5LG*PRE6k+JNmC0odwcT@}v85*#ZJO?&2?7305Qb<Bqrhgt#({y%#wWjt+%X7+Q;o!^QEWtH2Y}taz3R=h^hYs~)j|qe8HH_I)"
    "OoV=OQn2^N%?o$K<Dh*-q&L$w8o5n@Qf3;vbvvyOMT1fNBL1|);rf(#WwWIX$k*JO=dPG()QRLfRty2%M1%rB)Y<XZ)*#ytB=1=WXj4Gb!jC-<"
    ">VL1E1NS+o(D}kcI9c|?IUa)QGq&S6B8xu3HE%en@NR6qX>@anb$XUC((PX<kCxu;1g{a}q=7KT&$$fGEXlYT^GTL*m<~+6r^YTb?L`xVDLR3u"
    "(Q@Q(tX&E^yyI|qnJClCV=|loes7Be0x~8in`QcIHfT}ahIL#?rv1r0&b)+3pPo;o;}7lqKuV>sbt8>Xx!%#Aw?&cUFl<z)20!+|Cwv2aQhZ#x"
    "$IsV>wi!qCks=u`*!TN^WM3@(z}Ncz6hD#7N*MHE!!z3M2}sY8fxQEQ57$!BBgy(2=p@bL0wk<%gXhD-3Gw$dL(Hj$nQnPgb9XPthunBwf-qar"
    "J*D3rV#Un-*u6HzF+nWYV&Na2CFxEE%NDqtILUe@V(}xqPgU6mR`LKVwvuENPg>lbPwau}+#c-HlJV4B3il|m>Tf2Yz_n*3d;L$uJe&B5^GjzV"
    "PCITpo}Bkr$jQ;UzA|z*Ryz3;E5brpnv}u~Z4Z}IJh4iA`_;;^#y=G}qnsL{bB70DMbQ1n$m0Tx$r>%U8_^e^LO)|T12|_?7(Qi6Oy&x4&w~Zf"
    ")q2TVh+du=g(SKh7D|*ep{l)lS4f+}#uF+S_FGI&r9l(TsgIXXoaqlMYf&UB3-Sg?V}5*wdX8#u5`xlH?u*A)I(F~Dx@#+FwN_p$jWs;qH3rX7"
    "-@P@^vQ3~{l@z#h#Qbm%D<KduM8TcIqk!c$UhX@9ncSbpg*vW13N9_FyPVaUun1$L_i<^RxZJRe9j{DUHc(E)v#M9V^`~(XjVB0+U$XvxNuhek"
    "&@zuYY+^?OL1i>PsbTe-J1~avhd=^8$xIx(qhqsbT=*{AHan)3zYJxZo=5h~`#>R6u)Dy4#_!<IIW~MxVs!E6D5BCHb(0t)@u%PDKpyiM6J3V`"
    "bXO8vpJVusAX9)5F%nf%fx|zk2{%<i#Rs+2m%*5~OwIQ3Go=|hMFt%QA&Cc&2_OX<CWTrU!@=olv>XCuDxx^NS?!A+hb>dN^yB<iqFx||a%GTQ"
    "6(E*r_oOU_w#;MuRQACYrRe>K?YZjj4S`FE*Qw^LZV_Lg=exHD_6L=!8tw@+AQ;+XA4l#L<_mhTu#SViziK?x$BUlWz|T`qJ7zg(x*Y}Nce_se"
    "A4U(=VE#+|Z6US&m>a3>UTuYI*fnt&d6RcC_k1dLX2WWvqwri~H|{Pg_N=C6ZF$27af5k*!`iz6LMJ`X8V>R|kDxs)P5YiXOxfeya+mEqz0P`C"
    "zEu;GV8H_i;T2Ry8BoyhrY@2r$lOL*9y?Z~4U8#BdF1@|%@Qpjru}eU1E{e}&a+$#gH&Oc6&IT<7=HiFCy3DM4GpZa3W}D5fvNgE6cI|afPFn6"
    "mMS2{9H=zSr-@<HrkNSfA6DfpkSt|Q`dDvL2ear;7Cn%XbMZKz4cIHS0hr&ELF+>=IhN@VypXbEdg?Womui`1m~ZFVvwNmb{Z@Ba2qk9j^6k-{"
    "{_T0>1XcKp$cKEEc~P%;hQ(NdaIj9h{j?nZ014#eA*bSFF*tmvtf39B%utl-MP<`ErgDae{N{1@9teDFkQr$%J-t%%<x!le>U{b&x)|+Q{6l9;"
    "oGg`ct#I|XE4hJY4(_}ARQ&e^TTZV&qYiaw<+^kz8=fg`A8lZUb>z*G3Ccz=t-O`9n-)kVU<&q}`Gi(a62^)`8ZJ8lEGE8x=a{q!J{zY>uFOaY"
    "%C?zbD0x+0WZgGgjxb!4=QHmZA~a9;Vjhy;AT<?6=xT+F^F0+!Ay$IP{NMRekAI6tB2gsc`s9v%&HX7j$#k3}iS)HNY0zXX;oUM1UYqP+%5{|!"
    "O_dL8rMy1;5rsgmzdk_z4V`jWf#D{dyRIcar+pvX{T|VS%F2F8%`*&BN6ii%g<cb3p*WY|Vt(`wL7)z#Wi)P~-^Z5AZ3!Vylr46j@~>?MX3SeK"
    "dgw*9XQnR0V#QV4@LKb`GFepP<RVISDTPbdUv#!6$P&nVwtb+be92j9sM?xvfloM*v>yCZKU%6lc#pj&pgoCAamja?-h+}j_PFxny^hM*0(~ho"
    "$~(hj8gQ<F&23_N8%&}on@~URJQ;!P)xX+Kd;DA!uKoJLW$VcWbtPr#H}S;npjLHHF%AklTGO!m+edgv>w;l<6b;xlPjuEY5`Zaau_M}sOZNj}"
    "wAKa_$ir9rs+)^Wj%l*MoPYpiq&mC>L{FXZJAWU%OEO1y6mhJ(evQ*+P8`IjZQ=z7pBv#(DWkfPDXM|(AciO-R>6f5z^C7~9&S`<Yo!Bt2mw+_"
    ";`$i;N<Nm=@TNZD@b=2u{K@Z>gn0y;!@rMm)00?`PNgze{^^yers+li$|Z7lsCbrx7JAKJWBqno9Tzfy2+J}vV;P(~*Np`v@7~F%@(`@%oj0u#"
    "K1#O`yJs9?;FTmZ94`o<<q@b*#i+UW!478P7Dg4DU!6t&Z!w{cl%fZ0Mg9C6^aJVtv6v~DHB^ln%=VLj$4;J>yft$m^oLr}30}~!r|OkGnzsk="
    "3q$+^jr!tI0^ys1hp?C%`yaW0kEmY1LH}EI`3K5Vv0Gh~>qC`Jmj%{RRj6i|owq3rN3^XDh5Ec`J^|LI^4W3C+|31h8VtB?HS$9R<^iVb9oj9D"
    "EK#GUdYB)zn_%fkZyQrvtP&;>QLC}lpr1^~7M$;pL2$s#!5Wl3DRMgzn~if)1*QmGEeh8CdsStr9xQ8F4QI~gl-DAU%j-=`<VvHU)45dG>L`$l"
    "svEa%*l|U^YV{w!T>no*7j>aUwEfhHpDl1i{4>`Gw{|tvn#g_(f3!MGX6r>usGHodm6P%T@Io&au&5VL1o0ILDx`^um5<rcr2)u|wl=Gn!+Q?{"
    ">m9^*@)cIzm1tC55!?&>%Mvpr!;H5b;t;)pcdyf}q+~{I351x|(AlY-3e7jTQFr{etA&-v`%Yed6FR$VR;4La6r7pF=!DaC+_`7!E+>uie+uiq"
    "wOT>=OEsC^6oa^T^T3xr2_yb30tEw)saE_lK$z@MX^-->{#YK<np0E921cnh)4!|h1(~jkg0{N0#w9>u#t$@P+f%Sp!CYfTreL=hq7wkBOJ7#K"
    ")ZnZ-wR(e{(Pz?}O)FEpoXz5CAOfI(nm$hFXC+P?IhSlSVicvSU~eQZq7^6+dKL@b$%MS`f>|Q*2P+?P8;@hnA(xjmO|~SacH<#ujeO)Zb#{08"
    "L49+}HaTE`W>1v(VUfpcxfkQ8LTZjVh+(9RHLQOPL+rt(SU%``uNA`CYTsh_-Xsf`LmXqx!}h%oWh7THfc)1f@wHUvPP<{&q4zlaRy4{EE%0bk"
    "$s?Y#344)WzzL0dnLvL$8xabqDrMIO5UwI;GgRn3ZW=yuZEN8TH)EQPR2*`AQHIN)GcfmC!a%6TS`rQ4{8V2h!*z1J_IVG9>V5$9khuk&uYD6-"
    "(viZE+VAF-LKF9;*`pQ3kL9reF76`I{>#-vz6Ob0{e}xDr<|j<wg+jWIk>pzS834{1z>{-Qet&!?59G19s;(3U{wo*_QpdM@Qo)7uERCkrVYYM"
    "LeI8)!abx3i|egNHaM~Ap#no3q-Ss{)^5~$_sNbh9lCojXE=}}bH{A?bMwPmbTzZ+12mI1!@LWeBy7$Hkl9?#kn^#tr>C1-4Hyi0DJRVg>)^-e"
    "iS>aY7z7!yEUB<UM!RCUWW@2|>)(Umc99C)Id&x>KKgNc#9eE)Z4Dj9Bpc<&QEa4h64Xa~_K){()}ZU|8jmqAoPWLy`4don$*U1qm)DARIIl6o"
    "(o4rd!#CqR9km~H-B9hHCf^>YOUCrc4F^QNpYequqgTJp*ELJR+5pPZcDE2%DHQ=kL;5b%lHPe=SG?eDFY!V4c9VMK!NF}tEq{_Eg2*c0xfj{|"
    "6vJRJVfZ8)+*ZSINEH83-G8sNu1tL2$YpXruQ75uQm{V}+8<ESLx>+1r~;D*tSh(`C(r+z>*JsDc-l@L)yFRt^JKNebw`ZqL=Pe#y>%i%L4t0U"
    "-4Oc6<?%r!nNXwBvUNq3*|<XE9%L7muY9ZW;BhdL)6^yxmrN|lRzkCwoPD)VBVQ}kFt^K){{jO4=kYSHj;aR`&Q0=}xpp(jVV7|jw6|opsi1;="
    "C5SI_CPL?4Qcp7~W;z9dRGse*R?jWU)^rehJN@#6CJTyc)E~|lH?x8`5*!(3DnNv<MD#A+VRaVpEkyIi`!9_Z1uhJ)fG5bZGx`~!%n9P9mu2~y"
    "zXVNI17bdHy#BuyC5L>rVXR<*v6GY@QyPf#1iZ<8o^sjLJOy+D%_RSuc=5O}ycs}Vek@Bi%8#vwM$$fKj~4ZCHllD%6Ms%LLeFVCmwA3fKAnFQ"
    "I`=W@Gi$T``+0Ck#9qzpBjfbnee~;yz7p4+?X^$!!dQDAo(Kgr>JaSulSL<!waO4id9pp^mA96+(#6MrLr@#KZ_CPTOSrg7&}xvX?Xjod+jqaM"
    "X;UN9;3Wu!TxW-;g*5|x3#IzPgqWV|mqHz=9<#YOB$}z=U(qE-^O9G!@fqoX>9{3zqc;z2+DJ2w@|G5;R-+$9)Q+C98Z3)gY}0k<Dd1^P8ld)0"
    "{qrsfyT;v-wCwe_6%}#e09QS`U`5m<7bv~?ZkM(+|5}vdb2K-WWgZ{iYdiTB!^?{tWK@;u8WcVdKeh)$G(5dR?)%MGO-{!oTLjMWUa~XhqxXt-"
    "LHp4zgu7S4K>CbbFw>2COj$V>!2BI&2Ye{u9Ga`Q_@gn^k>i04AWkYV@8kTx<lUwtcC#eJrb&7k?S16IQ;S$9Pu^m2n$~I}aCw0m1=mc^2zK|+"
    "wiV+x$?g#3{4*_S$kk1G4cc!;Vh(3_V?M`I0R}>My;k6aN6Kr5>6&Y+EIZ7#NP*W#8drt9AC}m`_TM-n0yQxJl5Rh+&XH2|_?)u(W9H7`e@;(G"
    ">{*kelXrnqVVdao>Ff!O@YId#&W8#j!1sAHtuqBJxg*<U2}3gDFjz8Zhn>-|hiAWZJJu?7RdGz9Q&nB(7u*5uEc|jcQW2o&QT01BU>KjY<J$LO"
    "LA+aJ>Rz7cMcxXQT+VkK{+7(&!aP1z&_vKJQ;xJx%*(mA-ji_~Eb6fO88BWE74#%yJP(t4w-0(n(zP#(I=^2#eLs`j4V&WRJL=CuBP`v4iw>%$"
    "oeq4mm6xEgO9I&k+h#I_*kzqmYys`9Tq5LeX3~AqBSm+uK}aEqR!$BII8Z<uFcbDwhdGk5@8xJqN8UfstorE<Me(i=!81^}<OAa433TH5J^uO("
    "ztjl3xOM#Xh;Z4M3*x*88*cncO1TG|S!EYUnOmGZn=oet+e;IS-dU&UtKQM$hCp2v$m0aBKj~J!?m=??x-t|H2*p#YrfO*CA&NK%d6M`iV;ODY"
    "U2a{ggfv5?o3BWYyU1wnFwx_l1qlu(@hd>Zr`TI%S*Y8fqfaA^R)|w81Uhv_-D(&UV7s)&(shN1ia&&Ck+nB!apq>yk1f7`g8dSDS&93Y!6u8&"
    "?qH!P#5e!wm!L`MsyZwsW4}8L^yD+hJN7x~vwZFy!VgEpg-WmShCEIT65%jbmL%NGXz<_s^9;*|TTT`2&92JOfq?HSX@eyL*M~R|&*rjwW=oz>"
    ")PUa|L+y|hguxxq))IzR1e`weWw5EWVMO>4uGuHR^wRW~#e>#WP7VVT&h~j&Km$sz!31A7m0`EiC5DPR9~w$XM-oo4MKf|#nz@5faN7oqrWDr<"
    "sTmUobj$sJraMZ~LROijDSnDF*&=&rh=%{~PfVFu=<$7<`#<Q^#05)Ewm5oArGE?i^d0wo?%!vnB&K7{bZ{UUo{DDzt)C-7H~Hw@&jHsuQhwWe"
    "xPN^8c)l#9SS61n*DyVp?xGOcByrnZh-&OXtIV5WH|!h@MVKtDF0p@l;9u$hF+Gl@0dB2JNkB*tH^6~Z883V%D_W?>23_QN{iv>$mBya+;WHa<"
    "f~wOo3c>UR9SUCsXH=XMKgGMz4@7(AWjHPqbVSNnFhIW5o0AnuF8(7VU8zl{y}Kae$OvymV|J;N=4XyRxO}%A6C3Fwib>&jK`ISDNq;Go&Y{0C"
    "xsQbq^Sdwel$u-_XlDnxh^~r+xiDkgQ=mCObN92c9?F$GvoTGdQ(n;9|9OG5)jy6gr!W6_B4;2ysdww4Qd)0O??Q~Y+qk^TiE^(i=uq&OJQG`n"
    "m-G~BHTH~up(8-N?Z|HF0k?uBtVTvdIaZC4LoUt=oP02J#^4pJxfL9@men@7kDI2Uf@Yts$Ai7G1~B<KSqH@P@Ku!@a$Ih6Yclfipe2L_MyXp-"
    "<ek}nE~M)dgs;A_2k(J1Ik7hgSlKpRI)PNJZj|B1Lm;7lW{8;cer+{2G37m@<U)Z5+qbEIVew?j1I$T+cKzvzC)cvGuXfMQpNZ))&Q`$eXhTlP"
    "LJ0t!d0v;9iX~(2Zl{l?GFm!8yrRH<MIJu|8OcH@{thMrYD*UeuT}BO1ZZs_#VhOg8nX$qI3pN1d*D;@jOZ!ZhDw9z!mJP*n9o}g{-E2_%heHv"
    "Y?O?s*``aHWW;fELpP$p0wQChQpL=xoMf0LdjNryh7-k(EI(@UK*n{u%1Yf>@SJqs^lx7bReJLSwxdu4JJt9-E1g@i#l&};6rw9Mcp#266EFRw"
    "&iLDh0;{T;yW)TP&!e@Dd%EbRO{$)tGGRbL9HNx_Cz@^q=_<!<DF1@7n#IG$>@a7)u+1j;QT3T1DbkJ|Q1-DO&N7_&k$j&>o;2QTTi!!8+7=OU"
    "a$ooI0WMJyh9)O!6dh~A;V>67p075Vy!xg%UWrqXJY@$|R}7>~`lv<vajL>ltT$9Z#($@)u$!L!f3=U(dFfH+i<Dm&^&yjIrcBx#_bAMj>l672"
    "9I=3aMz~6ry^P_(Y8@@Y-^a@-M=aIn^`v<i9n?I3G#R?qU1#vDX6K>hl5Fo7{mMh0t!IkGqNsm=G`vM=c#~@H_X<=Orh9c1Wvd3%KrKMrYPOm_"
    "vEuhj8&v{mJq)hoRzr$>T1V|qd)W%0(po;^dje|OSHRk<ZDM!y07O%Qu=A|-hu~7zv{jibz`@Mf&D|*2WhiE>TD-OA_~*xg_N0s+bI2Lefy1gi"
    "FK)COj@wH_a^@*QW+V<~>$?mp*`VVBcoGWy{agSBv6rE@BvE-CS2JE#FislnhLVMy5T^RMy>U-Z$r<*V6FVRkk_EcV0)%)}pLw^(MJAss+V(0&"
    "GnQm1sowIJsUUw9;Q<-CJ&D-K5JT7cT)u^Aq>WXGqMa%l{=8(8If@4aZzI2gXq76v0v6~8El@Fw&k4>PsK98H%QNwPxRyy@s`<+qxEM;fPRd)#"
    "sA6&TB&#2zgr+|5ak+L3+T~dxO|yFle>`)U7besi-x24xTne1H7*|o9zf+xvb7a5l4I`xEURGwa#M8LmNeoarRGi?v*?Zja@2)`|EYrIGYa^I$"
    "fzUkwT5Eio92aRzJNNK7nf%o{nevA0S`bms)0MD9aE@$bD_+R>b%#iE-9l#yZ3#&y66|~QT3OO_xo1D>*I9{2Zb%cuZ+n}^c>@VLY>f45a2D;$"
    "c6Z1mN%CZLPrkq-OtJ{9^~2p*hGOlRUpcg-{dc)u$Dkjmzni?s3q%a=z$vBGKNCV15+rKwzQxc1_+OLg1qFr(Vq^b~3{NJqoB?(M_9SU-e1$?5"
    "NWqq&sk$3n@vm>O8bngQ<;sD}h``VQ(F-8N$I&+}*m(03fNN>xo0R_{{OIu!H}}a^WypxxPU<M4=D9eluQEWA<URf+hXUdUndpFFcnr6D$zqp<"
    "sSAqbyFWKO{>v0Harzx>DQ!~!KzQ_*3i{dDJ2NAz{g!Y4A1FV{e74OD{>Ru)KgAe{zq_?8&d*oDEINd#6sHj|KMSW;35fKeL3^qID?T4EqLx7Y"
    "#aiO1V!`A>Vj%VOn)|3SuPfQ8p+5(*>T6PxCUYlrT{|<^?p`x+-}$oz;RPzonm0MRqE7eAfb86nA>2XkQ?S$ON#pO0kMWzwA5o$J91GG;@PvzW"
    "p-Ai>)K0>Z`tioEMsSia_yJ2H<nsUXdF3A5fc{#NrhiQ89az!QoQI$emk@7tw22BNdqSLHp3tQX`M7JBBMh{Ik)NRbbas!O&?YE^$V@g>nXS<R"
    "Pz)yV6MfT%vE~WIM40n9e|yyHUiOHx3*afO_H3C|&I~fS<rz8wxY7r}Q4~%q$0R_PA3@*}R0d9{s9XHYfRO4wye5p!;Yd}2kuaJi!uTlkpI?XZ"
    "s5_t8t1L6g78fajQ+sr*5%wP_h`|4Wd|!7X4ljr&9w0LilyzCQ=;aMMh!$YceH#owai@ZcjM|`yC$sOF4j0~cS5JfOGZXon|3wXFLKn$4f$n8g"
    "`}H)m3#kXi^VxO1$7nK?jQ?}34QKx?P$t+!wPCn_C?>2FG<|6c$g`zo2Kk9w(O2WEeKS=aatrbBI1|L)UEi3wMlXEA4o*F1@&Ep%H^FoQR7g%j"
    "uB-yOF34mI7Z~(aR_{gjlNfD}MDF6xM(a7%E@Zl=vGt)h=p)bFv8p`Em%O@#9z$$24#jq@xHJB<M2459jzwb$qf!6o%(2EF{=x=I6kf=ICu{JR"
    "XH95LR0c|YydVXlIt$`tTX*lAg&=EJ0?FY--ZNMG9#+5oYA@p|XME45;5=XXZNnqi!`fL?q^uBT)(co(TGL0rzY1~+j04I*Ec{{{3m;|FC-`sk"
    "b)Z3_z#gI%IXWaajPpm{8`w;)79eP;KwOJLn0aHOJZA;i)mjU5R^mK#G)RmBZIUDxJDy1VAMS>KE>qr;<n)cmXn4=&S~6U!OD>zQSvTrzdqXpX"
    "Rj?*&7Q$_}xz$kLZywB#5@sYGGGGle>us`@^}>;uyOFsQ&S?QG<q}eNurJtuKjHlG60E<%F1i!63-WPkz!jL-0LFH){>C7X2#vA7t|Zu6{@X=c"
    "ak=l{Jy-Efb+^r_WA&`xnKKjuI&BhvTo=W<^v^3^H<X8$^}|E2_i}eElS0H17SD@@;OC9!WuZ>l)q<joeUTlB%;Qy2s_ln5-HQ`Xdy;S~2FeME"
    "uvW|d7GMRv^tn>W4`)R_mtmu8^tVbmY<$^%T(xC2be1SC9V5Vi2qr#Bz)5H)x{yceE7aQ@GQ_B114xclW7`=shg|!x{ZU@QByz<Xq85<aGLAA>"
    "j@gw;Y2))rp-d9WoeD>#t~z1Kf##`rL4=<n?Fu2buNEef|69|}i6uIS1HsQv;~ewcdqow`SSyu%J+&RzjmFd%ot!vsjm@Z3hb{6KKI5s&{dH&H"
    "6$6|&vKmddAVCahh@x#Si2S+Rx^KZw32V(Z)!^xf7lsvb$dz1XLG~-PtzliAX5S&7i17VT&oKl2l-^vx@jOOoTnaUQgbzYplL*XKva+Biw<Jjv"
    "QX9n}sag?|e%>)%(!lt2eb-+n!x2@#qch3kP2*Y`%ChZ*Q7cF8Qf5td3~IZ~15;1udC&l(a+P_8Lnn<`@>k<%Cm<Rcq%Ci)9!HjMy~*K20sN)3"
    "+>IGS09k8Zmt0?n2QDa!m{+TVAyh$tHlEA`PLhHe=O_H$w@zN>x?+pDR%P~rr~ZEh3g74QCG%J!7YrFu2{oSMNSx&J46fk7948R@T|b8?28cn7"
    "4l>p8VP0vof(QL~pIKLD3`*yHVn{y!iC)=?GX>yb5Ai}4vq_cxY2dsb;9sP@qtWvgE^+i0W+;Lv1Pnl*xHUaMB*Q%+%y-wSuiJiZAU79fh8%;Y"
    "55Q+0kdT0w-i4JFNp%vv4=Uob9##-h%c038;7B!c_(&lU%c-zqdEwPsCAcP84yOZ;LtQ|+>OW(|-yLB5W_uxNml}vWaMz~C+bj{>!(>XLMQZR7"
    "ldaQw7M8gfdpy`^+-Lwlv(_Fmw<?-r&FtXLd_dn9cKI<Z+cJG$^yAk{kjik#{dAEg-q3j}nt?IN8W{25Yl~@O9rgtm^@mTAMs-x@DmJSuBxm30"
    "2YH0j{}Ul1$aOtgnJxr!q&Z~#XrfHDD4QvNY~7`LfJ~jgt<uH7_KQm1PUBjP%aYt%NvW(T39zzC2P_3pv$Qo7Ji97CDy)4!_xJ@t?%G4#;@HT="
    "-`VA0sV5;S<Y)}@T}rPA<0g;7F};PE*=cJxcy&SW>yt`U{9Z~5XflWl@B;<Xf!;)LzgjIjRWX^;@BSIhwcB8F!gn^n4cE0Rs*&NNb_<5cXaf9L"
    "D?KeZ&US$dhQGKrXq+>QpSq)M;ydv;AslkE+^8ED{q7p044hb<N)U_*;8_AnYT+W_-R2c=#sYHUL5)joH@nHp5<Yih<3g5cMs)ONvPCQ3MGrwd"
    "IcH14bfA&xEX&mnV$~H-P7`Tz{@7{tt|r)I*XfGaFn~l$vHOniT2J9jAhznec~EXRnPtsGZx_welZ5eug9H9~$+>DUlGPhQZJ{4xeZ!%N*pnzg"
    "$J7cb5vP-)4yx#=g<5m$+%%f!9EwJ7*mQd7Zpt$HSSH`z-vfVnwu0CV&^O2|svUZ3LfTP4mU|N9r+Q_mhz@h0F<iav%s(%gq769EdahngQjV12"
    "SxEi9=JGXANl^pG6yW#q^`Ry^9dya#$RD_bm2>0jKPBYSTx^pQ+-{8og2sLyzccvCLQ-bPKyE%sJ*#_K#dS(Em8;qXIa?mFiR<Vv-NJZ=M8O}@"
    "3{0ZQ>|~EgNi4a%+dpet!tbSauk7(43*s`pG;g2to}EcchrpYYP<rsKNSRDs$x-Dm@-#cdXZwRf9TvLO6xEv)@!{cbpXp{vmB=F$`I(fLoOb$}"
    "ean%LZQjrhdrr4RQL=ST4Daed&-eEi5pthbN1_kgy?6Pmi`!4#WqlcFE&iHOgI8GfA42-+-e^x;JT6j7_7CD99eOa|CJzR^Z?sBOMuaG^1_(wX"
    "Iiw-BO9CT(WNvw^2Sj6m6!I<}OHeEOneq&!G}I|;pnchF<HIWK^fTdLCqQnMv*(YXycYo(2BPl3qN`XV2W3emLr`J}lS`H%Bi~;3W8q8Ffxsed"
    "U`W1cN<AP&-@Zt)@&r+>|9i}3fOjHpzAG(Tdr9Yr-S||h^kfnxNV#@{>m#5?Xm3^2!E3e5|9~%ClylxX?w^rZ?$w?DhQe@9xmQXc8s@R=P8`a6"
    "qw3=`dR3X|AXjIYCiG8nYV0j{2-&Gph*_)h*128GAXdHiO{vB-Xk*7eJJ+Ctc0s8cMn89nJmMq-F)%&?pa@{)+m>fUSOAgibV8OG+$%&si8{z1"
    "${xsRR^a1?w*?QjNl1Pn^(b%f*gL6cE&R1X5QU1VI^$doKjk+}?b@?Y-qH6`P1S!xj%qQ#NodHT!-G!`=zNM6IAkvw5VnWSUeuYf<*C_HeA_<%"
    "*CVWlL0>oN0vk;>zYuSyxmy#8e>$s)5aqYEDA+s<WfuaqQjgYM45YImNxtovwN(8T5mt^EOQOb=Cqy79rMH^*6sXl4PLeg2F7ZIrK5XWVBmZ4E"
    "o>#mV?rb+WDQp9+E4_P)v&|X74X0n5oMZQXsFDokGxVlPON!Fj&Vrq3Rd)2W$NJJge<|FCOg-3$cna+`j&yT8L0RO=)`~qj&no;dOE`T#Pz&kF"
    "A1<8j*bwK1Oy#R%MoQ|OC`vP20xuV}M$+b3z}{;`M@q*nb7oC<bxh-T6$RW-lerJ-cnr96a8-GQNmQ{T1XQnOKGz`LzT(P`M4Sd}^f_W#nLgpF"
    "5p~0p>PWivCDvh{aAuU}S`7+qvkUC%%AV}LxCS-LL!^{xc>8%Le7pdKj41NSS-tmh*+1vy=TPo1P}7Kq<tOz}3GwD4dv|A#&c(EdU3x~b+j=R2"
    "+4Zgle?I$i`_~5m(bOz?>55zYQCvpHNNSDmo1m{bsRA4F*Rj9Q!bV6cFvzlgu0;qrJ4PTHwAYLl&c`-el^AHV>WRa1j~f?pHZ*5AC1<jYe(kgn"
    "$$BegI-e>!;F*n|Ip^Dy+n8E~1_hHeQi{Npz|UDZIc=PFeK1<Z6rqLm#od;lq#&YW%cSl1X1op^g4)GC@s8t{t&YoDAw73mJ9*an2A^Sv{;<n9"
    ")pyBbQK7s%P!rpvw);+dihSR>op#1Ab2bXD?j3|fJ7_q+R(921&krX=z+~k&r(s)<g%JxUwLQ0U+kO$f<ExS~^@qfJL`PJY48FTj83pTId)6Bk"
    "W&!wRP{NoZE5Fc}o_l{c*3f(pAF9kl(uKuKP<o#yKI=oqmFDdMrT-aC4Hr(HfRT!#E~xL~57a}I{V0o%BFOw%Z0W@|?Ju-+xJ;xNpDxo%Wf?>R"
    "THKIg@zN}d-ela=u$WLKQ|v+4P*PS*%E-iOQxR~O`t>r+-ys<^9RLeN1(e{OYu-or_W%hAQlJk`*j~9DzNFFh^YQHcNHWO<Po|gA->+8Keg(V<"
    "H9Gd=Dhy<`prSJN?v-9WXE81MR0fk@BqpUG-TVr<^pNZ#e<j1B4X6+Cs_|A3(7We0ou$7?-;oEbZP|sX7X_Y~_=%TVJEb~=k_%}9n$n1}az$9s"
    "3=*wrX+_h?>Z+wA#VwGTe+8o>5D74vtfpCB&1g|fG-!|}vf3C=w4|a7YYn@O_hMMokdHXJa$tjlfJHEjw*Nxm*1|aPr2P1l%QbOF-|?ncR$K|j"
    "0U1T?YEEAk?qiMFPGRT2IFapN&->TY+TESL1TB~CRd`l27gULG!9`wWP_y5##mbWcFpT&H2m8mY@$-wVSedYU#4SCil=<zLHKG{k#(mJT1E22L"
    "Dsb7_2ft<&*fkwz2mM!YXXN70Qnx3PuN(DOzVh}R?Qovq)`6i6ry4`QeuuO$Y)uT0TxuNvlX@1qS+x=@fYuasb77~8GxQ!v*K3ZKlG1C-U?aYn"
    ")#|Uqpu4t#PjOrF;^lYHJDon8D^I4N5B+bf)jp~!BiE&!dwOm6%ZK}^`#dzBJyhGVM*Y<2H4K=GG2xPIeI|j?EslmGrru;F)pV|oY5&H$@u@ST"
    "#<(8-huoUjwz$vK&{*I@K$oe|=0&v`u9CC#MUr3jnoM$8ppZipHqi9|Z$#?ZK{=!Gw@_tJQq8r7cC=PBy|;7tMg2yo0}7_Gwr2}BmF%i7E42AD"
    "Fpw^y6bH>^R>S@ueW{6+O)X`!oHEmH46yNp6X9UF-41Lty!s$ChydSwIXdJl4OcDJrIxt-0P~Rk7dI;3j_>1cr60^>xSBi)!Eir$#OTS9Y~XIJ"
    "dYRl*I`zZ3Rwy_2O!aOvorUNVA7reKW>Bv1@NtQ6{d68e=PCbtf(i(I*4Ub~Fq@wppPa99S0h+d8q2SE!1z#Fsk7dEvu-RC<ww7+8gbwNJ}F&z"
    "QF|J))U|EJ)$Ul!w$&!m6HRPS{2&+@_1egPwJ)hfHzzut8zkNxONz0uMDE|he1zX?x%S*GOFF84!04?OAO$qH4^S0~$FTrx5gl90N;yZ02|ZEv"
    "H~12=V~0}xl*+;x>RovEq;Z&wtsm5B!q@7XmguKPdnqDJbJ7pf=<ZH@dR}3(Hi4d5JlH`A4S2V4D?J~PRrO29*ZI;It02c>45NKK#H028s;U1%"
    ")8DE$B<8|3N1&Zr>p(F0XVT9yPVkRMPBoo7UvM}k8+9J_fW3i>eEX1pl~QnG6e}MZ)U&ij=FKGE+h9E_K#ULYRQ|s>l5Sv+C61rv?XP6v0lBct"
    ">Bvs;a1_b%FpJ}cp~8S(hrVML6KRYkW&{XeNJ=u;WqFe!5Owoc2kOTE(~2LPTS_uWt<R@I=q>LiaddbG0nTq$?bOa>{7uUe<I(pbqz|e&GV#N8"
    "OE?f<{~jQJF5PCv#sXB&B^sJ%HaC%QIvsC0_>3<>51fkG;VH6%J}4mFL!ynoSg9E29-?Rf6LC;ZjOMdiJ`Qb@TtlV-neWQ6NFLsFyvnmR|Ix}J"
    "m^JmL8mhG=W$f{~1_~YU59>r461Kn-C;UMLJMt#gE3QIJ4J@)#JSObc5$J$Pbygyo=xP*kxHNutRI4r1l}kt^Rr534e+q#<<f4-F#WpuyFyA1t"
    "&q|8P%p(7TfCCO>ViiRP)FAFOOWnC&HvoD)K~tz^R{5oWto<>>t+{YUN^r|34mEM!TJ2%tXW2_KCl{@wjjapT>yogT%4$!Ez(-l7#oJ`48kxZE"
    "B^{XoyB7fpe;R?$!g+J$-BMg7TS2K@@~d{7^}1q~zC-S4v@oXmcj1<N;WM<Us{z#MQQ&`_c38#O3@ur^jrQb}NuWz#Qk}M~9pn(BX+<g8y>3IL"
    "HuN1H*|`F4FKfWy%|0nlMF_IC0+)1{h{;Ey?(2nP8xYhbaMhajR$?BD1Ezd!qIwJn<x&EG9s$w+4$<k1b{Lfzy1%#*r<*+%cUp?LL5{=)q)h7Z"
    "sK8pDh*xRBaJIA1O=@**uzWQmL9c{k<dZAJDq}mr3eS_$2OPlMMYI~aZ@FQytY7^Mt0eguGR6xKBdN-GRouF^lEitX`IbCLEoZE@nq+3tmYu}2"
    "`0ri;L!fAQrK9Nx<&ZP0)5*#gZ1fuXNUPj=qg+zNIEwl>QS=<i8ZqC(kAZGz9yHD%nLNPZ`3Qu%2^YP!N{O>Ghi-A!N0S7JcZ{!DMGg0P!)_xJ"
    "U}>WvNPtuAkNcFoQxCG3Y?AvL1W|2Y%qandjVyv}@Eq0|eVZNzlnB+=?P^hAI<b*d1O01m(q~)PhXtafhK*Lt<@bams>tV&@-;VUwAg{8ZjoKR"
    "CphnT5mB-lAnm;f8?l+Hiz6vsn{fM&#2KNJ2_Yq~yhS=VI&fXAx774(l_xVE-zbU8lM;UuA*qe$8UdiNn!FC(0S?f|dVHfB&WLzsRtSn#QxcTw"
    "XU(Ho1Dll<XDtBq@Gv8q&xSs=dC1nXMHdd{6IUkaiYIz^FZ5f=tfHIBNlyr6R;VPa!h%<@CULO0oYS8-F<ue^-NG9O)g8*PbW6o|a-r>utt>J&"
    "ayT!nqLMWx_(AEP?LxBO=Km5r4_Zf4eb^}KRmhn`@i-xrGx?q6K&@A}mm^9ECc)fgAf$O&G=ninYT|+`VTdHu>n{TxMaG56x&7LnySv0Ae_UxG"
    "5Ik|P|3qXJlo{|6J1f{yPCuXV706PgV=>Z}0MSYG%?)?Qe`#T0k_cwOJ^2X&RR1i*18w{7VR8D|mw&8QN;`YRWvQ$!5`QloHNZQ(Ox1hddP%Pg"
    "oV^W?FNh<Ay`O}_Jk_$iNi+QrF!UzdLtM%G^0IA=0qhbOYR8}w5n=@k%F)XcX=SN=JI}`)gBMRfuRm5nkH{%EGeBDN3^j{Ka0p^ugHBGtR<zUZ"
    ";0v4qyhh$>GLT`I%VC9o6LZuDa9J_w_2LBU&=({4?ckE^{xeOm>(hsCVgsADcJvewELJWS{Z8z+p#X+#6X8fB9&l&0%OeHc4BkRL`aW_@vw_ve"
    "Csa?FEFvRgTDmMb<1jvfb6wkjiJWJF01>FZL+__;Og=Op7xpA7t=lIPXI6F(W!uhfgs1@T{0e6|(|JLDY5o5R?$Y`(29FA9uX9ViGf<Vw#08?Q"
    "=qFv-2<lYe!DN-`p0%lv*zT!K0O8B1;_MrYjq%a(xk}Yi9LfbY_^JTG^rqlaRj&1*Ezjs{k^c*3<^QH_574K%f2KGRtko#ao)mEsqLm{;`P-GQ"
    "g4cdkZ7$s)7V6KRBGD30E2gzlHZKAa##iheJswf_CCN8L5>T%cP`v3R-VdSv2dg!GG;))?cWYO2s6DKq*FnvZ`iSh>>%X$y=#3_MGT6TCDXL?;"
    "vS!!OE6#+nsedPoJ!zWbit;kG$!jrrw3CY^2sb>4u{>)uZ{8i%4qe*@X$221P=~}H0;if3DH^+n5`l1f)#6Tjz}lEFJZZzalW%SNMd)VgwmZEZ"
    "f5DOw)ym)9A(?(p#u!z;en;JF5XIYJ!5oHMDY*N~3?y`oJNY2LH3g@bc=sTLd;yM)vlX8@KRb||tWp#smf`4TVY5wB^)gO;eONxH4HOp8PU_t~"
    "k5z9`TF002?GRboWGRjf0Ii0Xy+i&4MYwQ|1*0x&Kl=c%luz-dk9Md`Jn4j=nAuachw~RVht(lbtsT6V>MHu;VCnv3>WP$;yD)tghcw+xf12)T"
    "0-`IU`{;1a8CrYjZpRFY)_6Sg+ars``&n3XmBt%8tXs@Ptpx)zE?DoC8v~vRe*&IDZ24!*F3o^iBieq0*#Ln+mLHDceEA7to4Y^nIj4U@MW1LF"
    "W*`+cVrS=B943CfP47|4Q>fM|`=u#%=y0RffO3-HgZM<gtVuJSKM3=AY6?N?l&!Ks(3LIu_(#9`@03#qr4TQY_gI#Y-Pf0#u>}w1G{0!rJM5b_"
    "?PG${v&XcU^P(2XeLt2&bu%(j&eFvb6txE*VMshCrG>Yhj)t0r?fC4ts2FW_5q$U9fU~+rT9)zEDcK|{r396;GdVshkjQKMH`67b))?w1>{@`t"
    "I7SXLpEJwSnRSQfjt7hodU4AvQHbS4W_e~TISNViQ-ub%?HGj(%y;r`W<D=)A}N%RwUgIIYKK3E1Hw9NrKx%yV?A`cg8U#_bsoxKH8Z`<O?<T4"
    "VZ!Zxi=DP-k9iKcJdiYo$-czP&}2q4*MmLuPjhpFi0Rg_fkR2UC~C!N&B1+=HgX!jhbD|FaciVbCm%665QS549X!0L_khjB5pIBxEKSeVveHqs"
    "sxzlq)#DqROJQwFUsjDXA*PV;oI>{5Pa=Y09ys_iJy)<^T3j}u@B2au-q8VE*JpIbnF?M<5ues}tMJU2_Xf`2D)azY;@aT`1A1`*le+deRuSRH"
    "pT`UeE3P6%GCHdnI3HV<pK4fE0f#u!Zhy~jwXiAxD`++CKE+G+2o<@Ne{%};Yk(RR#x`23@F*fr&f)UZtjKDO%N_AVd^SgUdNjff%v;9cuB6S|"
    "_j)s%2*8AlZ3-ZgzJ?#Qll+j^0FzboY(+^I3y#*_B+2$kLdAHk3M-_tl|#W-m=@GRhaUO&fD3P~O9mGU)|G1=@WS82soElIYpXiLq6Y!!Jqmzi"
    "jF8*P)hcReOPzQHn*V%RnQB@-?wZEYq1X_Eb*U3@9|vuwgA=#yG3Z}}oYh%js{9<APGvS}a=n_83Rm$p^k*O{S6g+Y3k8Aw%#mc2aU|6#b3R``"
    "$ClZ0$iCj80<3$2it__AgTK2F@QqEdtzADX?9}@o<(`l+gIk8w!d;m+ahC{EU9W(5BSYRwP4y5Mf@GoqMQcyMzdNfy2^<Kl9<<CiZdlM)1u3ky"
    "gz`8uZP_As=KS?}C<ndZ5>J;g?qn2&p8dvZd_#l{$Ya%C)#Dz_bVs^xI;qz_CX*3yGyNdHDvO2kyvdUB(1x-Hy)p1$MtM9@L7{|8cjtj+`tva("
    "%#s)wGGj(c)Y0)E1R-tXY4V!vhz!{{EHyHmp7Nib`qwEG#GS}WnPwPSpw<`OoD~3)C$`EoI!HKBvoxH0(ljA(N4#|-kgodx#f?1#6tR3JveAMa"
    "QL{IhQwjZUR+Qzi_PIXX@`DQ}M{rvlyFXt&7@p)N?4#F)OqgG30UTU{g;kJ)k@r{_SFUVeBc@ns^#;53pr63Jp38ML@@4_ulTyP0vJ=r5_KSVP"
    "x>61m;Bv?Q4^PHT^goY7$`5*+Vd@Ko4bw3<2xa>I*yI{CQOb)9PK%{}$Dj<uRg*!qb(Yrd$(phT4}zzPsS-Ef(H46jY{l~tefUw8f%T#eeyEyr"
    "UKGyE3((3Cg}0sTA|k|HD=*<0rJUVGDZo?M$+!38+uPgsDUF%N--Io9h1I>GfBH~d$~)X^BF{-PJ6YT*omkg<sLn9K;sElMy}Cj$;T&^H4NFDX"
    "O1Yq7_{@&Uhrn=8y2iy#6vdA}odZ`$Dsi}0U_*<j3VjnJ-qwnm^9BY>Bp^cObP&1`^fHwsCjzL<P{7DmV%x{Eox`F0GL&uZ3MfZc4-H!XU`DIZ"
    "IC}S>7$@LU7;Gan_Z@}iz#pR$md+=XUQb~e@Z>RXOGEQsn{tCufK_e%_hIetys~ab5#~~}@W3=R))ksKF6Ai{u%970ENHaJu5AV1hW0gaX|vBi"
    "bF`_O&7{ILomTMKIYY&uSJKgH_ym93FB!?7y5{+}L0>rI;$BpUHAaYP$e`)BU>8-$-5d6&DkC?xIHs=2a$7Iq2o_{mhWdzI@f$edLTaGlQg<r)"
    "u#YGdKczc==?7%(+sJhlYG(`UU=@+UWuJWDg<yl+y&P_&KnhBxHQCnz^#Y?M`?1r;%)uH{lXl{_2GS*fVv+y@x>}?5c7Sf?SzzvmE%uP(52L7Z"
    "JQ~KsqWO8|pFy$axu+XF)PbVCPDCTR!Jg!5woMez9LpHHb2m2;YE#RhS<J&iumM$*Wi}vbXZgH*WU0eONQ8}=K9xM5AXmvn+NU4C;F}ZKg1&a="
    "x5M^kOcFi|GXd>zlP}R9_q^A{_)^^#EuU5Ckr5POi@6y~77JaHr{#1T_quE8a}Oek_EG6NqluWOHi;=x$-cBg#m8pQE6WE;gI4Zkg;<Jyo$jn|"
    "1mM$*b?QU8efh5m(pck&`FwB5@4vs7k5Yi0BLlU0Q~bdBocmPEZV>qBw}U9iQ{qiQtb@-AX{4q>`&?`$%(6I)11mh+DKi=qedCy*nc7wPVvF_b"
    "cW>$x6Rah{)X~msDhQ!<1r?y!jk}#rSo{~1RNU=$@5)JH=r<U=|0`oaDpzi6Q6G^7<;hogLmV~keD88x;qq@o%^RJ5#3id5)50oU%-E~F3jt7x"
    "unqlqE8F?02VQ7^vB6|f_8J}ICSWIDkn-;cx=#*6?sOd=gH6I&4R>!_>W5xZG5;h)vu~?g1h!_MfU=PDT2lZFq}EA(rNDG7n`D%D6u$*Uxp3dP"
    "R-Y0Y7H;b5-2O|C(u%fjuC0osX~>H3)GlS6EkQ-(yeuddj%~Q{fN871pGbZ@mXs8a0Ks;`H2(x(yIQ1xJSykWO>t2yibQOhpZU9Rh$I<w5t}ag"
    "ie{-ytdK1c^=DT+``_45=4)nC{j(X=F@t-OwX<<RVo+rBPMJUI_G+#P3qBVwN0W|Ta<q5rqVkRO(3qJvrD*yGB|-laj?n47egf)OQ*ulw!Z6yr"
    "lxg0{Gg+hk*=N{TUbk-Eepo6;1}jppP570)AC-5l$maW`$o-WNMZhRl?uRqb+%1+g+Y;vp)I+cCo)XEc1vS#b9Y82CW$21xe<n1k-p?{su=|)9"
    "khr<>B8VzjfH<2s@Fb_7-be7AeIt0>Xm**)Mw%CjFD}P3YQ|YD+&cum=Vg)L&iY)>LBk67!R5KJZTp;E$mBHLGI;=QiW541evYYUVwk|WE)&M7"
    "3DfhQ&9HGhYa#8LPRxlKrsS{&j4LFeN74^Mk{cfUj=YkNCaSnEP_2pW9;<bPU@JJ~Z)ykZ%&5=2w8J>d%6Kp=#T$U;?h39y_AtaM2+x$#<(P)n"
    "v3<(N#fT&j2e;qJrR~o2;=>8%5y+_qqPFk<L3{<#nG{&yZU{SL&fm;1%ZnHL;Wp9$&ojM(pv|>>Y&N6TP)Z_>l*UKX!yh-gjt4Nw{<Jc72B@~Q"
    "!2!~M-omRMj7O!Lbs!7^V4cyp+v=Lt&cDzhv|Qpg|1b_LQzBz*Qy{OouLRE_sMJ8e3Y$wdEhbq8z3TLz4%p9Y!(-6t=aiX}ezWxAYLuxEgoV5l"
    "Z@UP#RfM+$DEii_s1_P+Mxw=^etjrHNy1H!?kd=%jh`Jadh4Q^nFd-n7%Fl-BKt_TaY(#4-K2Qg>@4wbVETDZO9>{~kSK`Z9w-dpA#yb%&{*|l"
    "o?9z*kcUKQr0BXIAW|(IhuuzA5ft~ONAWPDr7;4VQv8h)=tDaQ*uCajJs;2Bg~tFG6CyD>g3T})=RmA!Rb}|(y49g96Xdj-6Yz1r`A3a4iBBZ4"
    "fg0KR!e{}gI9mvU<d+mmPJ?d!RXdRahW@yHsg=L;qe9AV>;(z?7TGjil}C0mLn(cgWEF{qwWK0hUmWVT?o9<TXB1{i0eDle#nU&5YR`e_9CX|u"
    "ld*T1XO*IiC?zr-iCLWNFr8N93oQ`<Ter0U$tI=jyTI=Gu8IHnowr5%I@yUnnZT^er@Fb5FKri{P<0|Z8ezQZPH1(U)TJ^7^<r+W@7~&_0YeW&"
    "Y1UkYAVVaT_9Y4btqabARvx#0(?07-j1A|&a70!42Vd58k(Qi)lJb>IBx^d6`<#$kQKp7!e??xrL<#f1V9a$iQ?=?*xj6%WdU{L?UEz4f^%_bs"
    "c^NpyWsaPoalFav4Kq(#Hd~`30VWPN`i=?ls(6s$){(lYD!X+0AIBHd+>VHBrj=3kc3F?iFz~&ff{HLUh_gkWj8G*^AeXPWdIcPpG}x-9Nfo&O"
    "F4DFf0RZGPo$`e?&z^I^P=ccw(8ZYabSZd2l6u)h0tZR;&yloC-+{-d?uTc6b4WSn*5}d+mix3;B3%#QrVXmw&SyyTFZi|-uY29!T<;v!s;ms<"
    "oS{HHE9s}jJ(SOEEHYXa+crCvpwpe4CyK)`o?A7jB?DcoQH40W-z3)fXFvX}G*fJOy(!B6--x>n`G_b`gI94ev&<@D-npVQXqh*fUKGG-JEb-f"
    "fdZx#j~i*-U^vAR5r>u5X$F(%tZ;ZJvy-PSN{^kIctG!FD>8I&v*aq8h2@_Q@`Q!a0xa)^l#8jX`7yFD=On9_`hWkuqU}=a^X(ze5k<1v=>Os;"
    "?ZB&TWz!v<!{j)7bIO7cvrdJjf}f9QIyOEOpHaLIW{5|Cg(nXiJQ)l=Rs8Lb=E*a{zat7>zG?*~nRD(kA!g6Owy0?v|3NkJNSEqP3N))&Xh56<"
    ")=z-ZDbdLk?)~F~Kh@}gJ_cIukwl9wrYwjuua)vmAUS}p)XPaOgH=f$Qyvx&#Vd!Mf5H>dd5jV6Q#)`d4JRN3)T5PL=cs7OQCB%#A6!r6_cgyl"
    "|CCx)L%{oBm{&xWwz7S4wkl)m_)KTND=dVmFlFp5`<2c~&N+|Bm#*GsbCee?=W0$xZrl@r|G58%1@(%Qt~y4NTqYwBbb?#fekTf{9m$w~XKENn"
    "xW|-te`>($6QcL%C82FW$cFxV4!`10o_XG1_oc2~32$5!$aN<^A}lVzZt8g?cdRd4E+!@Jl~b+=X(EeA=|#EQ)zQK3iM-{F=}U(=Hfg0&xmxj`"
    "D;U*HvI0^)RJ?t~njNX|yG30`P$%%+$<ZqWhYx0hG96Jc*NOQ`tJe7Z&_Xl9VoPGl2p0X+A^+8BEz(z(T%0LCuZ5gRLs;C@-F#@u>f`+es?9cG"
    "K7u1lNNZRn>l1!=TA=iJDvL9^OyFfIrZ3;mr78YC0Xmm?j}l8X!53Ujrf)OBjKv_Fy|<BKep3f_D8UrEAEqJ~v+OK<02g^~2Ff;#=BX~wA^_6e"
    "8xGQCM3rUjcet!uuUO8L9>T8Wo>uY!qz%oA2)1^bV{K00G%@s$>lj7M#?fdc7IV0aj?l@PyjSeDO+0ftSN3yb5om^v_9clyJ#6xdu$DJ4Ukn&L"
    "R4|I9K;38B(btno2wY@H#abGoXFT8m1GdH``o1!|)Yt-9DG*jhlpv3WyG1=@A|ziWDg9mO^qL6rc^N#+1-em`Za{>eVP;8xcJ%p*5_0C@%txh~"
    "2;CHOx>=ZxU16HnkX-v85}FoO!z|PBF$+4p=9lE}g~ONCj>|R-123j>I0KWrvmF=6;z)|GU)m2VSTSIN65hfE<I3@8)m?y&LDvNUZd2haXvMQO"
    "W-iHl?WA>tR2fmAx|AI0I@NWOr<Hl}tq+f{;n>_Inm}4oiW!$AhVI3o=))|xHE%v;+W@{>#C0B7NqW{vj?={r_}Fo>ke@VYH*0?b99hY_A!{I_"
    "t~@rW|BZiLd%vEL)_aP6_yC{8Ih~>P%UMRX)i2|R3%_=lEPGTc<b0FlRx~G9XPUIyA~eHW<phrcjT!q^74xQ|V5&fki{lPV=GJd2V16Cunf7wX"
    "Ed0u<w9T016X2c}<?pOiwPI(}@j%62{LIGpSVX<rQQxqXfU$PA^cVI8-G794t#lCD$OGu~D%T9n^Xu8A=om+jv0kOb@QLRW5+1Uh0!7~xzd<oQ"
    "qR^9$U=t|Fbp6e=Inr-o&sc@Ih;m^*;9@+8CL8hm3c2^p6+(-kytET~*oiI^VN7OlLDIB$vLv-$$A~Gs6AwzC>+VBt2U-G++(S`;qEcQ6{vN71"
    "PN|O4m!KG%1{SpUP9^PUeJ#&q8CKfUsh_&e)Bg#CwBlg+4Q$)JHnlYU5d|)HMfS>6hwgB5imLnw@`E55t$pa;mq3XDv8~r?5h<sJq;f8&c_UHz"
    "YOBk?oZbfqT0{_;8u`rOd+Hc_mB-bh(2m@N0Ss~*icmC{w1bKG**lBVV~tI|CE~W^ieW$qG*Ik}V}-K{NqG*}anWXiIxtzT<P1nTZ=<=q6qK#}"
    "8dRFbtu&sX6-1?Mr{oS$1lPZHk8LMyh`o`n^(a#~0~%9U#e)rXO!iY{;Vvfc_ZI7v6eml7ac6~{eTBje5&-%NR%@J0TvD%!HYj#UoQi|^k|tbx"
    "Rt&>LJ<w#S*79kQ?Pyc2ox83hHo{>jG}8ZZK~Qv%yN>9$6TA<0vL_T5BlLvb&`jpg6Z{XCpH4Cz3C&Ye|FfKT@LxmMW}pK;{k|*j71KpzF_?yH"
    "RE7BMOc#AFr}(9!4>UFRYU}l9$0Z00$va^hCp$ORcTO5nNNNOq6~cqsqP_3sZ}Flx^avZ~`KI7~h7a{*5*TGa=NE!C-j0aS=l$fMAc^mS<DA0~"
    "N~yV{|0Jnx)(&E9KSui&_>MoKOL(C3u%4e-|J%e(6MOCA`J9W3pvTe^?T1k>C<<~-n~oa2d|Y~%sy8B3Jodim+y|Pt95=L!z3ysnoxgF!)oAM}"
    "v6SAn9PwEDF#tH_9<HCvSzaSuK2Q56hVgulaH7OouYg^q3gsowv4^#NJ>)tEPf4}TT~CI?t$8=mScO4MdaL^@&0_Fr!R_ofb<Xf!%@F8*_*K)x"
    "^86_(0{LAX&%jl|ec|-6sGrT|=U#py0$+mV=n-a9rt#`^VI2R<+Xg^!d|Fhov<5o)2G#rr8q<Q-U2^Kol~JrDRg|~Ul3lHo<)=1NFF|Aj4pJfn"
    "k4#V}W8M_P#*q==0q>koukh(yTxoB|EHXyvAhYk&F1C=6g=*)8ul<081$8zmq@6eP^PS%RTuuAH4=XcQ7nMrlF@SAzh#mp$^vKe4l|E;w-K110"
    "6i<-e4hY$XUB=#y<%lVb0VEf|$iIa)AG-Y+Pw(|bOI?8=`{=m+a7`yX=iT0x9Hg59P-#3HRJgfOe7x-<I%P{=1ILUf$#~thFLI@_kSUG6f`a~-"
    "Q_3%-E(!;5pz8c((w%I9G|Y?Xpe)ww6A$UKR}-9<IFk;NIhf+ySikvGYE&D6R(r}0dMm%%$6IswCaZ5KE^$Q%rj7+33m%;QtY?eRGs_{_Op#8G"
    "Q?FP95>1RzWe7quywyYV)@jaSagt3y_<Xr(VPR%TB5h~L6LBOb8M`aOgJubUW<y@=?+MRy$aB{`U>Cvpnee(6N)n8vktf)#^`4w%(3NN2wDY7K"
    "9A;pN+)P9=(iySfCYH(mG5D~PB3$r~7-E#7W6)gjMSl%(foec^AeUavh&<hQq+cT7ze{BY(2M|}t_e(FWFnu>7)D-b2|(-<!6gjSgW2HGRq|cO"
    "L?ivL>p=F0|E5hi3E)7MJ+D3=h0~=Q3-P=y6-$m~=T?12lgjP08We6^PJ3ityMV5sT{GLQcnf>g>uKKCYPqG9tlF5~!kTwuM)2g({~|dM+|li?"
    "Z0gPW_wU`iKEj@U=+f1qdZ1!9{w%cju)<cu%@L*wrf1?XBH-fNWnBYoH*ephe9EjlhkFmRG37F`)S|?5=b35)$y+i|w|c$-N}%gU0ha_RzNAhf"
    "gj<C{hr^8Ue0xUyOQy+_)LvX#j@4U%PAb!XRkED2wTOh`+JT9|bK4%*#YmE#XJ57tEp}o$v@<<&^j(5ZW1^-G;NLWgF!06J!vDT7t*bi$jT#NK"
    "q2_#{My>)%Bt9Tcq*MaodOI$^6IFNmyJW77hG0JN6r4|2y2kg)w(C9ae8!S}sY=W)Rw7UQPAEqW3C1kbLJb?n8|sSVj$!6C%EQx((2^BwnoByA"
    "?#f&U4|$O3shL<ww+7UbG<BJ-j>M)Xr1L?5`Y_}5pwdQ)8#mxwU{v2@BDigk1S^H)@SmOckO@xjdGzNkBC=2_f;-irP;es42kP0zB(Ql~N}rI-"
    "b=#$p%;sO7Fc^_Napf9w<{IXn*q=$0KXTs>c^PXWXyn)rS;l8df#Bq~he6UA<WJA6E55-*)By(^S@(FS&nkflYdRbnfjYGAHncGBXJrN`@lLv%"
    "T57H}$zUMd2nouBY?=UoDX<nbH5Q-?$F<HIOj{7$i<e_ut`^PbTQs%Lp(!ibq!l?$Caz?io2j=7GulXVDCI3Ab|&|PyYh?N&#;YiFf8VUJ9FPS"
    "jai0%ptdUREaDhzoV5VKmgML3NP%R*&f}T!uIjLj%R;Df+nv}mIT5H<el5{9K&@4rv!XjxdnX`8Dk@8UtwN$zbKA}@iaPMsHxJU;kwIVjZ}}eJ"
    "!}Lb)*Y1@t(tV@Bx)DZJ?Q6Fs1>>`Y3Rd``*Mtj<Ex_MO=lc{*HCR_e1L;_SMH`UnvU7&gjbG+vo-$xddBs$7?Rja*Ehn?sB=GX&=b&J@pA88a"
    "h(oVdAiQG+oDZ(>9)CGImLV?wX|52*qz90h1f273@#W6R!S2o)%m~@UwO->;Sv_XcwrbFcF2~F!-lF9^hALCg|Mk;tZL>j*bv)gzB0U%1e0h7G"
    "3wb1s@Y6d9`=nDool$_-tj11jTeM0STWM<Ch=#@giRF}|>}y4TI^1=4jc$=zMfjsJ6D`ja!rr<dF(o)054U$VbR*i#2vl(xSKD{x1bM!@_#u=-"
    "S;bkQL7rUs!o-zv8c_}r8+#aI%Hz%)$!8-1lIc6@r1oEAoL9*Bo7D#5VkUR7;Yx-Eo}sckJ@`$lQn)N@EflwE7ww(77rsmW={I(t6l~_nOI~Ih"
    "W4Rr(V-28Y9bEmwu@cYRdLt;XW+Y4_z4SJgzAo*;4%zQtqHtl@IfdE`U24|>h1H2&lts_e;<27eGY>XMYPnDw3UEB3VD=~V+9rv>g7go3PM;)G"
    "Yn{O^y?a%Dl^?v7oOJMx{tV~ZQC|{cG)o+q5Tfx<nnB(28&Jdg`8Q7LCUA;XyLjQZOX8wSBX-?^de+fBrSxkFl0HQw(+nc1)J+Lax}#iIzmA#j"
    "#Fu*xsXLYZc7{D+v(Diy`kfvggY-&988Qc=J~D1Ui>mW1QDWCq@owo9z~jSzb`W@R%zkboR#@kKh>o+C)V&lVaeVs`9VyDl*0@Y($T*A(R6xF6"
    "(4$wnY$p%+kn>(OV;6%Jc$=S;q}5O6<Bd`=%;hFE%RHel(x7j9*ZG1*o8Bb<xr5t{6mup=u%Pbj<9Q*h1?z_>Hl<yPd3L)+9-9k{Sfig0RyBtV"
    "EL)8)obHt|YeBb*@?>9ZG%$K*aWbX77gpkR^D;PS4%B2SI-nwDaew!h>BOC~Cu|-7^JQfZ(7cZ^#htkH!dGWRUNwX7DB)F3(@nt{7vBhKU`K|0"
    "*#!^l@@dau7U;an_@0gkVX99V#Jl-WzB6?6^&<v_Q%HkVEo2;z8jwM!-lKJG!}d^*gUNJS$E~x#@*0(w1CDo85#7%`qftbKlM<N7CH5hzwkw<&"
    "I_@;3-rsIp7YDn2bu-N06s)3XZNaEmwmQInwD`gC2ol+;nMH1#L_!VnaLNd;Ag2v|?o(R;Ez5{E&2Yg#`D6qtqRv!K(aLcGJsf8jsl-^QCfe5H"
    "WUkDEEwhTb=cY=E5?#la+WJc&Xr<tRhx$%l^{8c-KGmS5UGG&-rQ_oy<j+v>abrnDVz+HcpN!v&>zxAS#2h~TaD0)?XjL$9(GBo32z6B;f^c~b"
    "4lC*L<l+|=l%?k%_@bs!gBUSdE+rP6SD&lgE%qKBO!SK^LLJC5&@{T`hp&xEA+I56&g&}E%4c@>+S){df*}%4CLOYIJ*sXo#QNUuDb@0rxxr`8"
    "WUgP;#&{Ci^nUfy9RgN+2bvWdmW9wtK3?)FhL|60lZ@d&G9w3OL&39lxcN^2t9*)23F1@Ro&`vWp<0|B9^a2PA}&0fC^cJg+e}p<oL`#}xOH9F"
    "C}2G(V16y)Y{Ut9!@5+prs1TM+bfHhgJ1-t%5Z!0{Wu8)aw>FwM7xcZ`F(=MZ)EDjf=aFxcAw<f`TyAZ{ijoD%tbnc^>4QkKe?UbyOK83Pr?;}"
    "gt!?fjRins&?E(!MZuMuXUii;9^I^oF@wrDWy{{(fM}ifa;sOZ>szCu+FVnbDAo3i*1w8$KX5WD7$#p{6HR)F(Q&AcuCWm%36`EPH@*<ZW241J"
    "K2@GR&jVaFqsI?Dud>p9mM11GyT^^u!%mJ3UCl}Tw04wVoCX%3|2P|`L+W4uJ0q=9;^DwFbN)Eo#E?PFI_<BJQh&vZ9MX!q+j%V{_W{)|<*>%s"
    "sK$M*;lp>5Nl~|9i@pmBc%OIY&TtS?*}A&IUD*cy-K#vG9qi%EkfX#$qMeQsa2aG<?4Ba#Di0Jw_0CFO^~l4d-sYX{r_ao}Z$sV4(=EFe`(+32"
    "byhWY6pm&XR3~fOEUnrpm7K#xID4^$?`o*vvpwrMH;LDR=<mJnTC-DU5$~>b-?e8sVfVUA-TM;8b3_DDcC`8QRJ#%Gm}d?hH0|b>D6P|d6>`<L"
    "E_@Qex;0q#%2Xjs54AidV#nzeb4P~+)?#V^bht(|OBZ#Ak8`_2L3TOg41ynF+KhjIAWHofg(6YS$Cjh%`Ez(hUUtBc=-C2Fgs_Y#pxRxZWy&F8"
    "@=BnplLZv4LA`GcqS7>&<|EdmAM}-2ry|%v=<ZU{rtcn#sgdT*oH4-hnvQM@WJ{QBjyA($*`4%kpgY+ow3NK7r3$qJg4xpPv&VVe$ePdHIW4!o"
    "aRl(#)8E4|H#q!8fR26fT>wxq2~}OT7IM1@sHE?(Ck(>!aywGOoLGCBbyyVNV{I<%62-78+jM}<jE{oP*KfrX7+*8Udo(ksIQPcWcCOB}DM7)m"
    "aaQ9N*%O*!yKa|;^`k(Acrav+70Suvf%bH*<&srQb)28v?qnGR>v`4=+iP)jD=L4WLKe~D;O`M8&^(BE882=j&O-@)%wsC?5{An<4Wa=EiRgc<"
    "?yP1X_NSZB3RE|n$$p<yWg*2Ys?fm;9c&c~NJwQk5?r+b^xpM?g_JHWE%IKK-jQq(cJ00Sj*CNIvs8hTYlMW8HH#b}JJvjk-@0T?qrGhGc5m}r"
    "9$Ccw8V^Kfd$TVIk&%WZy4!V``zpXAh`&J&{MgwyJOX$q1VgXqdaSocm4CLkeZ5`8ZuuQyh3ZJ7l(f<1v=p2HJ23Qf-LVic^+2u%xV^u91EfSe"
    "BIzKv-Frk7pJI4g@==%2A})-7s49q+1n~!7H?<L~0f9Tt#KaM3OjQCE)4%_B&hyJi*NnVTL8JYJCZ6A4MQuA*KgsS*LZ+I^S{}!-RwBPc^c9G~"
    "AmbOQ*8ATP|M3O8<~9VtgWK8B*NHoPWHR3YZ81rFTpAT&ntajYHbwb+^;HIuwdq&3qu|y>5GKZgJBIOsGY0O@@z7sTpIuqw&ogaYi=Ztwornca"
    "EbT2XJvCFQ*WdF2E(Sj)FwaSEFmPp)na?I&#s{8l;EuMCK{+j2UQ@y=&My|X9%l~)`qy3^mf52zNhtn=5j`4NTHcj+P6`A&$n#B2r?`^=Ka}=4"
    "Q$taMq7|mf)@<e-+gE#@kAm)aIHNu!^G%*hFDa9^PJ(8)YhF(!)=bsI65R19tD1``X5^xZ_tH0!e7XkgB>Z61Fg@vwf1y|}>8*&nbmJ%p^sIfw"
    "v5#m+X^w8toiq)yL?5bgJN@Pg7G#y&>-;;1>f?Jk>*CkGj3C2#04dh9RK{`j64v)d>O!vSN$znh$C_9)QB_M;9Kk?(NWnMo{%CaxajkrBcR~B#"
    "5XW?L8Q#-^TbZ7l0h{6cteGPC&$3JI5(MyGB_O1;=6wPSY5}YxAM*mb$x(@4DF2iYui*d^ZEC8_iAw^KYW$Jse*mwB1!b}+QI(ofnI5~2X7--7"
    "R|0}caq4~Wj5Z{Kyk`}&=DN_N4Zx}`QCv(e0dt7$RuAjpk7Qja8cD#jb!gc?gDB)t@c7`i)st76Xf9CF#tYHx3E$RROUnq5$=f+M_PYAwgWAv`"
    "g{OcUyho%-d}OAp-VPKWh>Q=;hP;{_ph>rU6W|tnWuN%}S}e7D2p(J?X|&$m!@-Cs*MznAP#$S{0>iN<mx2@V4WoqtS-xt{An4+>>O`}f!|iOz"
    "JC9^fy6c456FVHv@MrKc9jY5%2ruhP_zOO((3oJ()Y7%;7co0k&VdSeE8mz%plp<OBoNxeIu*WnzrK7T-ufn%YwC0Qd(io==bJ2SFmid9rifE#"
    "S8HVw%%*{h3xtd?QLtc2AG!*R7QybSS>=3=(S46B7Y8mpGiBA0M@47qSxq|Bb6p!cOVU+5_rv7-A<b`Hn3nPnF;ImxIBat+ks|nSRKqm}kATAc"
    "k^wH1KpLW%Bj!_Lm0WW2r08Hi#CM3vbu9p+KFDmzC8b#<Y#q<tB}?$X0ipa37iHTvpO+3n2Vv1Jv?tcS1v8z4?0+tgsl#Y>>g_>#L>J^gwhC|^"
    "EseMzIA$%wQoZBE4J?gtxC@4KqRO>%kTuAm&_6$hjnU_cpM{dA8-+;AnFcqM4U0$=i`y8r`(0f^ehKUR6b!kV;$+r)R(HXXwu&@>!j4G(l9{@k"
    "zJE%_+-L6OiOLdu5*--1PR*iO)CiD^0V{{C`bX~}^$ROGEEmc2gRiB$@AJ!rPjjNoD4Y<wR;^rPc%dgy_4g!d>?$$9YkzeJZwZmyXE~Kfhi_k@"
    "=)Md+J#7Lk^EzEAkQt%39wCdV!}W+NVqyz4WT^PNn4lwMsS(Lu3YuE|N>q}}iZd#ds=whHYfXuPmpL^R7WgL()-~!BX#$Q4Zdzv@X)fO_yK7!="
    "zAYFqgWJ=T8Cwh7p^i!3_-3?tG{s(IudAs`$rNr_bCxMX(K2vrZr##<ijq{8gIh(y_>!p(fh9+7WEYUc57J`*x4*87{-r)?ef#F%?M@mCLxM{e"
    ";KPGlYNHup_gG;0X>Px`dU8`TV~Hb`N^1w<K+hd?94sg0X(RyCEG@MXhlfX|SJo0xo#q_h)#F}E7c!->yS<Y*VF8H(ofymn@~5Hcm)>0~K?o})"
    "rOX<Es05R74RvzGy(jnPKqPqC<Hkc4@&ZTUf0H&s8o1^2c1HeU$FQ3Hcmr{#Okp3w4&7$yS&AskTBLQlMns4IUdn3nl;g)8tnmdvax<vg6Opsd"
    "vEb__UM7)<T#EygrQqv=u;ulc&%PC8{iqb7I=s(Y>=t};bGZ5jLVLEo4TZ%nVRq%kn(lNMe#=pd2GyqwhE&vG>Jjikc0I5PhPr#jV6*+#e9ACe"
    "mO5o%w!Bs)yIb_#x<sX3a$Of6QeoUROU*NI^8h5mj|Wo*2d?CqWxuAtU(TD`_l6_1e-QnDTEn(T^$cqkD~@Q8+`x#04<_*Bxuagac3^=5wwbZ5"
    "B^`aIv{w(s;=?9JrgHHFZx#MS#u0&GBOOc7n-I0y&FaQLwZI2$IVPw<VQKjO39yXi9l`gyH~?6fcWD@+Cf7EJe?btT)vc?TU+?&9z;zS@6#p%{"
    "Nk~<TB^hLSw_7CW^=*=AbKwB<n1~7K6h{319&GXyG0#Ok)ptCi(5C!OAG(y(E<Nmpj@0*-&*)T*Fq=1F7g9x7Bm=`bBs>`Dw)MgAIxfH=7Opx;"
    "ZAV22(G?MhGo0NR3P(hNk%d7@BNHUN1BaQCtWZAoF=7zHj`7y``oOkqTDfs>B@?ZtA|+{ryF#Q23a>BoFao)n;8bkblUkl&fTg62LkDz+IL|uN"
    "W}tbU-1-Bn@%|+ZuHzUH`capRR=!#fS|<YJoy)L{oWh1VM?m6(y&SXqa<aGRZ~M(Na0wevF%~2KkeSqPq1>O3#*uNk+NEGcIxXa$u{9AwVSC{g"
    "qa1|CI4P&~C#{}OU7=O*E)2wRN5O-ftCIa)Q6FLg{?DiU#!NZ89=Z4cHs@YOipdJ1p8IU5;A22_&vNNXM{22G<&vN((T=EG*-iyrH25BUpx&}`"
    "Km1^0W}C;gRWT3y<PIqmSlj5?O!V3T-?&a=IEmX0(ZkhtVgL=cD;kK+X=w47_?7LYDVTIsXYFv8dj#p0ZIi*>w~@Gsm&CAteiGj%gJx-qP%T>`"
    "iVQdv!TgbF{pASZWqw-xjl=7ok#e^E0IH{^C6iV@g2he<$W93NuT|jw^q>=;jN^+7_oa&OnBbgOxqcNfP0}tlJ+ohNIk|nxE;Xpm_l;sxlKvrv"
    "M9q1PzQnk|jw#nF?jaA8qVk}b9k;QO<PH<w_eV_hv~&t_bq&s)xlM9dQo{X>iM6l;Vwm&zKLJEBMF96*P_qwF05r;~+m2mW7~(OzZg!n%oypi^"
    "^QUHKFDVDlfP{n!;qB38#+BRI&-eMdkfZ5oi$hohZfD&zzaU38dj<yHxYp(LI!OrjWRd*CV){$qah#*pA9Ns4jp>*fk|01k1d`+kQ*y>(TXH!M"
    "xre+m5|$<$L{nM15zohBF#~IbsP~`hM2;sjRPTX`4^b?NsYQ>2!3W65Y)x#{Wiv%++#mf8PJM0gk&cK?251kxFQ4Vq;r74=GMN2e*Kr54e)DEN"
    "XW=B2^YxD%2u+rxUADuGHp+w69REiY!t_wn8pE!#eZ^h9`Z+Ksy?0Iz01p%0=f0G*$K>5Vh@wxM@0zLR>kQV|wN{lJs-Q$?N?imOjVpU3;QG%#"
    "%Eiz70;dvgb8o+GY`>=zCWR0t*5oNdsNa?Y_OIws*I~-BaH>O-SAi{<q$BV0cYLO4cBXWs%t$hdB-F)WhUSbt5^TigodkN;28Bzxed|ftvpz>q"
    "!=v(ps06;ja~nC_We?`R@Ls184E$}IC`IEhYy7tdvabE>Y4>2Pix#iMwFP`JGZZojqSoCIL@>?~a8*ct0%;w!0c3>A0B}52U%p7=5-!d$x$%a)"
    "d$eWA>%@uD0Q=19Br3>rvB}zfX&INp9%p?j=l&?8hlPMQfDu<a08O|J<S*Vi&eBXU*-&`A>+p40zdIrxOwdl7d1U1~h+37t=@PK@DC5+z+X+N&"
    "&Z!y@4Y59aV5L%c^~E4@J%c@?kdx{0xVe~2!|hW#HhL7+dS&R-KGeSpB$14cDiDhbr#2VPi1|*mkt@ZAiCsPpUea6GOk<(8HYYvU%vcsqAe6C6"
    "C}Uq8!5$~(WZxh@h%M)3!Z=P}M!84%ot6-C0@dnTsi-bu=*xf4HV~}78_k+>|LJK)nLleQhJVjpuhuX(@yVd+KG(OFbM|SlmzgS_feMJ!+4mCl"
    "dtP&yr4Fxqsr0GrqurIOxN{VvZ}toC4i;K)CXOwes;7?2mw2v9K;<-YsF_NBr3~izvO~BvHGhlutoeyEhNi@mH(08&$~Qpwnz>evIRjw-5bG#R"
    "*n6ar19xWO@x8wcUPk=k_nId@>s~262TTgHdE=(|@jb!6s>K}7;tD=Fd*4&!et_uFrZq}4m1Nx1?8tnh&0EANL}?2@;nfU+LDki5gLR&Eg3Urj"
    "zf~}voZ8+)K2T0L7_hc{swZtw!}HW=a66+z%9lub1X|&?ju=;@FS4dCGRdMi!wO0*=eY4o#N2Idnn$K$7WQq4PP4g0Xf0q1(N1UidsXhDaIS|R"
    "4Y8zCK({=fVG6uh_v;C^&*fzVC}jdezpJRTUqEo?HY!EO)l}f0W{%FFK3Q;A9xL7)6If2UgJ33aJ%4Zt3!SE4PyN*FhD9$yl>q6XG%@=uw%&ZS"
    "ZJnj=#^&upyTq1HVD0N<9(?K4N^C1f{H+Hi5>4Z;$HFG<Af9+6#t2!BYOD<(t&{jJ^!37(3q?R|&2mv&AXl0XJnmRO+eV{-9T<=49sug*bFiY3"
    "E)T7bi@OJ^7;^t?%xIfp7n*yALuKBF@Gv7#rCJ}x22O+!2v6Co`^h+?1#Alb<5Ctans)C_LtC(YHKU`JzcU;gKgV5bN{dHr2vxNK#l9sFlhz!S"
    "qgf`Q^W|rgiUk}Ph#X!Bi<>2v>I&_dJ9@9in`67#d}VJow#f?}u&q2%_kP1r-Kx!C)z|whQ21NzH_pQXr4hp`4a#wlQE4_dG@U2)y#f+ncNA$F"
    "AvocKJe4#)phQ;=;>5$@%nQ1Tk0Fg%a>T-ivB#wjqI(F4Dy@Y$I-9$%rXXNjpQ<FtWG_s4-L;7*0TCh$YwPxAAkI(rqaX|5pJ_MnlebL~=r^L6"
    "L-Ws4d_^%+05j9@Q;xaXf*_03#giBA+)HdWck4xGr{*G@HW^qw=RM6W4bVB5Uj&m*DNUS&7{4Q2_HBw_;+cMz6#={(5^RH*QJxThS;y~mf|Gd*"
    "bVQCNfNRpQV%3=<aBycXY%qb=HPC;FPyU!eX9%!?sFw7t1tnC|!Y#5xhn+S;jh<No6<c}sR}M82{gss=5Kg6gTB4j>%5~#YEwzYa98v&WSxsUW"
    "TNKE=zuT`(0%jY6jQO*JxLk8xvm^wO*#)ptK*#clB@A-Rc<RKZkmkv@K|KSavs`d|+A%w2rK1EuZ0EcfYLovLh~Gz$D{AaFz>Mmqb)Bpn!osrb"
    "cx#U_TunP0K!J+Y5L|7>w{b4-*Mkm_fQJ3h`Fk#$<0sShphJj0<!^6;KYTA+1h~3@g8g_(r=k@fNO@8N$1`mPvOg!$aDd3+uys##O3D3J^#6$0"
    "dLe6?Z=p8iPK?t~M48j)1jxVapX2H^D)JZq8pmb#IN%AHCd<Hmz}N}@+J&B{<+@}1FygqLDRthDO@Gl(bfNYYF#7(ghAcy6A=J+&h^SaZI!x>g"
    "t$u_aUmT&~w0^Ac1|3Cm8L11xHkTZ$20R=|`6sT#zEL<=Mf!t|_U=EOLdTk0NSp4fa}9oV0q#s-ik>D?vto`1MlHTS@l)ls(Y9@!3Ny=;dNC9n"
    "#PWUIA)xDz0A=j7fRPS%w4hO+oON*}3h|ctW2(@WvW6Z;M(h&tSj6DnL)a>q>IcauG^HZ4B2#q2uuezkc%XT%SgI!QrpvbFcO0}S>pD6>UkZ~h"
    "{dHK5{Vs#!oGQQ@uzNOxx7*h~%*qI-Y^X4()B(=Qjdpw;RaCG#dys5+5T)|5@de(KPK|UM5E6QSuc8pqUblFp{I?UbC#aF>v&~jR)ek%^3nClD"
    "jYgEL>xK`S7fb3{p9;i~GUNtVLH&oa0bM^mw6cVSDNT!0mo`W%w*AcFH*xg12pYb4b-A~%6pcu}=;W!g92l})=m3(lMZy1a_C8bSK-~naD%q#I"
    "*wZYx_34U9i^3LT!>gJx)(U=rHe#huM*d1Y>&gu@T81pg$t(!If9}TGEKr3|;r0QpUf#vab?~xvvePO8AH_mTAJN76@vvfY@qL`59C;DR$tGw<"
    "-`Gz^d`HTmJ&QqndM20al#+der|`^%aE+M#*}e>YsxNwVd7xm5bkgA%IOUhMS$$iJzxpHgyUYsVb3Lkzbh(L#H@vLm9<$p)WLmqzbcVTr+2{7S"
    "L;2kp=aYx<s}($W<z$dgXWhm#@%qx4L=2$}X>-nQt!v)H@!W;hNfPmH6SPq)!2^3oskS4oQxYTA$qOSyzjI+}vKpqC_fTd@Ec8kRyPO9dQM(pu"
    "T{#KgWAdBL_9{%KEH<dZ`27#8L|#bly#{vrp3!_M)FTHO82X)-Uiyu&l6;+e32_xN-<YPhsV%aEx@U_~D*6E3W(gJfl)x)<X8n4gR#tbwqf)}8"
    "?CcYrM785>Kyp72(BT~B2IE^|PTspL^PZ!>HuTbMpRB0JO5U*+!0~rj2BNtIS4xIiGUTBw(ESa47`Gd9G}g~(9`Wlfma+{VzH!T1o8=WR34X;B"
    "Pn|xh^35Z|7}b<ZgDf_6MGSkSbxbmW74xY9mlbs<Are<S`-KY$nAqO{lIqFbZv!3x!sFwNV<h65cbKWd;+QdH(1En`QrJoe+dD*2U7-tbH07FQ"
    "l}ARyC0erw(P7q!pxs1SS*)JF6oOTl_e5!6GK+S}TiEhBKE9Ajb3&WB4d1va1Lp*R#FJ*Ua*pM}7)L7rI&Jv2p9)Q5pSt(1Zg`M#{<XlgyeBLq"
    "Y$OnYE4dj&x`D5+=xwswKRg&umA~w~rP>l4seJ%3zS`(~v@$mdcrijju94bMHa)ao83Kv}U=T2wGf^X>fr6G_4{Y@Mv@g+fe6t63I1Zsd)N?X`"
    ">7g8daDlRT<(|-7h6W{%6D0LsHKf1v{y06ploC9&Mz17*i1L%F)L23UfoL-NW9oVdJy5BEdJ3uudtqbb5mRIZC<mbAIQ4N$6UodVtl>HL{eY@w"
    "Q@-)8(toVbBk8HtF0mCZPfL0Xso3~w@Al-OLd#ix9tcc9>XV2a#r(_=BxP`&W5X84s=>(Krs;xOZq0;i=obu*Z8{Fc-u|@(PScq*J?L_EZluIE"
    "i+_DdQRx+8D5!^oJWpdZohYdeN#iET9_f)o;blKPJ7%Sg7D%Zu$Ffz|MOM#_+q3N&@-&5SJ-5v|Cl+}6{Gl3qNqK6YzudpRuwv<XS&Vg6mgWzA"
    "T1TRZRui?>H;-m8F1@r2=eT9rIVRWMHrMMWvw~Xbn^wh>eP|N8w@P2|<;kS@YfJPop1Y~2TO4t_olCU&HE>N`t5{|-C7o~o1DAHjwWTq{tM67J"
    "h<a|QOQ8zYPf~eT9VWo-Lxe_a^!s?ABk)^{Cr`6G<qu=jgG98pq@KzSddfkDIjuS{Ji+n5)XZB9){)RVH3Rm_=&z0?2z*B)ALSR0RfAk!jX$r&"
    "HVUl9Be9LuP^o9@$3);{g0Ey3iJ56f_jkF!oy%2?T0%sA$%&om(GuKTTF@m%d=l-1<5E(bn&s`v5>A|mIX>Z&$L197BlxxZM=p7925X1e+X|v*"
    "`8hh8Bf>px%-k$$Q#Z8}N-F+>O6@`#*ZICt?%mxd{8dnTzd7criJD<L@+HJ0x=8FK-z#OQ)oi!5%;dWPnn9zniKIy=yjrrT)6d2<typ023bPBe"
    "#)2{RQ@2#N8HUvS{Xq{dn+$LR&1huvoe){V_tj=$1)9b6!w$m_d%3x{ZGQLrQa)l5cV$|R7^dO?zkxqW-VqL1>Z=!Xs)qt_x8W_L?VF?-5)9W|"
    "usSWNm`oNTswqU7Oxo54;5w%y%)Rz@KVd@V_y}2V$fSUJ0Du{C_9`z@?mvnapH`#NOdB@D{Wjhvu|wN#R2<;Pg8(wadToT^hYOn$K+9lO%53b^"
    "s`j0N95wzDR*>N)mxij(zujj*MqmErPYC?^Sj=2gy5UwS0qBqQ<4UCxuafb2I3U{A%aTil<~Oe?uF?^EVdYbCd+UYNsrSH7@0iT+fM+RULy$T|"
    "U7og^1pDO0N?S}>9U3IfN=JL-o)s8`&1xff^~rdr7Ue_-;|9AU;PRK4O$}}iB4~;XFD2*$8AUc$`8aTH@!7hIucBY7=)WxS)SAepeUBT~|7hXV"
    ")-(88_RIWT)2)^ob2M$D)M{BdD#at&OomR~zbjq@rrhl2zp~AKqx4uO7<jBDfZu~EfYD2lv8Z&(us5ZEn?h&;<bDwT*>)xH;SWeXNhovCOL~yt"
    "Ve^tSDo%{BJBFoVTMqh)uk}NXD&T!y5$lQ~wY%TT0&96});B+Xa&@u2xk>_<lq8%y%#Vr64OP+tIQWdv=**K}$PBbNUJP}d5K{d8t1a!(GX`V;"
    "J^ExS3IIr@q0>pL*d~Lw^cwO<n3nmV=Eyoc*R#v?l=)Jr9js@hVpuj@HhFO={b((kSHUls;COc}Il=0JjZdYxjD`@BxY|G%AUlPaj+y})Dkqr2"
    "3zR)JbuNW7_E9HJoI|PC(pv1U8>J<vvM{P9zAfJfpiN!sDnPO_N88Yy$fJl!Bg!&5A)immAzIPWFq_t}dS2i<tb_SU-4Q16a7iQY3@Rcb3!L8i"
    "QE+fZ0N8OzPJR>OL2wq5%yZHdJ7~yYPkjLapsn9^;vrdyNk(Yipy|g>9XV1kxj3^T4x{%Q60ie%V>|td+MEW4qOw_Sq-K*tvTQdJ)T<ogk&__|"
    "e$HANb3Mk~W*@&8?GmI~quF2qi%GcREg|9*;12;~a7BOWh+<<<NW)K~K{CgvLv_nAo|W>T*Qhq0x*!C1vkK7cBOW-bK!nk-s0vU1L>%mi-XXW`"
    "ExbrlIC+auK~GvZtuk<2p`V?W)qOpK9@?LOYfoVHo;4N+e%9|&l=yO=%l8@%s3EE9a7(GA6A^dvKwI^-XdgAUBXt0;vTGZ_bJ}XFL<4C#<+f~Y"
    "o3HUn-@B6ocl($1!bM=bCwv<{5MycVX8b~35VYlAWdm6z?A^=FQso=U%~-~cJ$NBI#64BXqNwqMJu7D#{b&mu;afXyGoTNNrE97^nBBME;i;s!"
    "JDGX+(jAzwVxm66Fl~V1KMon#MH*l%0%l$S1F&;eJ<v9hmAw}My@S@3aTYC?L^#$0_f6EdpKjz+K5vp2F8#>KSR8a+9u!E@4Hlkjq>(~j+%{-d"
    "N!XmCVPI$(!ga;MF2KGk^jhHC_k!8+j`74-J|ICGcpvSm)`3aaL%v(GoG!!okQNNgdRQA7blv;)HN%0&?LOk)_HGqSkpP;=&@O(t36ZRjK=vQn"
    "m|{}q2xx6XRO;E#T=SdLI6xbRiz+_+2U4R%&nWtRGYdLG1*4D&Fsl}KQ*W5LaX-{n@KZ$zQ;C3Y=s1Qx<=eAz9yD^<2Qb$;il(naVEfj?{H)Op"
    "UiO##y8$MG)4;CPr%H0H=zBf)%h^0}#kFu<#02Lnb+dC#H&WUpqs#TSEc~%9F0x{L7S^|Mlc2WX?<A!n*ji9!?8V{&v1x4bL%|aw`oFx0GN~yy"
    "#*v}u5HZ?3V?U5uzU|g6GLdc@C7Ji4&KNRZVh-xS|HbfR)|!iYuYZ{z!^v?Cp47@^k`x510USEV$&#<q_EgcckZ>u2z9VkPd6V)}vw)82$PKoc"
    "hO2zp-cQ>z#9Ew2+k<Q;Tn5SPYj#9}{u`i!f?udBYMF`e$T#dJsCEe|R7{z4bJ{I+F8i>FcWqo+L({O{n_^`aEksofsBT*8;pgv}k!`{jg8QID"
    "lK0sL78m#~GY!ZCT!>t&;W#KR<a44vi$4ju0*iN0wg!<PJ64u4``G*nn)+b(f`J~~yE|Kb>=l)oiUC+t90!k!RQpfz;0B_GsvyMHCU2Tz@AG}="
    "+rK?T{q)(J{J1|z>F3=VHIfpgO8k(sPgU+zQOkDU&19T`P9es#`V~F{k|$Z@re12i3ofFB(F@&Q<4%ubdJmxK*I$ghk=$g&dXE>GFGyt5d?vk("
    "Eb>_;vo+&KnEEd)>SL!)N63sCXR$m^y6uw1TlHsH^%z?|*Tj8y;H&!I^as%4+@~`ok@!K1x`G~6;$(C|>TH0<&OqL+Hy!IhVG9n@h-Ic&A*9b%"
    "sCQn=d~B2CD{DHCI2RL{Cy}Vu{LeeAL1uiHzswNBser3%9=YK%(z*tYb2dz0G`}z%i~zKfo>iU-nlxOccY?Bpl<ovTaYfpFj&vZIBExE0ec8V*"
    "Jaz<Gv=OS=cDb_CGn3L0V{8D6|J`$x1lPdAqG>e8n~IzTPF(14ZbT(50zAvs`PJi<?S{D@_I_N?RQ*`^0)X{qeJd1>Z*ma$D2P-h%5MUX({^Dr"
    "dG6UFtTr;>JDr-qF-O27NeLID3@-CbXn6fZ*?6GB9VNN3dx>y>US#zbl{ojKw}FlQk_zJPuDE|TQX!yZgTu%gkJgR;DO}Sn2dp-s9tz+R-0Waz"
    "M&k#dzr{{%8k3G)$?cF)Sps^6a*~c>A(u!@KApMIYNQ9)(Uf9}MTWa_Au;>J$%O!pe6JhbNp3uRa-R1z{kkzDWQB0@E&sLaR+tcpZ=ywzyiC8l"
    "XV+O5Pg)F#&P}XA{7>GWyqynlXIt;r%*<b$!lD0NeXRRtHjO<k{R#V|1@EnxG<w)&DG!wl3Ny|Ld<iWbl>#NC^nF^j?C$X&5(`cfZ}b(54g-_V"
    "(9Bdp^T`H{B4|2J7^ArBA@rbul#Lz=&}qHYI04h^iSJReFCHu`Rine|b$Q*Q7A)v<aF=aq+ut_gsEb{)2Z_BG!v@&LQ;uPSE`d>`vJaGQ<mt)L"
    "I)2L<RRSjV@E>PqDtS@AXM#ZD!;rW|e&Fhy2&{lpYC5dDfCohxHEN8qOgYsQrU=3F)J&ghcR6NM7m^Ydr?WS=!am|Ya{L|cBfVjR9gF;M#V!NK"
    "ed*QSYvm}P0kcIpbj10Z0p}k3MT-yxOv4F|2ZI^UA&p)p(q)W#pSE&`fauqx1nyjLP<}AfBD9`4DS*WQU~n_Ki-}vBR@R54yB0AGGym0gCQIqZ"
    "Rw%PZLNw|(7dzeIMfZl5o?^|E*znXvx=HS5DfrFWiQ>=Ho%iRhV5-Jlq@5xwD$$p{@#!Zk6w|-{fh82~@F2N@bP^meUnZGxa31Vx+j4atkgl{S"
    "bmwQXAQ+<a@!YpCvsTLZ(9#K;edFfjW-j{cyvGZ=I>ju$&E8TI%ndr+_>;KS)=RwJ{)<~+jpGd^dA%RduWcJ$nLm3OS<l2lsI=cU#c>b!j(`Mo"
    "Akpm4^F3-|ZS~7Jsv{epj4(T#_K@#15i*sE5!=>Lzzd{~VfRha)9QT=Qm-pN$0gX&*I(?CHUFLs+2c;cOCIlZEVItkpdWO(M=$TnQAU)a(Pjz+"
    "peU9nCHh<aImCH*aWtgdBtY@Ax+6*T`l8UK7xlY0f0}vF-GqE(&{(wV@xJTAMdbIe>t}K+qp%$*#~;cOXBvU1peeY%R|*<I4>&M>lah*0lhlv+"
    "`+BIAmBsKlpUMKusQRkVeL_?o-@8U|lQ*?FsughHYjUm(b7wyM_H%ouN3iKNC~X}AuK1y$Y!cg_@FqVXrsZ$@$v7uDOc^L#Kqs>{dOKPk;9wyR"
    "an>KKT)$@_UvJG)mQ5{UkG&x)a|bPqZ_oK25rn$XZ1ND$E=#WKGxNZ@P&F;EmG8P_S3Fa{A4Etw<hFE=R{;?VQGU!~eL5!{2(OK!1BL<XH!9@@"
    "EQvejJE@V(d+T<`5y{4-nGowfHW!IEnWEXmg{wU$8d}XXx*`cyr~uFD*TCSaFf4Q%)8i>tZo~>hia(-n2sP?G$sE!10iX~Bkj0S2e=1FsOhe(*"
    "qH^mDsQ@Td>AC|ixx+0(^|=+zCf1+)H$tGa2zl!*Qu_VF)+<_c{&$83lzqiTF3?SD_3KIs0lil4aP0g=nhG2|g+ie4S|=>;Z0sAR#Q!)YUaq6-"
    "0IC1>!u!$NLw2M~`y`>LoFZ(Vo0Kg<qQAs*zi5te#|<hT8w14R63sEH9(PvSZbHc=W5)vGC$y0M{@W9-iAJUq7C@nP`CCs;-_e6o;SNTL)=rEy"
    "fKMwBAk<5z1RTC<^p=^)?Z6e@AsRq`T{_?q3kA-MYp&iCMo%cU$MvygRq^kC9YRp3pU!Cin)femU~Q)DZL%DiUTkh#mPsmTR7aq=UpkqJzhR1;"
    "G_y#u(bw!9cd`1?6trCaOV3$Qu;e?O!BSx=*VcEEeHD>n?BcA$oTUc5PnvK=eOK>0FDc@+{rnE!K{yEmb45^b1TKx@47Mm_@9%pNbEz|4s;tS2"
    "9s|bW(}eb!2{pgP-Fh5tr1hwsdc2<!QA~6wPw|c^FtKXFQOtgEG(flW)_WSCivY#22+M_3B{dQcm$m?9NrX0-WTcuRrHro0DoI|qP78G&N{~|p"
    ";Z~N?-p{Oh*^P6aZFst4;R-m}H2PAmyx5N=yh@lpi&Olev)4FvPb?fO4rM012y0w?HJ(-#X~pq4!JWhUdw?j2iF^K;Iz96ytBa{iIP7lT9fWZW"
    "%kZdKyN9<WiO;7l5c1)jQ3wK^mJ{}dw&fWD>^?JjmMD2ZYrCSIq?OJ&dUy;oHAxb%H%9`cYIzqJyJSiyMG$X)%xy+6(qsYKfv>-uD)`sf2h@$1"
    "&ca^?3xG@=Z~qfcesawUg{q)RA@b@qm%VYZd|&3W509dY&Xk<;3K(UH{r%5n*OSi2&R1}&_dL8kGV-G(jS0R1aQ^{P0TauhezTcrUwd<UZiezt"
    "4+}@|RsQ+$kle;OpI`4mengYVwN!I&gyneWl5J9O0%gYhV44UnNH#EKaEqQ-zS))>TmEX{;XB=S+(QP3+0w!P<D>(ZnW@I|FfvdhreDL8yUXig"
    "r1kL8aD%=>$Yoz%3WA>AUtZM#to-UAZNbqlP-xCcIn5p#2ZI^on`bimPI0m-RPh4qSV~0F4iXlf7PxCg4#;_bxQ0;=_e31bpbHx|jT5j%rf$H*"
    "GKC&To!EArX^L@J&gL!N5o%4lk6T@w%*cj>`kKk{(Y~gB@?c;?t!e7%Sfo|_`<lezEF6atjX}1jk=@!}D<4*!$E3Y*a~BJb&PjiRUI8AZq821M"
    "C~U-obKNa%YYnEu7;sn9`vF_&5+NSQ&YWyE_%jO3H(^If^uAlw?Q4~>X}99c+im?G>Fm@SF-Lb&=N!MzPMwhVM-r=?{hJW7>aPF$^#z2E0;Np9"
    ")86Zs&eMV|Lmt=m*Z!)>H}R_E9|1a@FvMh0EhR%MdsJ1_EUmLfQw~c2`XU68h_9>6cCjq3Fulkf3QZP)&{1jHSrEE+mRcAl7_}g!+>yS6*wajF"
    "KoJP6Nby9hrdqx=)78-5+p_mjYCsxVeF|36!MBOi2@f`tD(Hi<tDct5hkAwjGve{w{SGi#Vn9wBia=(qy(Q&tgq(Rlh<A(Y^IcjJKNn=NYnwpy"
    "F`Z<W)eFpHf$iRMG4G5hQBDa|Aht55ltd192|h1G3qPVYGFa;hw7Vi6AbJ44@k!$q8P-?tCmp&<4V)+Z9U(0XYA!eMVF*8HP^R+(fvi^!0!^Kg"
    "R72PT2-=l_B_Wu<!^ihleh&x}*kX3sk`ztNM99JWYT3;m<Wr{>n5(oYPR=a!7w{W+8(BRbuP!v9DhhcOEl5q<mu4oYKl2-`-3BDkN!bUyb9tDd"
    "zdPE)Z~=sHONNpZ7)XLv9}hC3DG2yMFu=OyJ``Q9nB+A0A>JO@g>pd2yX4aG*9n%nk%%W$N&{>Mjk#ytkL4GIb)w1eqRpzJjJpKI;Jr@{6KNEh"
    "Vr8YfWUyGx=sU9usm6bY+(d&<V7E$CJj&a0#NnjbQUu`&ZB{4h;rPc<cwt2W=m<_;0QA+#*~?j{*3&iixWK8OZ@X`fPAk0n#G3*DZ-<aU!fXX|"
    "={U2#lX#!bBY7#tp*lDI(wAhZ!2@bCCl!Aca=-j4RhaU6PS7WbvZwNK_KYBa4~n#GCiNpHR}w(DuBh1(i7LctINhU+!M3|vH~g(1#OrDoL9s|?"
    "phv33vP{;Bba!~C0^PT12Ykh584Qpz<RC@g(ydLx%ov~j4d3DaE?(DqwM`&;dZWlpJt8X&M2DILcdROv48p`y-7>MiMVx#ay$DPqaJBp-bvs$a"
    "03tq8wsr~W!lXDF`Xp0xx0p_Qn1E-%$j!7bO;iIzpW%{JjYION^=Np7!;QJ7{aj4;Zoxf5%%K5&^Y&^8W2dH}pa^AkXM!gnSeKbwMo{1x%oPGF"
    "FNQhqf)yt?(r+Oieq%NBCri<r%h9Cv@wva@IW_!GqL8l6C~78Pt_aE&Kz`gR=MAo!O6J6rP~uR6JKkB^!aP`W<iC$Kb_O#8)ik;3I{p{zR=}ZK"
    "#m5B>R^qfWyYEW!KW=Rh0)Q8IG`Qd>_O3n@5Q;W$D-WDwl0~)?MAoFh6sGT)${xM<tGa)W*g>OSD9X<NZ%Sr0z}R&pI#g732Cm{vWwxMtVy0In"
    "LvlBZxu1Gy7$J4y2M{;XWCgIr_~ueUl3ojp<rw-{gil`kHlg*IC=h#D$Xmi@Uqp?C6M4D%&_@R)6)fT^Y1$HcK=jaShXpfOeJFB>mzQ+7y9j%b"
    "-1V4h<CfiIt4JED8z1+Zk_Mnha(XT(GLU8><aF@Yg)1SOHsloeksyZRgm8}a{+@*s4T_qT@gEkGc^Dp)yfe}ZzBEY+at|uzqe-Q2$+!Q!%qWeR"
    "=cWjRJ-_>bJfx#scG7wBR+?N@^!#KNY3I2!h~5qhLmwtEJci-35;qX3|LYXVV%wZ2`Ia)bTYqKuBANz#>!MQlstUV%VMr+u_<NR_j!DoZA|tVq"
    "7m^ul2IWvX`$QP-r0uS{Y{smDodT~06!#HS`CcvEG*$BhZ&U>IM>|&vJcGro(y8B%?t4~m?2t3PVW{+vr+U3>xY5jipo3y^qLJj{PM<KH-<V#3"
    "uAqz-<CHY$z>VaD)>KI58~faThI19WSME?%Y?LHN$b&OyTIN`yJj&d|J;a<IEDOR%oJ5-1SO3gbpsJZSQPRx0<tdwU*pxj|G-Um%po}vd*GB-r"
    "?q|>n5bG`7|9g4UW&$GpM+okZWw)OVjHUkf@VbwJ%uFV-SR5=`_)lG}KDuv&vwb1V*^68_K?P?TJY}(Yn9dbA9R^;R1S-(I956HJkID0*^vfJx"
    "oKV&Q{Af9s=VMup<Nh8&lR@NhLCXm974Qv6W_$*~uF$^JzV4^XDdc5QV<3!r9`ZmtC8#f?sHWVA&4Z%x%I+F(T9ius2#W3xtD)dA7+G;_!9|XU"
    "dyE_8H}fNkRdfjYl&^Mbt6dK;FybGVHKann=N|5!oi2|2Rifq4UKc<^5gHP9ca);I8;r{5&#O;|q6xAG;fzke$Vu&k<=Y3yaz);EkPCEy-w@YP"
    "sYTb+ym&vYL@~y(kq$K}s8{`}BY{xL(@ZKAO~as1-5>)<%%nX)4t|_y4o{8b(83t}C$O`%0sjvbZYRAoryuvg_bzXG5r2XY3&M01-Rc6ckD5Ge"
    "B<4&TL!h-B>?0(5IkvNc3iBTsXJA|3NCohdj({=*Kp6}TwY+8o4`|!*!OXBz2(IgAQSh?M90J=6#)F(M5+nrS$OrysyP#87#%n)rkCs0}O{rCJ"
    "X;=A!ZwtuSv@GnY4Wc1~csGE)op>83RL6B&8-TNBnu_vFvX;#DrY(Cg>#x`Q>gz}Na*6ohmF6gR)Rd%Y?uDy$WYp?>On|Z+tmcNX0S?G7*1d8v"
    "+gl`VTm_d5&In|k1fhesn7Ew?(6^BuwWsMqk;^f^lB-F2enMM(kl||H?|#zdHmR776>28~T+g5cSWiuxROmFX!2MU|E?H;6P!;0M!ECFJCuxPH"
    "=3iRzSj1NVY_uRzhX8wuI+7+GQE2Tux*uMGpfYcD%BV4VS`%_+w|m1`_m>1Mv^|D1vL*Na9Y$Zn+u@Jq@|^Mux&ttQC_a!qFhR?}Pwd7Iunu=-"
    "ncmk&QfxKNHl<!2nHlPY7MN>tb1aaPR0iY;8}`A`Sc;6(5rdEjI*hB9O||nR9;oG92TE;0WULTcpw*$b;%5h(^3gHv!D#f0mVmo(pp<2no+28J"
    "g{ncp5*?UtKL~9H5yB9}djZ;ZKVDW~0HNMibvUly`i_ce2-Q>Ak&!6|r47vV80&hS%MG|otcdRu*r2honGbxz%M>#4vs{>ZR&q0UsNP1{)CXMs"
    "v3jx!p^_v@qL*z@j8Ckrwv}s~C>n>h!V$&GfG^X!>#VaRM%bmlgrjoYw{91AzmBUe;HUB?8!1q^4Jj8JsPum$FQzot2D+PBTX72=$J0{GU0)XR"
    "^!MDSr4`s_zTvykV)+W)YG)sXl`A0cjNCY^;TB_qacJFtN$nVg2lZpJ$ID{FO$?9PhIzgl3aARoVh0?ezoC04>n^-WaQ*`4M08>^5#-<-jZs;>"
    "=wJf$>!zLp>bu+}{7u@egIXRlxg_|kbCtDk0@iu{Wpq|%QGLRQ2Xg9LH>_o)tq7BqWXyP5kTW-g?dWq^aRGRiFeFPTRF+%XwS-*dtn&bXV$8}3"
    "P1R~xE7&_v$&ci0AG^+hPm)-YEQ;_R$6{g5&=os5aW{8GU&kK}d?+MI0Rimcz<!Kim<B2Zkvm>i!1qX>C#P^O{@UV&Q={Wve}oQ6T3QYj_EG9@"
    "+Un5D7OzB8#`CD=T@*5aHuFMv)pZwbc+h?ZJ|wGseO3n6K*uuqi1KAS$LB!HWKadC=Sw;Mue$-3;Q!;(;T<qC6|ruV>P~}pE>!(Ag1~YOfzVde"
    "jNL2Of0$tU0bv%1%3Z{B(dlyP*H30n$<AkEi5p{g!NQVE&Hs3t{2V1Us^{k%kEM--{(qypdcRxLzJIBufqtc=(;~ThwEI*|R%Lk#IzX)q>@^J?"
    "yQno%B7k!?iq9aszKVRw)lI|aDSrTr`stxJ(B(*RFeS)PyOE1xn}9T8G_Kjl(%h3m0pvPxx7k~U-@Kn3SE?L5bhnrW`D>qtY!VLspA4(sf@VmW"
    "R6263BWT^ZPWFf~(2aZ1(AU&{V47RD!!x<i4uB<}GnizvxPi_up64_OIx_1O&jhbyc@78K!+vg=w6lNZyBafebO-nkHa-V5%1vc}R~(9Q2ui`<"
    "M98+Eo57+Q6r&@}t=`QVcPNaB6vM#~@8lmY9&c$FZRU*m@N7YtIBS7e?op#wWmMyIp^4)@uUv<yLTl&5h3NM0P@jArCcxQ0reE`c2cxWHy3G8y"
    "8in3VbTvj)2!Z9ZlhtaK^<7#!q<8u`sob?)1ekL|4PF>Y0-FWLdM=RR$J5>7%0y;A<WP$%OB2;5O(1yNKk@ldgs&b3{9a7-bYG*C1_!E{XYWHD"
    "g9DIpytb2=W|Cs6*j31OU(VJ!&=srRgjZnc2Tw2n?3UGwKO4oTE^Ue@8a4#_!qE+(FLz>{F!@JL+C}c&0ZDah2An|?8^*>e#H3~+6rvJ)gSdMN"
    "b8@aQ8e|0g<@fccZS+)RwKKqY^%G^SZ)H@KZ?WC~+a5|~VUogx1>7>E%1rd;2#`%zak%#G9o<b@HW_<qknDTu8TlBo?MD@_dOmcK*KPjGl_RH+"
    ")uG34EPKikt-Mwy9QKXtMeTBJdt+7+c<gZB?CnH$t4VjU)FjtXNiVP4q<fC{4Ne>tjtGo^*$vfwq-kn<41XA+UUh@It$@g_19#2=<l*fP)%SMQ"
    "LqsAmm~Hp}4MeenhZ|LFG^u3>1+{Ci;mw)`0T~%w+z21BK{zorWe|6*4>35{L>*S|m^GBR7O&Blj=}}d0Z-l8M<87ZosE-2c&6H*jioq`ojs*l"
    "&TzQfJ{0}IFsagWRr>#D>{mqz4b1i6BPpgMkJSln03~|tYVAiL<MjSJF0Z1%Mv#LE2vX%rdFYXZd!q5NI2YTJx=mTsbA|tFLuV9d;0UJc#)Wk)"
    "BXXor2k`ID<*dh{=rU3e*0ukB;i6U00fYT-=#eXCX)|vxU;p3Lrq$F%K$AZ39&3m!xy{^u%rr$~iuSaFiL$9!t_LLYwH~tP)_m`Fk}jeysB+L("
    "K~+<ci>T0Bo3sFT`9$zh`ldmn0Z?3Nl$dk8Kv{Fw<^OCFfTn*?8@Ab=r>-Y?y%_L>=W)Eg3hJ#(yj|ae0L8(jwfw7pi8JsLjw?!Vgz?a#Xnvpd"
    "vVRSSzdam_Q`NH8)G$l39t=rAuEDKn@a13mABaaHo8zEN!ZhD7g<D>)VRo=Z-9EV16lx#%5v?38hM(`J0K1vy%#8?BbFG1LgtZo}khKRlKQ(0$"
    "7A3&JClcirZ*okv%}e}lSDxX{A;pwpEII6#cCuF<#4*?A_{yz;EBK<^7IOaD;H(Jt-FP{lE}M7aG}i2*&3a)1j+8NRCuTadCx|k+yy2xs*oauM"
    "7QC6;AaM7re-qy$b5cd|C$iiWudH#K+<0)CzZ8ZSbAv!scl=rQi#*&Rvv-rb=3P0ZA6`Z`Z0S@%d44`zd-P;_;7K4xKMboAxK(YHc=164-?i+D"
    "Im&U?y`=H5wT}@Ku`*r61O69vOrK}Irsc`ntn~g-d$b5bAw#$@k?mt@VVij!s}F^hr*x>wx=A6s+@$V&`;9Sriysz<0jpTl@j|N`_5YCUXKoP-"
    "zP2|X{V&#aS)S6#0J=F>X<^6&(v0Yygb{C2<@(kJu4XP^ltSXKYA7W(lDAw~&)BuWwU1gr>3KMhsN1$W>|4d(SeT~Rx51>BkX%nmCrKLM-*y3y"
    "4Ws*4J28UlQT7MV&dpn;w>nkvrTIiFK9K;DEj?#}z;Dg?+y3svU3>|*=RN|X4Klm3z;%Og5gjx+AMKM{nB4Y;gDt0azwrvieDQ{<a70vj4tex="
    "R$tQF>D4d`QvLps5dxquL+S2W^u}Udq~~s+-@>a@d9nj~^85`k#uJ5W*R|)lTEfCrV|nwvz%d7ssH#7J958qc$c+;H6-*9YGs;a%x%k+^5jWvo"
    "DbG6n5;`1oQ&yUjy`;rnYF2Un1lRiBgD0G}*y+BnIJ9j!^+^I^%2#*I{rH+Q)$uZ^e@MEt>S0>xA%qU_f#Jg#z%RUO!YEdAYwcOJW<{RsY>s>+"
    "a_jLut!mT8lR&34#_G!L?x=};GIXw(F0awZTT}~v1E-<EEW$~e2~#Cdftj$^X?(QU=BOs?FBJR)y4@E`X%BXTcxKf<kJhSUT&(c%Mh}J&$g}0s"
    "QlXa))@f#!L>dS|yN{FEClao~7MdQQ{9xM%N`GA_GIlFj#@vJMtT(xCAZ<g9fssYxc2kM+gk|3tM4G>wWYsb9(9reyT+(p!u6~T*;ed3;3d&3P"
    "d3^C*CTO@-x9%W!wHYfHd^oYbdk|O5k9>gqz$&4=_FZ8LukR0_4Ih-YzxvDC0A(IP3Bf()P3Oi_2?2<Ec|P{cIt%#`F!zSRWHOBkxgm!wrc~#`"
    "qj(i4^Fq`laAKpw{=Qv;2LXhf;8$HUC?4d;-oy#33-cZsc<2Ci?+Hq+Sh#LnY^*@6-rk6s^KNUlKGoFXSU!JY6|dj4ab?2JX5Q$10=f%P%W8-N"
    "nXN;Yj@2#KR8zKB_lMFRE$k|#WSMkG+-ky$TsBg**|_$|$$dr~oRL%C%8cE`maT`XYAxwaeD8(P&5Qx9BpQ0-Qz}_UVRMe?$vX+N1mYg?4VLy?"
    "G1*hU`0j5gn3x*KQAxR(J1>A(Rru#RHLha_Lx^~V{IbYYTwv&zq=>vvPoL_l=Yc`ObwFvO`@!n~cISMfBr}4t!eZ~Lg6#%lxcW1tdHU;hPs9h9"
    "{BgEwkaz2nooia|g(T-Pd>&Wk`($;Sbon$S?v0MYuR$Y-ev!a8T2rlUUn~!eDK95U1L|BnR8idWrn$R=esm80=BTX(0LXx{H3NQxk+Xg#I(Ph0"
    "emS4wj7Q_Pmo)VSlH!-oOL0o*@%UvQ4t8smRr+f0X90lRfoXv8xo~aFQ+A{0c}pA$k2CY3n<h7F_9t-e`-mHQ&^dm5<sG%8Sns5271pQL$ib6S"
    "7-@2tWT}~54d@yAWTq%aYvNJ``t(E%rnb#qaYwn)$)j(Z;-fCSc!j7RGMzsVyY`=kR|*MSHaMi()qOS)J+V-zrv_ArQ@^8L>a&lgrTvG^d-jM$"
    "08gt+JEdc8R3iRN3WUpRm|3rBHE!$t<c0=u7+GQ`GVg~CC7-rIRdPNqyp_mp8+|kqQE|x7!oz0<umQ|rX`4CA*o-jvg*I96;DmkE)8Hi^4v07_"
    "4ngXA0b#R(NS7!lz$+4^zf+e%+z1`AZEvk;(rt~L^(vE%<Oc1pUhm`J!phYpmUBILsRCHLP2nc)z<jlI2Pyn0CJgVjAg~j*JZ@M1m!ZC1VOxq7"
    "KdkfkIuN?M?{7&y7lr6j@s%BIU~{e!Npz7b*XPOXYETCzt=}RGkyj&~&W?5`#oZJr;Fg&`eQvEZ6ieM9jju+=1Iy~{o^)$FeLrc(iHnG;<JD9N"
    "xbdS>*@DA|iJppEHb-}*x1&Y{;u{vk_&x1~cCZgFMGSacRWU(D1Enr3xJqS+hqP83HUM@CfNR3QIh&Ls-vDLA0h76xA-ajMj$mX^2J0}uwdLC^"
    "n(oc4R8#KLaWhWd@JI}wqs$UxJUvtt1EpyQX=2OY$>RiSmLu^6!}#R_xfPJpJ4G1QyD7zarxbRYqSJaMnqVblUEsJ>Ix4JS|1$z%1M}j;a*oWT"
    ";lLK#?U!z|Y&5TQ$W_z#4T+z9!B84OcSI*GG3h0jXG~Js>XA>apyuL!GvPLoocVCs@<(L-SA$t8NPvO|-disN4hK9LQyBHZxl}++C@tEG_R!!9"
    "=d51!180hm;^{d&g8n%20ffa?h{e`uRf$|9Nh_u?1)%~HPaI}WG_;~3PQK?h9d_WKU<rQ!Td$u33){Kn&j&i7jQI3OJ-Bm2tbH1_12A!-j9Vs4"
    "MZg*`haE^~K%ER{pg3*YL|(aCdH|jfi7pFHKS1R2N8cNi@X@o*x43D}2LU!-&B1=_PTDMOL{#eD{Evazx`~l`OZ6u!4u9}9tw0AQls)`x`Lt`T"
    "-wGhI3scvj!cN-Eu|A$?DA(pmrh7$sx;1AEBsBTIvXEZa6bzQuSi9E9O&G64x~6~Hqu>`@(bRHo-1+hLT1BrG1VBHWTz~K($tgiaqC}Ar(<@C{"
    "zU`G?tCgP7G86y!wL}*^!!GCMom!Hn>s0!8Jzc~6Y@PVZq5$!eO#Qrkd*4Ocx3F5alXQb!)^T8tJ%83{tU-)B$57t%JKVL4W$MA3kC_hIn+#9M"
    "S%Q@xD3?k{HzJqNx80a{n6*!PP8>pjg`=ssy@7mTA;YQNYbkrqDRu|&Yg36V2csZE0L3w5-YQfLOumPtd~xn$JAFqKp5AchL1b*LZU8USwm`Fv"
    "ajltnbbA@KhiB*TJ<lYIZ*Du>KqK}M*z!HOt=jRO#u9^l8@LCSjBz=O^RH1Gdy~;4hV9JKFl3|UOOG{+Mafe4Tel~-uCqQk_Z{B{7TubhT<sax"
    "$;^s#b@itj(9ziBma$7qAt-k<aoIVqd^*>_2QfoO$IO5-GqiLRP{g?y4J=P3#zTmgS7?bSNc@*y&Z&Se7p0^%6(c*HG77CY=fE|>@;2XG-)5D}"
    "<w;j8D2%bQO8!8&7Er0E_6bbc^U8{Vo;kuQ0CmL<)>ajkG?U$#3QDjbGFR|VlC;fTtGPH+RXhmn+s!R?>5w2)g`@5y*VL%+Bf%6seW!DcF9|X6"
    "wnz!X0|xbr-7R2KC(ikUuzkuWu`rUJK!RB*+o}5fywbcE<kX}@U^$C#q`NFDT^xgY>ANddg1^(|vcgb9e=nxcVtd6bSbrKp<<v})XR0k2ffvkk"
    "Qj_PvwaKla9ZeX@pL|cq86T=Ifg>PsXW=$I@9FCTg`)l|9Q|p-o${KHbSsA8Fth$SI`X=6IzL>@x+N(1VSLCoe3cm@Uu*A}o*VdO5;qv5K_~2?"
    "8Wwf5!02;2(Akis4V!dk1Ka(wW8uIChlgQism;v&HiNXdy*CbxyGUFSlJ$n%4;E2Ht-6y$!(K34)RvN3I!VKl`%~%c1}V2*mb7`zOw>JBNCjpw"
    "c$2p@{C1_)Id>8D2mc1NuSbXk39yqn28W8vvL@kVLP?VvU-VBBBmx|2nSnbuW=f)|pGfpa(v~P?UnMs*H!ITTt+7F}PQ`pBpj@pD&C>{06-J`("
    "YnS$RYItnG>Cciz2oG47mI9+{j*8BGL_e)uvxBX^W1|wfu8;rw3SY+^KEA5wVNb7~72df1f(YjRqj`86Ef)9-g2G?NIhtFKag~^u=q>h5CfTHq"
    "DA&)lfnaP*P_?iLRE<yjMlmET;W|uHP?dV;$fT9N$|v=T_auNDSq2s`dW-MruHCoi-}$+q+eOLNh$s-v{Q_B-{N7E@$^`miSJ<&INloU087ems"
    "l`~E`bkb7Qt64b~fw+c1-_L#|*!{f~V;N0A>o%kV^7Fnnl@@X_J`sJDx3jXg2a(V9ozc~_p5z1u<#lL<)XvnsKWwk5=NCE+jzJPe##4M5MlPH?"
    "Ih=S~2?J-imz17uPb;S2`N+ov&;W*&L)_#?>s$jZn!uPJC=S||Rco2F-e2)WFc={ZY#c5}FG!M>T7pc<K}=;_AlO}d<rgg=glgLft+jin^Q?Wf"
    "7D>UoPu&l4M&hrBJ+I$@$udR5j1zI;(8kf>v>hFjJ_ej}D0Rq&7BRo19+`;gjj-H&#&(kk7LJx8QyLM*a$ADBtT(p<oBzh}(gH}Rgo3`3MdVjR"
    "24sU${X<vHYTtwg<PV)U*=J@9S2}XU?nmA0c1@#BcQY-S^T=8`pfB3GL1zL2GTM$9+3*b~68p(&&^Uk<?AZxb6dIpQ-?l}nuH(skCMWMCd^e_M"
    "!mJRt{-5$KcGq*@w`@7+p|?2tmWDOTqyNqQXMzep`_4kB?UReMI1L4Ow9!=wh?uwB_j=iLZLfW(x6_HVE7{(KFIJfWMwVBlElU2E8Vl0u0B*(V"
    "T4KonfkM}Qiq}8}C>n0TD>RWg_z;T^(CpH5!t12F2$y+dIo*dPqB9cuwYGABzXn8Cj2ZrfkNA&PYxV19IbB=4UJn%+?o+_Uz`(@suc6PSaw;6z"
    "Rix?HAK~uj_pKG-1-)zuf^@js@k89CLT0@>=h>s$4^CKg!G?6VFhsb1B^H>-BEVYl2H$qF*XD1-P~~#qIT0QW1H*cYjR!2wP7|xP3XpepFdNUq"
    "{5Gj!YeaasgY+F0^0B4$zJ=fDYlJ%OEuRPs|1?JRbZ=OW`HP#R9hZmYqnfpyV30Hh93}IvkW=h-7c{ml-F!M)Gqt)M*o;ox{c+7iqgV0?47yk~"
    "-5TD1P~)e=QNP|U-tL*!0wD!bF>Ds@{f~$Uv|EM}OKZBY`^(cb*?R_0+H4TeNqtVEeKG4SNe_j9Wgt5PY<dT0O$<3T^C7#)!zSg#@pmb*rDyQJ"
    "cZs^pX_nPPhB=CP#2Lqzj@B5P*cJ}>#-GLjD1sjx*{3jW!*<!mL2a(ylD^p;Z32=!$YygB3U~>z-U(B9SD#YH@zKl7ltCy|k!MFB)rZ?Ow2SyW"
    "BvD%{zt^Kda{dz7hW)v}@gh5I^3R&i7$BFIVaj^43Q^obIX>dWzNXgCh2|`k`~M^l`W&^`t?GKWBnrxanE!NbyM3;!aq_yPr33S%q{o$W4Kpnd"
    "W_57kfWaULj7pr1pHEr=%{v-*6}2CQOk8Z)eBYl#s?581SI%fSspg)IWS^L0Jt(4|zGptyfIV6ETRSKQ4#!hRBD*Lq7@OR^Rs1?p3<$pXE|AiI"
    "+poB@J!?4ezKz6y0l6gfJ}lfu>!l>=uUbP~WMi&ZWdLk>_)u{yuBbl?4?@cgsunA-TBQd{-Zl_1(UhaFdpkQC+v$kI!7eI#b+j!8M863!o@wJ$"
    "<OQcooJsBi7MXU^W><Bm!X(B3xPNR|YfBL!<>axmjy*kg3-Jc2l;TnupjBQ1SQ|b15|7xJ=3a5mOn%4>{tDEls+^vzy~Wb<fei5Cf|}Aye>@x!"
    "<2mk!U!#7bqZ=3gHE`id6kpz7>N6uUtwRC;6i!Dn3!6@C2uN!$H&Br0Qd=vZR&%U9E38w|@r@Xt4t}{!Oa9>32GHir*Z>#g6c0OTd3Q6a&M3P|"
    "14%?b4B}&TGE-(zr%K1_hmG7W+|P=5$U7<n#A9Ab!Ro}-n=fCW4bzI^r=6d=3*znYtd@Wy)ae%CynAC}kqNtuC1g+wD_Pliubo`?A&);>P!(VU"
    "^C!TGHrCEa<T6M$hz4C%mx`d4!TUzRqH;}^pP6>>S=SybsDI|GITNpE3`@XEP?EKYAoQ=~eBXV7n*oWPf&yZ);v2m-N51&7J)=|BtBy-^6KD-P"
    "Ad+|CW272fS-*{_7mdYUyyzrihCL`yRbLcKIJK*XIPhdtK(fR1pDdl@{7wZaQTv|lsp<s(0K281oHhf^M1|NPDH8Yv>%UvHryflPg1qcj?7jpE"
    "jkoJBR!2q@_c-a%+qBP55R0s2l7P)p6iFh7t>m6oIo38zJRl(L0W%bzD10ARFh*ahupY=5*zP>f<4JulWccc&Dgxe-(?=?k#g8EC8H3~ic*|ni"
    "be>+`YXFcg)m0rgb=;{2e<~>|Yk_5mu@V#gHDaAyR~X%w{C6*OaO7ROGF1i1wn!P@8l7<l!?r(S@3l%U>{f!^sRrJd6!(ikv3YmppsfP?AM?~-"
    "(?#iLU+<_k%S5mJvT};K*v_T_LMk9&fdtn?X%4?x0;<qIj_3B9QhC^kJ&}S1|L^_)8PUn?OuqSvSvRc2Gd;Y_Z@&wj*QC@NhnLz8_$JHD?sud1"
    "?+H2PehZdXMber~Bl^kUk44f@ylat>QqeV7pkRjT%KxVlqs*HQ<h9KE0r9U8(GG*VVNMIVS&2ftRlbqhU~=|gDJHCf?n#1meO+SP##X!+<3+m9"
    "f}8IDsEh`@>qa?=gN!1XlZ3<Kg~>r6vC8u&+)pU1rP)=HI9yJGaTAKa^mo$P)}lP;(SN3IHgrNz5XN=;Y>_5SVu9Mh(xXFIgPbi+&yMX}uqnvC"
    "ibaNpbOP(<_-<Ru``FFz4@P?L#7NpRr|}3lAmGOq|7nI@?fN11tTv&FPyc!tzKKXC*GEokV)Qf9ZO*3o7VaHjzjXx~tEs%1sjus%&(A~wyEG3s"
    "=fvtw3dyb%nv-U7^4{gWmo_zDLm0L*3+`tcrLcnBT>1QyGB@_0FOXS3>E^ei=oR$$yH&cyPi)7h(GeV?on&Z56_-3h@Z|dm)Nwy8mBsQ9mi}-b"
    "G#t)qP8#S%;^-zy*gidU;8lhADs^K^Tk>K0s%+M#PojV5wg&*sEvkb`xRiqlCvk+vF@)scMoj0K(VLVMSil5AjemhU1x-26o^t4p<*5ylrUoHh"
    "6R)HMX?R@q2tACrf*6}Fp&no;<sODgZp&hG#yA0Mu7hFfUF{c<%d!;FqVia3<Gh9%_fLcRCjynSvV`!(W3}oOXmwIdXsw$mWkMgWl%(%9My&hE"
    "?-@Gk;$@^D5HEQ%+~-LC&_|y2IGH}|Qy8<=wFpwt{=z0vMLztKy@6*nR5%bY{W5`#tD_cTiHA+uDQ`k{Ru3_MbM3pumD(w!RXsaRJJ+dmP^5CO"
    "dX3eQan`(Sbhxp#Akm=A426dke$n`t1y4Msw70%b-Q&e|t>?}J^w{D@J}$iA8a06;_(j-pbCmAx31=WhlOhg}xbqa0Yy@GT2!lG3=6=jQ^sjg="
    "N5hRm*2y~8qMcsdFq9OU(B{k&(v-@-xUkd)xQUe|N@p1n2$U5z2&0VZxB;$Sxkx$SV{rn8X?lXxCi}h0)>~s!nvewZY?WLh8FjCJk*eQxOWc9Q"
    "p0@o6E2K(?_R7ub8z?kzFMx`XgVZnwxd#;YDJ!SvoZmAU_OIUZ^EP9j_xPS<g<JmRuA3w7(5p)zD6Q0ilWmqHEto8^iaHa8)&-0~=O@=ZM&n9Z"
    "@}#lkzX*G{QZYJ^+P&1=pee(ZR|IN<h=fm|S7A=`pPnG{r7=vcb2CunqQzmgoQpbMZ1YO!iKodZ!dNCfBudPYhvl9?Ug>I34C1mpU2Jnzyl17z"
    "Wqxz>F<{r??3H5kcFE_$+4D7Gx={*4oT9F$*IJXfUBxIn0v6;!EgF8-QdPwA5)wmxb3mUPv0G|gPazT2o^~~|Q2StX9g>7&8mK4o@lT~tr*J@~"
    "=C!a@l>)J<j;ENJbi@jFbG&izpAJ7O*m2?**gR_9W}$V!@krWFTaJLcmuy>+(hmRuiO7J8Amc@8Q=+}C8)%L%$>3|cR9MUF_VAEqL}hG*Z6ZNJ"
    "LWvos{KitRTZ6o(r<kKTXXJYDEURJ|CoP#hD<M~W%&33bycbIKMCE@SK?y-ztTxxgujTs;ZSBwe=97A#2}5NVgG(!V5I39aWqa4d`(DjAvy&^#"
    "3FXj^bEXiXO<6PlDYQY101a}?5e48u;vWMFET>#h)WdoizvkM<wLD-Olc)=FaVB+0x>HNY>Yk<w{7p3wa<$OC!jogsuH|-5Mhv|$N|;Tj@pV$!"
    "3eAcrop5<de|m2`g{0THP1bQqf4S7j8mS7ZkENiFZCx73T)rD(CwUxE7`I;T1@ZgOcKKMQ&{@T^G>!2Y?{GPIlJ!uypuB1rz1?1LkDro`|1Ar="
    "gn;b2bJ-`)1@Z<=j=g;JclyWfL|o-Mvs9r-mIxp<TO$LDF1fQqsm71UrfOunaH0({Zk?est?<1%?>d+5mnVMeh36|Ha@T>c`0%O+cV?2?m9XjR"
    "c?mh+U}s!aZsu`}h9>HAEPgI&bVrn@T4TK}BN*k`m^u*Cyb$T{iJY@=TAU!LVbo_QVO~b1apk0jJ6GLWsBlb7WMcWr!F~mShRw`nK0+Xc>P!L<"
    "6@}zd(GtT-?FLG<y2f0$g&I7&TBU=iw?Z8pNJurLu^nT$6qNx!12doVrA8}8fo}UxzI;5%%U;3h#5yH&U1i1ObC;a&BPyLQ+cw#BjgoRI?8JH9"
    "2R79pMowr%6P7PS=l<U2*8@=QMnq##cOUa5LtT=A=PR^JdnnO9E!udZry~<YwmyH%=!E;(S`<tZXtw=!c*mo%ie0g2t;kR8@P~0cEwNK|&Zbvi"
    "YqrXKy&<&As}(oCsgtL(489C3@87WTovQX`bn0nEge1FxREd#rb2NN4{>g)cXPjdBQetg6`3>s$Rj^Jvrb%J^taIM`GT0e)nz5g0%J9&)O*<_B"
    "Bp{Qqq;Z5T+Ci$HQdXx{{M_z%(M*GO)V@SkbJ-Hb(C$W}@@_r}aJu|<rIH$(+-s132aYUY9Gis2?~l5;|A8`oRZ6d+J_12G-QP!Ch<h><qVH7a"
    "DuOT4aZZT9DN78wNH+U;tQTh)8ehTv4p2;u>CBQvK4RV^qu_e@02^H$W00StYW23dA22b74eTR_p^dLafE3#;Q^!GppOtAdaHH-2k`Z1{(UTFV"
    "tS;}<dWiTUeG%Njb=Lu6@2!HZL4qq7duYfyrrBF0f~MH2$`w)0cj~grgy*Suqt3n#lZhXbUFAF!2Ts6Y(^nq>iV2HAzGsAZWRWgOXECuS(LR^|"
    "+GJtzHC9B>)s*ecE`I3H>F%ml1r*!(u=59exm1g&e(OU6Aw>z-ebn5Bg9eD}5j>21Eo?;WJbi}Dx)Ba7=o4_Kim4ox%ZqLambay0vqy)?;Kkyf"
    "9s(^Prc%@3<;{F8Fz*enTM^JlR{*A3!Ea%MS2RJm*a{XfP{=uud+JrLp0gb?g+At%AcK7ka0V3naLhkX%<qjrhTY&s*_m9eMdASbJ{oD^<T^`*"
    "N0R5>&CEK0_!A1}L{%rb)1S3ij>84@OF9|=RX-f&!6ZC!=`EL2W3D%S_nQFx&}#{NEu~WAd-K)w(A%M;D^#Y)3q*sT6!pG3^Zx+`-o!eg5@-s*"
    "@;6mK0U4WQx(vN%Hk~{W@(~`>`rUoY#3(Gl-g&*cbFQC%<hcvoi{vzSskxowCtkE5Y?wMe6Vu0iuZ6C_HTQjp@Z39W{3H6aLA_xH(_|cI%U|m{"
    "cBVE6G<m}gC#b(XsOvkvBYgn=pfhJgzgWhub%vRa%qCq>|3-1n;kQ7HGn<vmJ3D!S3e=Be_LgjNyypU>j6!Qpo!)J?F*8S>B+KsJsnn~s8-WJo"
    ")k+zYk>N+qX2GnBZVMF<Kv4MRG@akKN>hp9quI@tc+-{h-9!}^N|5ZC8aBgnhY#UmqHU7)0?G^SYS7@J4aE$q&f7qh?py(gXa42BG_pV~7kpm3"
    "%B!GeI$w4-jU<GxTd;_xu5~p(6gKMO-uOoJ6snZ>-o_8uM(RQH0{PTyZEyTY=DNY{m(x1l)?T0m4wD~xY-MY=S0-aNg<fZmSZZg7&yeEgEd6=f"
    "JAo172Q2?JjASeN<1rj{MkTj^zweXmLLpMcdp7?*jkB;z3Y^QS74Yb9Bdnin&`tU)j9KbhD8Ok;@~rF~-S0URCGZcaIGG5-*+v!n46lOSpV}Ne"
    "JqG&EgDV{rXR`?7ZBP*M2Nbs1n30RDDzRbcJwVQV#d}cnQEogzWwH4o1Gc46UAY&aTWJ7z+C=zS2?KyTyjN!7J=h2}wXvP|Amw?k#Ppa;H{a6|"
    "6E#um(>*kUvHZd}Hw{ukh9W7UqeDloJ+k%{g&KW8EjwIAK<Ss$X0cE10Prx7-c>XLIy{v>Nx{$+2f<fa_Y8Q>#LT-tST5W(k-olV_z=%{sgDf~"
    "9<>H(gep<WdTe^g;?R`LEAHVWqokm+Z_(O5-vvmm-w8#Lg>FdARJE4=QnncK&*R(PapAg&_~qYC2^C=RM>YRN&XQVs!>Lt!2O^IHoqa(0X}3!8"
    "Z|U+xiqlIBXsqT>T##1T$P-xn<p~h9O7AyI#`d*CEs^^^q>Yw+o$J>6AG=blR3&HL{lt0^XW}%(`IsN9VZa9V1PMwZ(3Y@7)T@X~P~5Pq3GHSY"
    "BQok-pJQ5CB5D;1fq`|hJr_z-TU&vjQLF)OG8Pzy<+;jGfv}Hn@E(8W#>OfU3b*cpZvKYbs7|-9xuN#1nZLGoq^9OypqBiX?P!P<w{n}w)KoH<"
    "5qhYxp*EL>zeIvis>_mXnEgt70H~S)5-bVnxdy{)F;fO@y;bt2`n{x=1`>7KZ&3-o5}Pes*nJ51s4w2)Vkff=2HA2|!D?#}JxW6UOY`bNXE$0d"
    "CS@%m#mEv)5g#ryYop1W;6{K2-xXh(U}>nk^d>E`CkG48#2R#|GpK`9fYOZDCMb34v#=k+XH$_@Csz@O8C=9Y=~2ENY!BFZ#<e%Wrq@S<s9imr"
    "W5c1qwwEBdnd5+3YJXJVFe=`n^$kP3?3{{z%``E@>`7EsaV{7emaryh3U&RKod%Nma$)S)z#BGtH$$HGykE(MX>E%-z(Vz;&4q{{!Sh}&cAycL"
    "-8@s+xjM*+S>k$$T{ovFdD<a(M9a`s3h6dCly9}#sY2i`kG?wABr=dZd)eM+*!W8nS~K+b90RY|Q27?!l8qdA8HTx)Vz3|XT<*1*orS4>n+P3I"
    "Ro%7xw6el`k+48;Doz)Wd4)F@w|mAW0_;Hb;8hZ8B~Nvh;djO7l1RRtlH;=>Vt8^4R<AFRgOtnTXIF$y=IZJfikub3n(<CnY;vKX(Pn+|(akfh"
    "a=NtrbwKygNX(ojlu%_F&jL0n=kQ0FFf^hgF?*;?)!~dzIloAjFC&ReE3DeSyE5y0-&>KbJvx;)&`coHp-q9g0{e%8>Nww@vbq_Cr&&qcBRA2G"
    "p)GJ_E#Z{sAhf}CQ}`QqEe$U>L~9{m0nPv%=GdjC=7kjklf0&=0B*uy;vErvai^f~hqcn<#;W||VDhFpg5w?Ldmx6J@99%|BmlL~zUgrgV;%o@"
    "`5+$wgG53YGWjUHTh@#Rm<hpZzTwFE8d3LB*C^=@HKfU>GG`pf<3vcbJ5Tsm!SuE-2tNazBcD!uAvb{aAE1E==W^P7B=Eb|L^+#*?6G>>28Qei"
    "hU#hrNr8rf6k{wnd=LlUTo#zd^)%$a7>M(Rs*867=w4S?2G`JpFnNbJi!Hwy#)N1U8Mwb9`$Wu$=8ij3)AH#S?xU4TUh(}vq@1>J6tsi;{VzN4"
    "xqD`6LGhePIvA)o`@Pr*7%(Q-s5Djl*cbjBPm6Lkj*MeAu_uh<m4twccuZyXd~BD$$zN+@ME7F6^p<w-l!>%eGm}Lpk(gH#;Ka-JHO2bbm}sra"
    "1f!PJCJ{(*w}Y^APZ<Bm7F*tzBCs52ISQEA&5O-P+W+m98mnnI!U@m#Ak}h8g{!v^XH(d+su<?UTajVq6Ft5@ued@_?DkbL)gKPV^^3E`Oloc`"
    "W~xbfxP%DI#5s(bGp#x^W>j7fe||J~^(WQMkUPz_s2K%R!<E-g>1JDm6^vm@Kb}sgVP=rLNc+BszxS?RJ+~UADQCXP7II^_n8y>l(XiuC$9N55"
    "E_37hwk$rd2-Vo+C--&B)wn=i4gEX(f9c|^huV%iCzS*%04BvKFmie2<mr781>29oMaWF3uv+r!z9Z@1TWoc!(drjKK@ViC-|Gc0^pIJqXCt~r"
    "C{r!WNG15t(3a5BGH8+}$KOG~-3PRcxm_^v2N3tf0~F{CNA;dr@T;9Hcg&DE@qZhxMUg+lS5hdq8qK3%;4VnCZzb0w$*wj+W2UAR+n*B~J()Wa"
    "I-K%FExUtR%Kxtm|3WJqB68>Fu=_Ycxf~|z==prM=-uycn3MMqYnpr_<nwccu$`cc2jC@}^{^V6q@KV{xDlEjI;WiF#Uau&v@7=`p@kSdws(dA"
    "uSY7?{jazkbd)0t6;g;pjwnw(g$D>bPK!vq01Ykn-^b~B@rL&`05hmom)Z4$WBz?pe0zI9+B2k8w;^OJEFF1YQ;=BO_kVm$P}wZudh_<o8{31c"
    "tNQHP7K2M&jyhvZIllp!np>3^zRNW=n4Mm#7qH<>ZpWkTcxeSZ<-N&=a$gnk=Y#7pv=E{OzBlH5y!w-y5>9Vdhi+U@uC9q6|H1Y=PdXI+(o7b7"
    "AQ7vrH42*3BkxIqMM!szt|J5XXRw3<75vS2rzr+d&0qALu@<pCSq>Ulh(Ej(wztHwUNR721?$DC{JXi`y>a1*v7jC0d$aU_T~V#({^91ff7zR="
    "QYEeFrk}`JjYsGa9gRe}CYvbLH^}6_{&WxuwDk&#VsX=dr$nplA_qeR8Ndh4*eVVML|aw0dYOWpzGGdFK;R<(MG=95dIG=-Ct>28@o7=?^rJ9F"
    "bKNDDRO=2Qu>v3*2pjT?Z0E9jx7{|N6T3TcLn@}-xgT;c{v=d(JC?>Yd%Vc_$`j*(?$jYlQm5@=DIeZ=B5jc2`0WAqaU%<mf#gcN9iuLMBr}T_"
    "nii3IIB+P5Q+pYmFS7zb{w2{c;h32;&$Jwh85i2J=eZY(^5l8V@Ttc5=e)@4JarlBX~1wkO2;cNy0}ETVOJ~i{x{&jBX;XkU2x`VV$>w>fT#;5"
    "aFLE0r0bUU1|819MdxmB7GDvv0HT{5)eS#OEBM*yX6|)BP{mR~e?(1XNL0sSzhWrmujehR4uiTTu6hbi#6d~T49`6dN+W{>A;c$1&gSiTAGkT)"
    "_0NdgEDEI16|IVHizlrt&-nq|vCAxqI!zYDt=34zZ?66Dv_PsPLD38Tmb0UMQJ+<AuBKa!HOlZ5UNsV9L+8^Q_nY7RdJ##!_nXL(DcWwhEh@}?"
    "<87$Y;7E^{0|m_zC(-`i-*s%w{k?s^V=hY0AoYCthHlMQL;9eObjN!a)KKm=^at)mUb4`a(fd@-ZxGQZaJ!-i7Q{e0Pcb}&<qYw4Bsk-B?DiPQ"
    "a|x*w@9uJMEfC3pH}(8;Ggx*&6#!8zu){r5zShzb**!^3oY(w{@-PPX#ClN{f|x3D!6TKOrb*>axnwx38vVFi+cRWwXJkMBDj#zU(;H+yE%0tV"
    "F!Jwp;*?ub@J>XC{`TEyDEY)qO7TMelRQt7{c=uas}Y;}*_`-h9}LNd9(pEo*Z*XuNjk@ZF!6w8#B%wp^WR<)6(sqw0ng|jBuXhPl&XkmQN(WG"
    "uWld)uedniJtTpTNQ2Ms)1^q)2Bpb*DURP>GJNstX(7vICJGx-zr*b;kEfN34L%0<)>0DV$2@M*6PKVxU;AcvGc#vGtp?l+Kb~n+R45HE)ZS1y"
    "J3~i#gD=xRWr~&wna-QY_jv{c%7_5>sPgOyarE7{@h*n5Jypb!R&%5FOeWf*4A4h$N}P+*>#hA&Nn>>DMQEIq@>}<#-UXb#pVOLAr5SjMz@>t~"
    "PdW<%5$<LsWN;7C6<`(s+HQSL3+yW4ASe=+ZxJgmA7xw`wwBru!xr5%S#GZ<1LI53dyPdI)KS#K$4+y8A932iM(S^t2+z?D8)`&8R}UIv&U>5}"
    "V9)i-x!q4WxUN+Y%jn7*nWZ9QfbNsQ6Gv!+kVR`*)&F8ry4`pSa=f^&nJ!gb{Gg-TbLl;c@&2lel3Tu5ze5ba9NNU3+g!1cAcnJE40diWP?Sfp"
    "Z)7Ze1K?DDVpgEh{n^kKts$2Xg8(xYp97|ZZAmM>i)&kf--((jce&!<jZR1N6MOarZlJBm_&56Qz+d5$0R`&6ErN>3W~M@u)qnC(NnFxTIBykS"
    "2fo)>Vhfu%CSDoKd*wPl-E#V>_{qyl=<$V73vvKBQz((-T!R2@r`!JsyuyRGbv%?zXP<{DOq87X^nZ8nktH7$!IGxDg|3_Be#Xm`kW*WH+8PnD"
    "Q3*RGDtfdXh;?3+Lq?&}wnIWJ7rk==NI?y%fC@%uVe|S_+VeXNMogcxP18duA`tR1)WEFyR*Vm{OQA#oVX~QOR%xiy#HfQ0qgW1<-YW3e4r=Qp"
    "$)xOUg*17OPLf>6*RCk&88@~fMuMf|@-fe#z@1k;-6+~LSNhp3c-!j|BJY-ihl4_cZxJOwaRPeB`&=evOcIDbD9=Vgo#uYec@z|(E5j4NcK?8-"
    "hG9vG{s&LC3=^(OCi2%*)X&5cnn<-S|A7eWU~>$1h5BezUFw$Ota-5B^QhhT(&VJbn@L$dD|ABm=on!tm7-h0c3yz%$yFnFA3CZ|@y%t61(RXs"
    "YIb|M+|73i`?oe%;BNEI49>Gnre!Rg-<1DBw1b|io->}@jS0T$2eq2p+YAa*F@}oGxO7dnY-pL79A7oFWg|ZGo*lh2h%qO2sFV**(;#5q#aCfY"
    "JSPmRpJok#yU$V#LpBsPb^*!?P!Lb+x!`>r+uPBI(hW*;gP>=)*c%b5&i89ZN4R6=ch0Gz!EKKAUuHO5^A1Kp#jltQgKUcN&s#x%Mxk2DV5}h0"
    "HHx&iRD$(+?D>*MuNV8>b4l%;q4+Ta)tS$hm#|xRuSYlZAT^{q|0Te>q^K@34E9yq#>N%jh?<GFiHT8>m6j)HZ#@<qtHLhdd5{Ld)K!R?TS~om"
    "otF$oGNQt-mP#NK+Jw(@FQoI<=!Y;h0^BiKFv$3AaL<PUrt|+lW+%k11x<-yy2j588#iqi0)gu48`E!2f2K&rX0h3ykrw{JMd)rN<R7{#qu9qh"
    "cL#?<t&D!V0^-jfU%2G2J5g*0Di}M_iu*?q-OawXH)RDk;(9wZj;5JUBDkwHXw!PQD^&M@aZKlh%GC0=;ioO5rW5iDDf96s=(SATQ*ShmDMA$&"
    "PFK4k`ldK#UO(MKSM*xh#QZLtu<S_b9LNtprXT@p*e;=EJ5e`m@xtmdh+0=^naYK@f;2WGgu!HZ?8-E7Mw7IPke2``EsqtTe)jBp$b3LSEc=Q4"
    "cvqAhbp!;I1>DN2CDH(+0(YL8)#CrK+?1^VR5PY^Lh^KX=&q>L*a)OHIhW0a!O-@5xH6EdAL}_n$x>B-c7}G<=MjU8@O&C0oqIJ%l6^hW-YRQr"
    "6Bl+A=7fm}UrJQ6Y9K<YyIpua7&s~h!xf=gW6et>_r{zZzsc#NBqzg;gWZv{4BlvH7y?$0U*4-!X7b!mRfy#MdZ3F!MC~3$!MBi8hpNBpdy*Pd"
    "A3Ms7u02oR-fk5eLJeEUjv8r&hXjKK!{;Dq=39dfI+@8GK)fAX#(PyGfsYunaNs+ej=-oRk^b#%)OyNR4)z;3#Axx~i^O$x$8q219^BiwmHL?2"
    "%+LfKd#CIbWHM&c33Hp%&JCCF)@-#R@<K)UN;Lf|1DCRe91ir^Fx7iiyR|CmN-%uCMzNWE@h;YW$y(mZFTUO>jXRDhKM;9Hh29lI%=RIodVor8"
    ">q7IV3`r(5wXZZnfoA3ysTjrsu9#v^C%RWCt?%9z)|8a)A~8^7?T&H7psAWRngKw=zuq1wx=1%$LPkDctvpqJ4W$jItZN+P#0hMBSB-4cEI(A}"
    "MW=nTcT$PK6oVC>_81C`U752$m0$85Of;}UCL4t>?j_AGLOV{iYrtuX876CCMW|0c*|T7(K(T=W6X<<E$u#$zz=(5Q+y99V%O6usk%9{*rL+83"
    "a0Q7LI(&ruz)n70!WM+teq-;J@7h{`%iYH5VTej9{s&Mi#X|I=ywQ6M3|U>S`75Pqt0U#WDZ1gs(Ar6qCf^JK$u@6*-$V3;NjVlqb3zDED3ukj"
    "fy1~po>EO&eJ#guvr#F4e~#W3>1Z(^Bn*7Dn%B+HQbzbhL&dA(UU<-y5E=n%)iTV#@a4Y7F)47qmzn~ZiP*rYnjp_MCvd8dco3bA40(^LgXU0B"
    "zjBjpB}P+QOB|y}yoc|f3*~x4<1BH7igt#;?&Y$Zr6lsN(MX0ydW4(+<ym4jGqp?T*Ha>~eu`6?lS@B6MP|_&#5%s;+!qP3XdsYp6fUmEq;oh5"
    "-$zV#*LxybYFz$TlJN7v#T<&c6jEDjAZ*FGVMfi$CPnc5Gf%6p?avl5xz;_1ILvO`a+Y!)Df1jhBxLu|bI6Jt1KMrO7ULLdGQQU6`o9zS=m$?`"
    "rsi)%{CIuX8#1{@Rqzo@W5WoLv5)M6K|Q=bT~RCNvxOI)a%kUqDMW54p@(e2Jb1q^b&(OkgLdo%218KrAf2B8i-V=GSpY<Jnu!eb3kxAx8W+q)"
    "ych@}_#OBJl?y3+LUL?IxK8>}@d#&?P|LT;>pGU2i>@d5Vw@KXKGSx5S|$44eC|-%o{N);bXLqZ+0DJ=NuXh88C(LHbXv?25#W=$_iXIHaTOY^"
    "A@-x=vTp`Np$Bl|8rEvkDdIM%3ckxLv(WC5;C)cHuTe2u-UB3fv3d9*UXqMNPTr%Ivg+o4|79r3=tlhB@^X6Vz+87UZ)T_^uhZv8sD&9=;lQC?"
    "!o@?K8_41j_)c%pz0mU(CgFSsPPmB^6nST2Y0!JOLU(^50<ctq`Vt8tnqW{-9e+`=-qv{4CeGI^;^4`H23EFH7X#_C&sO^cD1CU?{|;C5h~SzY"
    "Wv&=nMlM6r=D#!Hnfs26EiS&*6mJcDfss8|xNrc=YHDrH6~$9~nYrD>>0iAX)j985BP0?D$~;fgzG9v^Q*T$gPsmu+1luBzgfpqZwKN7-;nuGY"
    "+=^#7Xs-jCc9php3OCwT3BzCc<Zs(4t3?itHhjN(&wi=F)YP022p#O?e)iQ{fihNFv!GU<ufPU!fzGz%1K~#-6ehKrzN-`L4vF=h5bXW;bGlI`"
    "|Fs%e7Q9`dEtaC>#m%38n<9T&7YN)5v6XolM>)SK4xrMRBHA&OTM$X3ObaGjt4Eq!0_#ZYf}{>Q8d!>>{)56-Tb$qA<_m{67||(t%#X(P?MQKW"
    "6i7!~6woz0nF6`hxOzUl9-LEru}NGDphC0fjr)=nhS;XUon*c3w4uIKT9M52NqS`?mSCZYwb_DOw`iKcA9tFw)b&r}A?fN<Z#C&a)Nbv}Zt{9~"
    "^d$`pUx~3nV2}&n6bGTgCQxM*hKt}6RDt?SAF8CYTlyPm>P~q8blMH&iw7}RH7~q|Rzh~N-Ipc~6pfSTCy>B{;!LqjKF%`bY&ht2UxY(>Q{SMC"
    "bq<8Uo|h`<7tj(~TO8250~qG8?*vORB0ygz#UbYBFN~7gR#?ODk7Wi_FyaZX`<D8()FlLN2Pm#;4ui;Ej|eYbO2;e>Wwh;}@H&27L$J4f-MY6h"
    "e1-uAn^l^K0lgJ%`iD_yPr<A2F$ce4P;~r-K8XnhbC-?w`L)5+@-qJ^<!Kz}gvXNspE{wpNhIi@%YzB<eVw>KobMFD?FJi2z5<5xYdEH~7}`o)"
    "Zl(PaJA}ajMEl$g-{AB>p`rTaJO3BRlyp8dk3`&PJ}L-_NK$L2;5;FjFqwgS;TCv@ATm!2xeqT}5kV0+n@8>3+{DimBSeFo8|+F@B(U`HZ~wU9"
    "``cz0vv69NLqSh^V>&_RwX%vbo0Q_QYP5qmX{K*`lV#nArgFrCd^Z?iDQN&A!4O1Yeb-8Qbfi(UViD&Z|G97|!EHk$?4=GX0O=SI=%H4{jGKDW"
    "Jc>cT-`9PAuQYG|{sPfc>c0MJJ;Ov;{CSc>NdbkRjbbra*DFD@p@v=><oPyHS=5Ct$wP%^yn_uj-twe*iU)xg#1M{(M@6F9+<x`MZIk3LsADtA"
    ")ZxTkFm2$k0;a_0pt2hC&;W)m%{@pZrZbT!hLo@4ZtGkBA6D5pMiU6L;;~U}n?7}1BH#cQY_C;%Jbg~ANq$3tj{`?e`Hyt7OmEW~H?uxjQ2Cw?"
    "T%|MM9=4crr9n}y&9Oy=w4NN&DMn4(KJ}FhyzuNrw9t*qbN<$>bGKSOA(D@96lpS9L2Oobw%Tb3(psvn;ksX4=n&WaIsZ1-y0P)`!@z*pnro?Q"
    "v3%xP3`*C{9;G5&f2F*_2S4=pH>citQJab+h4u+3P8jc@yUp<6<dB!b*P5P%9<;KijCb10G&7rhYNEubf~<jp%=-f^zb`Bb-oM-KiBeI58zx+E"
    "i5A~goZAZb(juJ;#1pBvUd;6|B3VYg6aNotGwHz4uO%C#(SlC-*qZ6fHY9-6UWZQ%^)dbg4>4I`CRpGt7?d<$4SD4qa7%(ui-{$33?aLQ&-;;E"
    "6)<xta(`#Wc6w!Un)L9n1xbCWFM8!xH{y=xp;=i!O}oV_rWodL&KM(B>=;x@;c8APz9rHWy7IZPG&5WSDenKbs6Vi50MCTU^A)m*5UK5{Q*2h6"
    "-0n)*eK3W!QSDa2?XO!sY>E@SrB*82g3!Jv7~hFKA_>yJgAcqY{3=b!S@Wn>kt;ukW;KC1HX+!lG<CBS6i#r%1fUaU))p9$p@AJ{_hssE%#^Mx"
    "F>0cSI<9x6rLT*>Qhp`{@VwWic}gCybqogtAwi>8L{lvN>Mg{{6_I7wV+|J3HR>XuJ~ThQn}vEEhv-#jC0nZHbdaW~0D^K}3XLH9)ONS4{2WvM"
    "$<-=m(n2mwBDQf4#<3C&n4eEd&=?K1p657+X5ZTrRJKEzxp;eXt3Rdie>(EakDhoxx?5YyaZC<Zs74W|VjuyFvw1Acfzc}d)QnPxCm)q~|GC{>"
    "TSO2x(bCM{$3uqN=V}*WUb!z}Lf4U$jL%W6ajrBaCv8o@z?bQwQ$wxziymX{D=L+dni<WBaHgsqHEP|LAMpVDTxlTCqRfrXmYTJRU~WDm(A|Wz"
    "7kyd~D9gM!0CVf(5gzETkb{dcb6Ec2cLqoD_lwFcvnRt=$q+sho4vK{9=@D7N<l0%LgG~Ftb~FbbZ=+7ZR~W+yZ}P(Z+&GHPGkWm24IL;Oa3Em"
    "tK=SRU)Q4zjE!^hpDuWbI6*CJH?V3i5Ep`?S=7kgmT)}Xn@(r5fL3*BlBrQC)s`WFZ3Wj#J-C60Fhi$iVBt$MC%r%K&mr|L11rmBURx=E(C!j_"
    "k16%?%3A>bK?Izf3KNZ-H=C$g$8q+yhc$y?I2**pQc5q)69v{#%YxxxhLr#WM;GO8v@WcCH9apmJ}MObPOF#S+~qj<vzu?}OmK4p80dmLR`u{%"
    "-%N6gK9IA9ap^@BXQtKfZ>_b^h}x=klLw$nIxq;`k!mnZ=>;C7oFXtSglz>_tE?~NB*ry^q8i1Ngoj+cF-k(OCOYb|c`fC$yE8~Lg3c(~UPX`="
    "pp$-Hl9eiyFdb&9jtWL856l8=$sGNniZR6@*{)|om?!R^$dbs=cSdWVyv+O(W1H<*{>t+a+bf6&S{=PJvZPRHa*FGIo%36u(#Jh|8TDa@^V2%R"
    "l8;lF3@0;uFK`Xe|1qdKvADz`GOylw_H3oUW$S1!&*{x*!NQ!OX~s1g&F%d?Qo75}WVmI66`@2Q{I5V4vWMt2Ii*ZBMO2~z7j6_t(!6<)Mkz@j"
    "QHBo9WQTtZBapW+u*?bQO3$o&S25bjMBc5XI~dAg_aBHBHPPl)gXrM@o?LN<Q|l#2RP`GuUQz7O+@4cPgQ-XT_j&d)_o)gbTAXrq;b5s2Hh|C}"
    "b3`j;UJ->LmnIF6;IG{~vHEeyf>N)Nys3OsiRzjJI3`Berkc5BZ`{g&%G)cWFEYTb>-r6qrDkvmN-Ldj|9g@NtIz?DOu%>Gbp5xALQVv`d>t<3"
    "Hz*8L_VFs9hGOvhnHK9>v7$e+xWyn)cyu81ebDb1b`dv|1GjYEKQmDd5oL1np?ONGl8+jSTi0flGDqF>2mp1RBwvs8`|(Z<1dU*L+HUtwlX9Vq"
    "NGLhcY-VG!9+vPl`G&Ra#JJ3IvOxnzHoT2hYM|cCrD)C7g2vnp!ch$M2MnBhFl{bBJ!cy7&>KI9Un71Z@Ux*_IiWF<o{au3t9-c`qaK%mysDSB"
    "ONEdyV9r|DmyhR*B%lAvi2Tz{dqgkcTR$s#&i?D@e?lPTk0rje>sbCg2+h?8Z&*0W#y;^Ff<Qg4!Md%$+0v+t`41Ah0A?`}U+k-!YCueYQSX!{"
    "C~2hvn}zljVj&vJs`BX32uI2!P05f}{ObVBDcP{NS(#d42wH79=H3(zoQ_$o9%g8AZzV@038e|0&x+?qGngK@^Qj0saWS8b=Et(&5B+@GsC5oo"
    "n_Cr0!zAD)5vBd5LuxuM$rNn84@SxIpayZn7y3ej<wk&yca9i|?mm&Zs|-d8DXRxSse!y|R=Z9c)Spl#Ia#P3ZU!nO|HI9+(zMC#!gCr;34iZD"
    "Scl~6e(A1P&m8UdDeIdY+;-AR5hXWQyfSfswoaJILL*31g($bJ9LMgRhyEvxD(*ctfS$IY`5u$EWbJ`%cG6p<PAUS|^U9pgK0Pqt`pBRRlsp_@"
    "^nj5sxFXiZTVff2j2bS!F!@IzHlnNOdq;Dvs%U+p`Ho{tU~|H<KIXV1fj{}}b=l)DOvI@&fAMQy1Zdo8U#;(43$|ruD)td5V3k`xiWm>}cbKPw"
    "r1F%*A!l4UcGT5f8mHMVXD{A}eu*98eXM`o{Rv{R5WMZ>ssTXzZF0ZFqh!kDTRw<2&WR|B`*z$_>H9e8sp6byMsO$RpNuSxktZ{%wmZ+JmK}kd"
    "((K&kcODTJmy80nh{AQ)Z{e45<qdiW4<f9Sp4DF0a=nD(;~X<#&R&aSQy8%F!|b%6MXUlup&rk|%5xGPp}rSb032tu3B@it8^K&=X#m6sW%NE7"
    "jeVM{oWh>Y@xo%v+_8s)EN{Lj!YDu2@9C)l2Ru|h_|5AOVPF=>GA0ZQZQf{{=%-=Vf1QJawV;_hlp+0LSX}jnff}a)G$hqwT#DXg1T3l`7Di=i"
    "IG><puPs!;yPPgZ$g6ln+`((>WI0GTDFDWcT2weSZTRqs*h<;5n%W*3V<4nr-h&FgZ#~OrL^n0$GqD^Syyi3a&nFBYI9p*x;n%5%)4XhrxBh=f"
    "93C}JZaFSV*Gn(|4sZ;VJa&c&rw2rhEk(Xr>X7zS^{t!6e^GPCnXg3@T+(<4^DGB%9#l2_k;0mJx(T4pwN}o{A{Q{mIRs2K9ZK(Z5hJy!rjZ3~"
    "hI6@9+7k4r0|PpWZN-kZzW-OR98s|IOcZb4%PzH3CUk+9=Z*Lk3N-kjSw@E;>~#)!q?mz2Kh5O+6(+@iG_)0S4L7LTG+uISbOvWBfuqnHfwMr3"
    "B}u+3aSM$VrpEs}QQ_NFH;aDmuKzNPl?mJW!WQ9^-P5TMK-s+UuiU+$UD%a<HB6*!@75%<3Z^(O5acQJA;o?52f@6AT@_9q^FXuCIG6h@#T$v6"
    "s-IGOxB-Fx%qC-@ALTwdt{xcb&k`c1MW(XAAfK?4&1!7{SM%e8GHtdZBLVcatcjbhv5vEnBl{*0dA^yluIgmeVtESpoJG5+N+SaZx==GN%JYsc"
    "yq#`Ll`q0JQI7c>FOrD-EAnd#VDGuC?JQCE14;}<^tM5X;!N5M@b}1%N_ms7h`7msDvS`5T$28)u*$1gc*uov9QX>c*#_DyV5sWPBcKd$W=`;x"
    ")y4d#jGNPy_zitP+`X<IGNZtOGUgJ7c|9&@1dLYz9m|0B`;vTvSWFabvCKTP^I=#zB5w-~pN>PHv=9=^Pet*S>}fF=z_^<dT!D`sMXr4AaPQfo"
    "s!w9C4x>9Ur3*rl38_tg&4>+u5du?18@itUamwFxH?~K@#QO}I#Bq?SvkjHawYH*>?JCA4%_48)KF~s~pw`HhUE6F59v%bMF;!NKjHOK3d4|EF"
    "K*|c&jwt?U?oXIJ&InC+{?QYrB+wFsw@p8f>bCI7P`wFI)QO`&fOgDXWq_w$6se_S06N3me(>CRojYJ6s;(eouY4FA*OmM40YsVfvN9dq0nIl}"
    "lxaZH{s!+*!v&T`q>0-2WVfKC<gqc;lZ|MKLX-8mkt86ky{4iKc-LXklerjUIo97N-v@)`*|Rb_xcI#+FuT&hAm&?=3_HsAvj&)AG2l#jpx`Nv"
    "_%fG80nM=@OZrvezHMOk4DIczikYcX<t%J!c9s!cdUgQ1+S~zjl*I?76y^pZL;7>I{8%F>W=dw``QCIeDeK<*XooU1O_ME4^)HbUJ5I#w_e^kV"
    "PTMi12m~>kayS`Cil0;>_1-Cu*sBd?3srlXcbOiRkg@V%i|7B0qu=sDSxIPzpa9cQKl##AvlN<*DdaOIXvCFlFWUeyC+nz-#65^qV2I0LaocKr"
    "h<$zTf^mK}`7`Tv>wQ%^&Q(_#JC4z?y($pDQm<oe_<#8;%Ig?$32Bp42MF=tMFF&r+=E?1duK65i}=l{Qxz4GAcCpQ+hx10_r9_aRP;d5P=i5J"
    "yh7U^*Jy(w*Cul3U>sY~sGPOS%_i7rS=D|dyV^*{k;gYBpLoN1JAmP)AE&|l#!p%pQinYlfU0t|&4Gn*4LV9dt`u)2Z>!+o6A94}2T$wYUy<KN"
    "-V@#9_3bTN+hRq@tHa5Ej}#ik>%@hFkOhvmW-O~}@ccUV=M>M0gBBU*RDgjGrS;34#mvD__iolepGWH@W^((A3j<4-$D8Z0!&pK@S!Yqv8MxUR"
    "bV!elUhF7TTct^Th8I@c*cu#N+jVL&kCXP{TZsaUJYJwP`K+w{j!5q#J6ot<;n2$nz`Q<$aRe0tn7uQ~Ya!0;23m;(ZKmElp5SdfGB+i%i9>3<"
    "7!5GL2Nzaoe$FM{BePz)aJ%Csuj?rEWX!v3h=*egqLb%d89{N)=}<5#mDLKY09l|;FAtMk=zbB=kYlDYE(`dOJI;^hPZovm9?5X+U;?&0tMb?U"
    "`xb)C!`oo(gI!Sh^zHC`BRj17(?<rBi}0%gO_2=mjU&@IFu%lJga^(6NzFEPNT4Pkqkf|qiTBqHA=Utn?GsTtOGrw-Yzs1u7r0bp<QmJKnMiHX"
    "FR^b0;I-%I%9+qibkvtS+VU{dBmIhKyrKc5+AM)ZbdJ6*yT`KuGI>a<`^dn5>CwqFD!~ELR>a_K3+t_CrV+Na$M=P0`vPCew|@<+;@jnTOqrZ~"
    "r#{ZSNNr-Sx5K)CSwlNZWfAEG)9Fm}Po7yXE;feu75txbo_Uocr?TEW{1}2f4w<6h@%DX6=gkVl$@@K)o~(XD-V+#f3*t#87XV5Y#+Jci`@HVa"
    ")d<?tuzD|P^HxnTvWMj`yC|?P#EdE9JHgcdAI->Wj#}L@Z=cEoqX$GrVM4xDCdO+zZ$2*T`v}F^%TpvolW|FgIpOTW<l38A_^R-WG8ph<Nrs(w"
    "@FzQ$5MvX)1VOe->?STzMc<%{zVBV=uf0gjh|P`U_pSJVlS%oK^XG-QK1jAp$FWwJ-(R?)mc@r>0Mqv1hzJysRDq#vh}{p4toOZTeXpsKIlZy6"
    "V$FV8<kC(=_tmk`HrSnO*OmC7R~von9>$KP=YfLM7lfB;9={P5f!a{`VIiaEy<I0cdNP2;wL^w@N$9o_(hygTl>|i6qpSw%QZYYZy|$SPlz5bJ"
    "d&flYGY=)yFPM)tinKs1aJXwxwc7o0V^miM6`eJFGy;!Mt${kS#$WLwhOBZh$yecMs8^SV5I|F5M7zM52P`-7b6qJE{D6Ykq7%*r?Wqs32mc{7"
    "pXemW^^rFc{Cz^VQ)OG3N4okgcZUu*rO~W}UFfy^2YyTlA$W+i-%uq!{!6)v?nDik@1pHLXr$r+^_5rCLzW~K7jwiMJpiG!p%E1^Ke#(Iv!_Wl"
    "@U^FmhagviMQq>BNkvU!0eI336@;|uyJyi_PqwIHDe!>UQ)#0o<m!+gv`SR25OR-dU$4Vm){EYZCWU2?_R|=YBYj;cv>j9&%V624{1~t$zMEa0"
    "8gZt;TAyaVm0=>E3A-DTiY0~%I4^9O7O_1!ll$aj@{NI_hpvFE$Oz3waJ;5sMbju=nJB;1Dyra5E7)1#mWjM~`9tq-Hf<|=L(L|lV3QO@8iV3a"
    "p{3H3;p!U)FChint0+YR6lrdKCK0&ca)h*5N>9ch6kplue)naT*w9d~0&DprliF%epv98Z#!2>_cIw|Kd4VV&`hyTgB6W-AP#~G&JzdmZ0yM2_"
    "_rty{M}&6^I46_Y-sWBjSqZS0$tilfeRoav(xf%)rOEqc<>spA<j-_Iw%Y!->je}Tq%=*6wH}4b>zXdv2*tds1a`fR7JPH`kwWcFXm)Rf7&lf="
    "C^lpt$27d$xtJ_JrW8rTmJ$bDmgD=X=&aJksLsUF)<sc5eKkilg-*3yb)fisJ`i3k?kMEOUr}=`=llNz3fCxt;o-t)?6xH;&LP^PbJb1K5s1VM"
    "!n?2;b6R-{%Vs^WD|7Y9tXiRKf7ew=2(Yq%li#AFgrQS}=62aUgj2tDdhwgvzkU2UrWjzy>;{7tK|i$V#NbEY_{#0>5G})^e9g*Wi%VMbwC;R("
    "c^?t1v1<pf1yNPD7%fp-Oxf`f61mj08xK6q8RdVMNF-VUrJ~7*^j3**ALdY@5;PIF7k@`FjeXXeVXw_0vd|Uczk9Drfm~q-Yb!mJZHd=DIiNUy"
    "$Vdg0F?tKH!Fr71aj$DeAKcuTw{pb0(<07#&z6$KV7N=gWlxsZZGlWzEY4usKe0u<+|;1WI~XGiS*-dZ%QSRAMke=vsM*QfNNU_m{a@46Yy63{"
    "TF$)m-JEp<wNHE`c{&J<J+xKA^EXa?$oyvTDZ}^m{HMj?^Z0j~jThTQS`>+XlUQ(gv>S3Vs3I=rERCHUIeqwTQ~nEi{)e+}We$J-5wogalfGwc"
    "p05kSFO-|r8`S#X0ZYyMFlW~~KpPp6-$_6v%JEG{T`jlAo%_Azk}DLSX%<x3L6Ab&>4df{PuQkWw9}(DIts;>&F{E-8&?7`!~(~Q=2Z*H>7_$N"
    "#Xihp2V3WTfAJaD6>3Rb*8mQs&pGD{aM%6tBKWzF6#PzTGSK&_13!%JnId=HreJ%fqi$R$*w}7uuw)1ZWb}mfvfC6LI=D*rn9DT@xM)UD=>7^<"
    "{^@eh*(y)WtuEAK=^o;2zpvjogCk+XCCH=%>;AmuMN7bSS<jQfx^noX-%!ccQjQd}K6wHE!H72iY)T3t0q{;_utHWFnbq80z%toFZ3#>MG)ZS6"
    "3Q4<VvB7p{4?PJ3sgv_YNuy=$T8^C_T^Q6Wn)v@~Wr5BknHeqe7(;o>O<-k>uS7TGc<`Z;-2bJ7bzc%6u@PYanO<<=eQ{#hXpScW^oqC`5!kH|"
    "A$;s`ZNmx_-LT#i2C3LznUaz+IEy!eueWM{kb~im(2`NZ$U|5J8>&SFCL#<f9&1~UD6qG;0*AvIOQNUJbnODlS2=`&#^9df5{&<L1Q#AI_%rR|"
    "JV86d1Y0^t<J)LTt)~(qTlzzOUe&`D*^boKL>dcZa2gO7g-6U*2W}ts0l)s_JL$TGcKqu7GGArL9LFc=Pl7=FT|Or6UKWDppd>_m<ghr|Q;t+}"
    "j>hT2M~^0I#<P5tq!O0K<S30#4$;CzLNZa>*TG>maZzo$#<ZN*;PDj42Lu7xl=Nq>1bq}HutAU334=O&`UG*Ay*{M~Z~76d^t9xA9uobX-cIWC"
    "_c?qQm%<Dg>+V3H$dq>lSQ(3e>lR}WP<JKD_1~=h)2}FoGh^W>Z-+EzraZu{z~uL!8y+(QTGANK4Aj$EA(nqA84iFp3!Uj}7Kl2Aj1$@VgDy?k"
    ")t$K59P43+bH=PTeD_=iW9>~D`heAz?bDk`dxb^+6;<{5MhF2(Q$D(p^T;q!8e-_ZDshDWE`5fB`iHyx|D%ymY8~l?<lbk3o3dZVP`6*%s&>fN"
    "&(TAOnlAe5`<Ny^Vm=j+j{OJ60UEL69sy@$S=q<aAXl~8OXs32r<;UALBPQ!ap4WsYJ7&OkUyn{(c@2)-mc7!SCPcV1YtN>Zye)BG>{_09$OTR"
    "J1Yfu$h6K+!REkMTZKwIyWU_)k+wFBrub@HYoLDbaY6iUU@cYV5@b~H0d3QSlIv8vycZByXu(7s49Yx;V-L?ltK1YoRw8gYQ1%Ii55}(0n0u`f"
    "*2fhkz>q)Q#i2mwZ>U`KX3Ez7j~F5cg-Qd1N^OIpJWS;aG`jz%RVM7%Ex$+KZ4iGZqpV1N_+;$)VI&}7CDTVUEwR5Ms3|eX0i}}R_Eq%QXi;P3"
    "FQt#%ZwGK#&E;HfE%BD$?#%QacQAiJU91T-$ok#X3R@4h?TnRYzBKPAIeGCm3tFIvas-MF-0z0%kG&j<{{uH#>Sx~BGdO2OiIQ)n?NK9iKFkzm"
    "fnjrqu=BwS&t&X(dk>>#M(99jz6z>GH~1O1!rv=FdYODBP6Q|Ab($jkyMV%gVh4R9WL!~=m4xIwo$!J5ZPX?=b=J!`x<wu;GS>N6u`8E08muAN"
    "5cUXqgT!r5NG3eJ=ET1q^<%J4OmXsue9Sy^97*HDsTb8QpSwJ~($$rOso>H@hZ4iq=!rAfXU6W`NLQ<4f9tj<EBOTf9Fe0jo9R|`4jFg^I#`um"
    "Nr3t*fnh9!Ap{pBkQ4ytP>XtV6fV~_g(B|AiPC!ctP+pec=j9C>J)@P+lU{C@iq&aPiVoNZ<lsF079XeFb(r(K1PZ(+vN0PTs=#3pW#^$SlM|?"
    "=x@h=YqEj7$+?vvH8@Gd;u*<aGd0nuO;t{((w3iY8#H^r7GDAAI>}byo1I|(Q@V5BBre5(_^MhxQ&;HF&{^}wg#gA3ZZ;A-seT=v%6`P(;5gvA"
    "4&jkd*?ai{KJ_J@W<2^^SwK8f&~#jzzxsZL?2l>`Hi$+QXz@#nq)*QAp~j{dDLmT{azxKmQa#g4PbZ7h#Sv-mYyY*JoN8Ja(?!QeNi#QV?u~2B"
    "n5urTJ<MxYP8GJ}%Y48KB+y6?XaE05#x1bm%xslmQ(le{rkxda4lKC&Ab>_;V_54R@r}g{`EuwPFU5l2$8U5HbATyDhquIDqf#vvM3JE7U^6Al"
    "1F+AOI94apqc?t5ZSCn9HUbO_VnmV0wDr}-NUYAF^nJp{KVdlwjs?%ENO<4WJ3fhEQ%Lrv8(Zt|S$M^_jQ}fOgJ(}|PJh!DM=U>h20W;>U8e+?"
    "hNB-cx&LM4OP>b+NnIhcv1y4Uz~At__tf~Yo7vpo-PJZHgJD#IypWFrOA1so@h+n#1SBj&*PLbPIu7+Fk%Rf_TOR~lNK^d$OAstRjb^lA(6Z1J"
    "?!6c_NELM4P>wpy=NSz+c6i<Ix(3$bQumBhEfwxOZAK$-R4#@9j<dFUOH`(kSAD!3ZX_nx#5n6xC2<8ua)}EVSiP5sBycoH&NZW4R@0hWxm*ul"
    "F?KI$mzMwW+F7q|Af<E9Z<Rn12<G1*>$#a7;z2J5o$m^(HIjgI=(B({BvG8ckoE|cq_aEBK3hIlW_qED`|BvdT>)q{{gId7L{XY@%r4Z9s4aS7"
    "V0XBj;{LjTnmoWNp*RmSs9X!o;O&gx8tCfc2F=Le9bWRtu5kMNc-h*<JM(}&H14cr0|D-O$h;mc+{)-)^(v~uO8~isn}~#U+^?ynBQo3zGs#pS"
    "k(&EGQiywjhbJSY8a9{Ypvq*4QCN65umgaL8kIP;D8L_Pgv5AKtBYsoH%aE&UlvevuBHToZeG+W;k8@F27{xYG!(#pp(x^(AVI6_Eb-uVxFg>9"
    "|2D<ahg!wue%`mzB%gzjXJQ6Jb&$t7=+Ak-4zMR$%CNDI4fPL~zEL!fGgFQZF0^h1ctATh=RI{II+vAN$2`y*g91q~J0PUxeskU&aW3&4>ZOr`"
    "xOcl|9eBT~i*^6AHRqy)F8<^Tf3H5LH_13M1%)dC44aH8npYzS-p$2=-!x*WoyKvG8-t&0R*Eg0d-kB4g=^e&x6HA4>{{U@Ik?Mxq2ec(S>x<O"
    "Vy=<fqpM<8I-e<|TO(WWheX#uG=bSrM63?mhF4}G;z{$~QKv!#KlDL&-4dp=a}Ys*wq4pPPu1ED?D<*y3HbMK?R`#f0QJq@7M3~_mZIh~Wwy^Y"
    "CVK*-JLO{m<f@OG)M7j3w=Qy~0lB-*NeHT2oIk1n>!-<IsL{%%MPbv`LN|=ao<IMbOP<`ac=ovi@ua4|gJb{sm#W#Fkd}v;qohqkmu#Azz=M)!"
    "n{u;Yp-g|!NoDmPF9R$?X|uvf9YL~5NrNJTtr1R)pWfhZM{Ah{16VBd$#J>66rHsBe4Hzb08F(J`@J&d|9OaprW`lId%vKR$e<}m+7DESWk@Ic"
    "9PO*CgM=BVqhA`)D66lFvjJa`Omy^!%DS&g(-s~of=^dm9~4s5MS`&v=t<V+)iv9MrCMA}nW5G9j|m}jVIbi4PhvHhjGH#hAS(jorRI;ZR>+$>"
    "t#i5-P3lxs=Yn{N;{OjmVwO((8c8gGYP7Ue#Rl?F*D&P~+y?O77nnN~XFqecQ}>!E`+IaH#7M5ubBi+=AR3L-ctH%Y*zmt%ay!}lch=bP*k)#~"
    "PV*T<r{j72-uS%sIO}Y78jW*?hxv`ZERCH1OwJO-;^eDAJ7xo{9{^&A5hcY!6@s>rKdct%NcZ<9!#()LdB<Y~7sv4H1g4tkkF>Aio3>Dt8@P77"
    "43hI|naI(Axa)*kMl!yv&&WLAj&$rXFbDa>Id9Tt6opU8auOP^?+HQ4vWDcZ%AnN!Zbs%9r5*QqEi_o`QV4^U$*fMU6|YPD#4Ab&a0kX*Wb}z="
    "IiIxI+WA0(1~A2Zl@=aFrR~Y=S))0inn=q+sA3Y6GD7)fz|PSTP-Ifz0%cL4#+s%?^Qz{b;UH#EmLvr^wdi<2-b(m2u5votn=?{hX&@xq7V`#Q"
    "29!;@^Ud)-l%8XTHznzU&i1_|yWw2Qg9?@WC0jZf7`M1?`oP=ANhL8jqu)_3ZK^83P;1Ec;9?SYm`6Ut?D#5U%g#ZERZ!)2;4Tcu*DWM_NCg{*"
    "b!^&a-OdqoCu+VdQEVh)=ur<`bA^?`z&rIRoAl$s`3k~sV_K@*^wa1)$K_BGAA2uN;M-$$p6dZcl5ZD;#=dJX+f1hAP5-0#F(j6^8l`vTQ7_OQ"
    "kZA72&SQj@lt4=DIDGXPKgIpy34v^lnmU2<4ano)pxV&+TUrChcS_O^_08fleUAV=c?F>l;CRyV_<KNrld{y%VY*?aDu|=*U#to_rLtuy+3ecD"
    "0HFS`s%o6oOoL?jAYe{;<yiP-^UFO&jtC`=y}n1^Qa#b-`4s7-07OH1ee5`pC39~=i?$omMH%!0oQg-HIhceFyj5nmLw*Pk-Q-by+OUN45crNN"
    "-MzSaes?>zgemj&aS$aK+-1b@;SwP?;%IgjQlDObf%ejXk9aR{Z@*@Fj|Aecjp6-P*>f{}R%tEQnT}mx8&>3AbC1!6eE|y1+5d*apCMlfUN~WS"
    "BJ5j@a59S@;8#588{uy82%P^FSC|KkX-I=xY=!wIAa%3Q%?l%1k_x-mw?%wz;@a;*02R2YREk@{g|1z*n~(b}DX0&{+@bv98?j+d&JKBPK}Vi6"
    "9;uXwh-89>BNFTT=!7&(Qghdw`RzBwo8-`2C|JJ@S(v2C)A9k^f&asNISn^;ZCwCbW9-`F?O~T?s5B||hyO)}tfw_lV3b*LBaB0|Dm^si1}gO+"
    "IqUZ_#66imrw|-njPj@sC57vRz8JzI=?SiqtKo(BO?wV#g-3a{#iP7yM<l!^Ia>Z(z=Z{{|4=niZ(TbxYGsUqwdP2%BwY{#xik|k&i#|!k>^r*"
    "-`a)JZ)NmyEu>9!@SDb!s}`Fg_SbII*q#+LpB6(5+iTQ6X5i<YT(94L8oUj&J*42XCyqrvPx~YrL|6k>$PkYRN{QubKR|X=$K;{0MB5$X_4nN`"
    "z+=N8>?7#@ZM<9S_w}cw_2YJ6u{3Wiu?Um|;IBRDQ6Coe{IzhNP~4irzSTSLTu-0+)oyAivbDT<!Mv+R@$>Ohf-g$SR&@Z}i|XfCx?f)vI7o+p"
    "dB{rU1|UJwo40cijjX))*HrogjC4Kv71vv2A{9}oT?kPb;xpeo3$Wo;X_5{80!^^@y2vfsnQ$LEPiD~n088+xtYxT^nf1EI4A9$@cUBVJ%ThD5"
    "ACGS{g3!Vxh<{Fc9u}|9YC@2nomWTTb}$2E$r^A~+Fic`F=OnzI7{w2*}@lIae*7613527osLtuxw^QcUj9~zN`2YdATe?f%QNSgn;#5%{}wU^"
    "0>9&@??vX$j$T^B9H5T=pC6$HHJ(h-;nvQua>^^2@%C--V4z4D=&f5M)qs3$C8dBVE_r;gCd9Zsi94<8Nw1<dQ{ic>6f(3n2K%*qlzAp(AOaPo"
    "vC60Hk1cQq!ab<DxYTL#t>%pxYfhMNjwdp<8ykYB(G#Vu{xMALelt~0ecdP*rh)%_ATCoUrcq|yZ!2T3*LTbjb>vPehUhLG5_K2Z!z=|XZ@@4!"
    "@;AZzLR%xj1;tH*1mZ@jv3eY?mTn6IYw%q&17y`<H#}{KE#?8jYEr!{-|x}36(UB+qm2{k-1CtqJSaZ<+cq_TG107VQhqf@wM-r92DrNo?sH$e"
    "seqO&TXi>rED>0ha4V2vbyoELcrO|Lu094T&cx~R1O$gs`A9Cpyq0|~6Uvg6G4ET6AnX5<AanX;IcE4(LAarDmv_Tedx668f!oy<bz`r53P4-E"
    "py&}@M0c617aYn3#ozWwjw}kXjeh-)_2#3?h7WVHD}LD881fhOlKns!qI*UZNszq$jNywXxZu9)*8OQhNw6bC8B&T9sssFh3OX_t7U<Hn%{MkX"
    "Hdw$NF%Uj4H4@L|Rjaxj&qc?Y#j>>~ltl3QVbZyCPYV`%!TX~c9F|gunm7X@t4vFU;l+$4!FiCNu@<M-YB>&4hp|w^q2)p-OSArTisgLo>h*oE"
    "zG6inhj_Irz?B0#`d=?u#~TYm*5A?~QE;H0?HhxsI!;_lGi44PV|87<>@zijc}1-e+Gc;+hZ01Cnf$1*6Qbb7{PPv(Xl;v*oW@bHO6p;4t3K9O"
    "dUyi>uQ-=WdAc>I2|8(b`e@_|<<r>iG31IHE5i6hGf$IHFSA!{@hxFSxS;3m(HPw3b0ZC+LoiBg)ATIrbDf?t$r3Vqeu2}yM33$)egFrL&$9bq"
    "Q9xE83<-kAR4yAegf3DIySu!xY?kdcH-OwC7tCTE$7^U3g$E#v=m5LAbhU$d?J|`n7bvvkjbCIN<)#LZj_>o$+f0gK*zix{bWn~_>l~uCsS)lT"
    "c7^yu-h`1lrm73zqg~2pH=C`hq|1T`JHp693-f1XnT^=gk7<G(xuq4qP@fe`p*u^n#-@^Fyt{p9E1G^0QZovQYDYdzhgvYl01N2$HlSTAQB?pq"
    "(0AlkP@XYB*!UeSG}X7)40mA-jW97`Vq>x>)h>m$t8F&y)Gr~`pX{_3oa~=xs_q>BmUZAl4*@pYhOcylXdSuf@@i$-sk0RgQtO3VLq;2F|6H#6"
    "nh}<^#0sKh<1h5#N{g`}<KW=#`h?$Uujq<RyO|6)gkt`LkHceH?RrSq!cKodAz+n#q7A3gTB+jP?J(DuAaf*riHtfYeV$=~&2>f1Q;j<+R+Y%t"
    "hxLeXh`Y)vPc7G;7N5oFBwl&uDo}>1Y&0p-n{zVVgkb?7q|F;?k45gPAp%bg!~@5g7!o*u`&F7uQVg#AaaOJ<ck~(NKH|P}621ROE+GO?=}_;U"
    "7`^`hotp$J@;@*6SEcIE6hKE(Xy-m=VpEo;{r|Zr4($KU=Kf~O$*&3=QqGJ``WmPhO+Ix9*=uV)C@0zAA^<(K(7>h=Dkarbf=X;f3JR94@lHS6"
    "I-*5Wb@7Mp9uQY&mdx5bO=KNdH6P#Z_zt$$^e0mpk7^$%t1)P?N9t{r!K-$CUD|CC49~`Bv=PFR9rHxFof#ABfVg{hF4W_-$38>{;pOo-j(4;!"
    "FzkqHhj1zW7B~S`_U`4tW9lWtiWEy-^^(Saw|~-6`~<lo|Lm@;J5rPMUv+$G60~od-|&~60b<kBbb<%(@@1h426mdZ>Vx9^Q(lpW*2V%1e13Va"
    "Q}x(9Iya0jPi>LVuywaDRb#Jd{-=4iK%U^<*bNqdZ|UdorZb1Q@7;r_vqZDE>5As%VRNoj1I2!*JO&ErkOC{>3tYbV2{cx`=vN2gD%)MptCoC8"
    "JzlXFxEL|HtNC>*EFxx<Y#bZo0>k$KcJ7iZMGb`g^3>g_=v9d09<rY^!f+G|oy3jogSQ-QZe;fFs1g`^GOzE4|F?J*3C;~ypeM>5cc8?%5i75s"
    "D#)BDat%c^*A&`$odWYwAg`=0-QLc`NlkZNzqe=p6Rq$S2a%+E;SP73ia5eB!6bjX%bn)@fW1@yBS2=(*u2391&{^SZ#rlGg9q#F$GSGKwvOQp"
    "x1Ws147({x-ntv&Zu{N(R|aU7iAtiJdIr}~EA4IsAYno9`8LWPs4zlqR)`M~V~d)8hk#R)YZ!RpPH^X9+`Yf!c~tNVO3{w|>KfJ`EI7Z^b1kZc"
    "xOku`xb7TtF{@@sg?T61c<_Cq=JKFx%wv+Q00qk&+z+$t4(7CN{*Ok);z?B~V@hQD4JvHJ$S$u&gvXQRfaWa4SQM)5x!a)$O<zUrs}4)&w@kwa"
    "|DC0qe31xu|16jOT?FOx;7l_l);DEEZpj>uH-MIHHmfbsx2kqhN-T{7PT)=ve9=9@HC8gD9sn|s8UQbk?tKGDq__CsSw%dc>S)h;s25Qni@ED_"
    "8CvZlq<V{)3&|fMFt9e#jjaP%ET?*Zb#!^K3^d;@ABhCx&S6kB;FO+pB*~I78OG1@6jo=^_KnxHxCmQCLU9^0^sJ~_-WrVIidLPH<3QljSw=9H"
    "F|x4DwNbuxn`fdhKW)V(@W3{!_&`08!weo2<Q!+%sanAuS4eB(rn8tqU}W*K9dlDzy`jb|OqX6``+K~Y7eNN5>E{_oknC@R=w54xt88elAlTcC"
    "#z)W#ge*l)WG*b^hGG#={__PL{9KIvvUKwum^fhi%>$3__vqW%1YW|IEutf4k`NIku1sa|XiURI9r=U$HtLfun(uPBCPq`Q&s+c5cTKo4IOv}B"
    "Ysh1cohRaNs<yC)Z~lP$z1Qf?sbX(GqFFeCLhLoe^yaq7Bs7m#X5lP5SyR4_D3}WYK-|_WG!+k9Q;;Z~C(XNLn4RZED&w)Mib!d<HnV6VnKbXY"
    "Xjt^`q8}KFv@YBb=47D4wA&5zhK2q~_q!|~8724}PZqHo#4tQSWM~~(Q#kuIlMl9Wt57+#vi2z0lv7p7Z{`jOdADf!I<UCJr5a~eov5M|#x~X="
    "#LLt7O}oO}td#q~P}~K>$P$f-%_CP5Q(Ry)a>QSjX53SgZ4+4%R91uxY(5Fy(3iiV;af%a_xhT_1Ut6E!IH>C<3M81!$yv+1F%m<B1v%^BJ94g"
    "s*s~|tq7?msx8y#GZAXO<cmP<xQ{CftILCh%WLxTReXN$tKHSXYrV|TgM_98a9)rm=Jnw{a$P}7D4#hGv>5-)5||R@$G_UdkaIm{tlR}9O8ug="
    "0n#a_s{+6FNbI!Y5@+0(u~k6J`BxDa9-2D(_h#>)XB9x}tdObMx6K=%+p^&`+T_REI<$mN{_V8}p_vixrxBqAXmgNxOfjwj;=a(}VXT}5RV7mI"
    "-GjG-yKS)|vigg3D)FGlGVP!Aa&0AEURCIc#3;VJ*tiv3W0VLtBTIukt0Xh4w)SP*SDXI_X?x3)!D?by+G--KH?g9-Z3c=bxLQ0JboxuNj^%>M"
    "FxY9eQS)0Ia7xTx=h7WgDdk_rNEFj6CL`gs)yY9&#jm(Tz+bb>!)#@<q0({gmY*|OZg{8J(@!P(Yz{yNW_qQ@2MoP80+9>hUZ8&sBRO#<Og418"
    "aIQ_1XVMA<S+a}}^${v-E^?Mx>oEsd?9Ssn4z%qzdzHckC8{~5qrei$2dy>1(PpdHBhKx~0|AD}O7Cc%$YUjvE6z}~;)gX!qXwvnj)B~Sj=JqF"
    "SMLc{JuwVTCl~H5itGnk(MIb&c5;z@6F!n_(ZC?}8u3+XEdN6o0-9I&i<P<afx7QF?oaO>L+;Ab4L-At%FM&()WVq;wA(>L{FYwTZ28yHi82r+"
    "tLi#GD*yy*H3|nh1!Fd^)z4jd3%*#sRy2W1k4gvA7OS>6Bcxy}4!TaQmPmAX&%6~kY5?Jb`)<`MCf51Ur_bwC+I>N&eW4>G;zb>xwj+mOA9HOP"
    "AYdeWWxD=Lh>{zzG8O7DH<E+CGr(HrysPPd*M0$V1q#}wL$s=7sNQ-rIF#lMS|?gr1iGNc^nZfNn5_dQ=8aWMv2R&&VoQO^91nO=?SS@Ij0}zi"
    "8<N$K0X>Z)xQ8C2x&n9#K8q~TO5YFqXC5wPptlc6)dRx5wTx0In!?~@(1hUe!?)M1d<mg=8}zV?NM<o9kCFwc!6z6-slnQbj}=T&G|O_?Q#DHY"
    ")sW9Z6`i{Z(xV<&QVDL$v)X;&mf@e4@9k@}Fle&wR1`IvJKgF<NnUBFO@<juubcwt;QjCOXy6Ldq;d|k0=)k{Y~?efip=lCWMh*8B_SJ3q*J4K"
    "spobF{7<WSYZ?*Jb>g{AQ~;q%BtK`d(+JV70CC$3oPKTq6+J!Gh#SZ{qI5u9!>lAdXm&F7zq95Hhj+LE3Aj8kE%`=TQY1)WIQ`4%VafkX#ws$O"
    "1!=km5Ty$L;%|*Zkjrs9*@ihNK6nxp<9Jsqw-5<2FydoiK31E9>t-!-O%AmNWt#CwB$`J;S_XRP){QiH{GL&4nmQp6eC*C`Ed<58?^L$%7C>jM"
    "@CwH6<52MBZv&~|8jv@(FIH;<&1Rznh92(nXo#JZ6IJq3*(8wuw?vkgR#rRpu%RB{#fwmQKnnE}K)28ON%Q8&S7Vj-A-BnO?MvwSTC<2EWNjc`"
    "Qn}}bqIEPGbV0M-jMmKZJ+NyR<D|SzVm}2qUA0@dVN0lMk{%BBz9_Hr-#d5_giQ8Cj;`s-#}?}NnD_ObOv{?b=UzU*A-#d@PUg=;cq{0@j|3?n"
    "YFTIBVqus>*+_nI$I8VpEyuULkFF$Ux#?c2afX5}Ql@f%!@~CIYnzA*%EE)3DbXY4kXNjvfwMPlvLznm0Q^%sIj}%ZUKmiO+#7O4=IO;{7%jl?"
    "nemPLAg;M~9lI`8tw&FFS>15zTAH$5_mSAh<YyvkW`O^mgm&!(h#PPP*y5&4uGvNXOIlZ=SFllk({a09Vuv7UHMS+%d7{0>uRs4zSt8qZCqq^U"
    "yU2Am4$mGBac~eac5h;qx^n=`*Qd{=lWaO!N#@gZZNG6&ECiScz}GhZ$8W{4g4T91MC`?{GzoJ@rOy{VRB9Z!#(dQh4oF;S@W!VX*H@$LJNGRd"
    "8%_sW7s!GdaaSBonzHAQP8|YyX*W|^R(Az4i1f%Z9R!==fQp9w8fO%M;vlM4A3oI3fp#lCVnsHO13A+VFUk??3zOZu*Q=ZTXh5h)K@>_E@)kDb"
    "K90c8?JTBz(M1&Jr^v>kG0J`2Pflid0SVRu33ncv^l`{L!zlwip#p#3%*N2`h=ZKZ36Rm|31ZI052CZXxc~WtHDze_8dRU&?ok66HILlQn@yD("
    "{^SD7dDYYu*r33?^nS8RReinNR+86?*qkW5bc2;VF+mMN3N~j=<XD*j_Cirq6&Esd-@YCk4jlkV`?58y{o*Fk&-uRfh6Mphgbpn`0qk$f)|!;9"
    "8Oe;-^mU9iK5u~vUrC~OM_smzOzNstV^h4QSq|@ie|UHNSOoY^Db~ZeoyqeMcY&EfYvIDNiHIc%@|w$)H?9#LZ5dL>sI@DTLBws~Fi5>So5w6X"
    "JUB2&vJy3$e-@e&6U8MpNgm$4GAmWlB3*cFEkC-e0Y%DQ?qL_fVmn1BaBG2J`e*c3xxJ+Nxx5t!?q&)`1JBFd+Kym28)fBHJ1~E9u34rEL918#"
    "ePj~lJl{tgt6mIPHl6ks?w$~k{wxsqZ%qA*O_}RQScMu4gdQgI1s+0mwC?N==38L^O>PPE5X-d=V@NLnIB0px?+RocMJo6kq&9_Q+ktNaJvJtG"
    "DvhPv@_dBC{$8g8YSZ?YQ_*1e${T;}qm^f#mguOW%3<Fq!jZN%0RW{<o}t^nH>DZ&JyQXTyL1>I!%)l3G84g=z}CysT~-w4L8d&!yT<ZC9W-5n"
    "rP28^g=U)bUDOzzOv@~+C-uJo7NTnya!NlzqeOn_(ADUGnJgue#hLSL`R5c1+zeb-_V2pxlUL_2`=lpuONE|l_2DB2DTd;$Y#DYX8;5Ys9Q9ku"
    "Lc@!Uox?CweaPZIbTS>!CzF?Go9OowsyF*CRICYxANO!X2!|?8P%ZylNa~6>SA}S`_;6q$7hXlxiS+&{6YSQPZVu07c6tyru@!i=HklF22sTtr"
    "z#0@*W-<o0PG`*`ccFU)i|zer3l<3F&w=U?KWlqODWDcM5nT;pE&3kAkm0%8@0?^HI(*Ax3fbx<B#Cl%svOJVuVhk+bcD$OJ2p9By;6V(`}y_i"
    "v&pGr{t(QS&&S=bw=@_$5RN@ed;Mfm9+OWeJ+mzC&&)hwv4mh7x+E<NU4k~z`?nN^Gw@v7XPUtKW?NIgeao~n1fY`=Zs0IbVAaEJHeA8+?2fNI"
    "b}MC@Jk<?pKpfGAc8s6)R$4-z?QQ(u#mmXB1tXoZuSKQOGknU+*QK+?l0GRFEzGkxJJaj&JQJ)%b!g<-;u@gwZ_|!I++`IcIkqpb`pY)TQ$xd1"
    "#$WQSvPJuDpUru2re#10D(Euf7ApUJu@YVLRV)gEk2I^GdGg<-`~ESxb%RIfBtngl4{#?SF_`FHVbOLPVa}NlG*&<rto8~1Fl+mTI_ni?`j%<0"
    "VdCd3{oU|#(=$^d>olqWRmeh{qssDRjF17~syd)t=LD_~&LkCGA$T^{X3HQF{;NTC;v1$Nd#OPr>5U)Q3Rrao$0a+HFTz1MeH(F@WC)ib+83}|"
    "N$#NQ@tf)#Er>kYilFFfYxVCeLsT^**?Mq|?D36}JY*i95>T#P4d8KUDhph2w!um{kTDaZO?~7vvqr>l!-JBx&9}s-g~JF$6fE6PCC{98r2_7F"
    "hXKvDYNuFA=9ntb3S@ScRmkL?Va@y^KkibK3b|8OGrytrrsM-tnxJ#*wOcgeM-JaAVvHT7dKgdRY#x_!8Af~}WBxfGuTMI1l)#ql7RIqUI5wSo"
    "T6ma{GW2>P%kwwvV8(;j>xSk9lXUqV`N}gM746C!cK|cI`2dd4fqJu=m4{V}HOrRqP3G`h2N_Z&ZA}&r$%TFUJ2E0=K(-KJDW4T_Z=JcM#45wi"
    "afdaEItpunRA!pW4$Sq1t#x&?(4}9EsZ8hRY@cWvtwB---uaI(MJPw6ovI2|QpEx6IPyd=)|&Ut1S9uHZ6+jFo34EqRYBZm39N5g;X7sFOs45B"
    "`Kzwl#gfkuGc8#q7-_ajtZKqm=fxt`gTUV2kE)l0p+xW`C+*gV)w;r<s1sMQi*#d)VCA8_iU6pnJR;S^9C+!gqJ{w&)m7PL9;11riU@U5f&vWq"
    "3b@?Q>JO~>cCmXGzJlBpK9D>QQG=<2G8qtXZR92W&{C~TEtQ&=BV+!sMAr<BQfA)?rNt~PvkdB=^SVviE8d4=vY%nuEIXlSglN}iVtR;Al-FnV"
    "@aAoFk4mKCU>rWTKy^x{`;IC@_A5HZdp@n4ftv&v40S53>z-sIjUcqRBQ5t3>zb?~YaI;1aXrzSBHi&nj0yh(xVRwCip{yMp%@f#4Ko_(W2f{;"
    "2r!1nk|b7*B1hMe)64KJLBnd_l`J_Y3M1rXH|8U2YXj#)GNNg>3Pt4;AF&G*bsC~Mi^NVqkl`H-N2_kOLR#S*gXEl}OhP+*kz%ps)~>&P#;wg&"
    "9{<j{?|D-V6MBVY_?<xM`<xyV#(TgKa&g!;@$*924jfyBMp~3PGo%6S#FN5l{F|7?vX5F<ra1c+#$QL~Grcq!xPEMi$eZ}ySu@0yj$>QWwBi}b"
    "XaX?b^=fN!7F`iW!H@nx#fSToYP3PtW*$&A<0s@9R!4N+?rDGkAF5Ej@Lj$n8RU0faxa-^O1ZsMuxXo&MvuggHeXC7ghg9uo<iLyT(EwS{sVJ_"
    "@j<a%?a+)~|2IFUD!}N)S2#T)D8!FpK6i0ls2(6~-`6TOP+BOiEQv_*%!Vi~nGc?w$$#C*0X7B%|9S=!fg{A7RaI)&2mSoMFD%>zy@oYhbB=3V"
    "_fj;N$WSkx0d;$>)a#RfCOOI3A&N;eA1tN_ro8X?>cyv;^Pnv+Rb9ApKl*vx^H{DGBQ3RPPth)dIr0PTmj_%D8-(K;DpARybkseIPN%jP0FvAp"
    "NmmtAcfk3Dol4FLsC>vOE9%Hlt$*>VT8t#TNE3QVSs_Hm;xl~z)-CZSoI@;b37U4FPtWk0;Bb*jz?;${FNmmC=#JYWn<P2HZ|A>hxn-9Oix&e;"
    "&S5uk2lWdVsA0;F%%p+&KihrWHq+BD+pXh&mSH)8{Bg4OUL6ADp@tNhEa0UHN2TS$aHdmIzCwD45dHMR5ujB0kT!>`>dHSh&NC6z*sFL3@L)Xr"
    "A$;f^^)&b&NJ^yyht&0Vugbjn^VZ!^_vJ{ta<_(5P)p2=^#m{Wnm-MkBa6TIwK_3-v>iKgHGP<pc5z|&NxosD-GP<IhYNVC!td)P^v^RJN*`1<"
    "H6i@Rv%2^B|1LN@Zoj4r-oU2#BMOo_XSM+_PcAQlY4R>K#x#mV6Yq`VlHE45Ed+SakNg+yS`A?c^d7dJfVRCs7oUGOL>vq{NkP4|eUvzA4O~L<"
    "%XhwKCQ}ehao5~clxvP&C5iaPERf4cok`w-l|_tFThnTd7lD#<=P%I9W9}*o)(s1Qw-H?(duz)*Ux?_N_w}xh^caqK-RP5xu{anjYp*4vDvB2g"
    "`;s@HPj7~`(!AL#H^?X)QL4lC?1>MZjLt>LZfFUr(6Yb48RWyIwTIQYj66dAyEoGg$@SA`4G4co@wCR%76tF~aO7Ts7!WN{N)s1lWh9>U*{c?;"
    "<z5?}{*{4kR<y9@`eIyN;uwp`OCps;zOdP)xI!dMQz!%B<yAb0(+Foj{Hz1epjXdO*kx@8Y#b|#3QAIB%mwx$Qc~af*5bd>RkrdZWkF;+D#|)<"
    "&H;~}MeuRi7bZ&Ta4bzc;?U9I$2*GQIZ1@EC5k_HFqv9lc?1KS)wj!`l)#D7CvSnQNhDe{%hw5+Ogl-JK<-b-yvOeE?0iklU5b+bjATR86N`5|"
    "0s1h}R<!Y{atMu3{<JU%sBgwozsAIHjK`xqm6lQ?p-Iq>!wf&laMmoa4?)MUsZB#gaC{ThPOQIc*+XfMH|&8rt=axmaD#HXc8Gz^^WpJo6Lny{"
    "{4XHns+^53BRF<C8p-TODep;w0Zm`F6o_5u<R?mm-)8p;);!w%ZEnLSk9Z|XLPXcT1{w6V>1`<=q*r0<3*nE>bbcIdxK9NMz^J%gl4cm;3o1Nb"
    "z`Bt+yS$lD<ev5Bm4D{?413->5Xxu#jJ_786>r?Dp+tXU(69BeAP~I`urOXwqo0=`98Z_7Ohi{gCcg3R%%)t0hfFLIU@#|&3{;}tz;w|eQ{p&F"
    "399!jS`u{V5G)b)hm(EEi=2&Xd-D3T9rBcWwsG8yWX%5AqQ+si4oaiNa>PDJC<gth?#l*oAP!4%ry!tMS}a`wljN*I)<OJuYcgiz2<>Ldo4v6$"
    "cJ}u|qLelA0I(`17u74mNdm@Zq?bL)Kp%bt@q4NW<LGRFb2m21BFT@S87OOdVey(r?!A#DVs{B@s3<&!EB#U8=l?Fa6O^W7bM+e~lQYVIZq(x-"
    "v?>cA#{hpc2K7U4?+Qq%(`O|p<%G#I;T>T8^W9WV6-32sn0>5l;NrW$Ip?d{V~!NE{BjU4|3Wcjb0zkzs$Ww+bG6l`>OwiyUIHIS!U-KWsKE^s"
    "W(I4JS~uo@ncY<nqnp}s68pHS?M;9S=tmWm?eIEQBeBi>Sg86ww)xZQB00g5J8wJ!MgiA&&Rk|XO~%L+3E$CN$@?&=mtuc3#1oe#6K@i#c!nI&"
    "HI1?Nbqk$H-L8`YOjW96t?R{V^^%zdQGA5#SWnY+2xP`|kq$IhdpI0^Gz}M4n`dl7%RoJ02vCE8O;Cu`hF?l%qEMIj($4V9!_<+xj@1@(@OMA0"
    "T~@tcGh>>;*@KxfJ@X{%4n&$`P`5%)OL?VPRG<zq_CNF`OA7~C3q;A>LsJkAad8;^@9sb2VDQfWtcZj^KVrLnY05a+IvEy;M)+l~j2v5<^T)lY"
    "4$a*42=^avd(yCicjjsBT;icJEaB5`%-7>i-P^Rg#YOM>%tga`Y8gR#si+a2@c0GzLy8pgdWE$sKp7G$*8!+E$-fqvJp*f6Bqw8&3bj9E%Hopz"
    "S6CbrfIDDQ8|?L{zEtV8>vbYgCTdwGbf>oW79OqyK9fIuUpoH6-aC7*sHfUQF=8X!+ciHu8bY0jbqHg;TtFf#&r!=$rWED^I8TpXw|>S)F>3>D"
    "P^~&vzcG<W8<Ov*4f@jQfak?z4hR_Eo=@=04M#Ca!scnt@{%<qP`aK56BryI67#l40km-Yh?8Ig9J&>-yD1ga4C51yCaU`64Q{CK+pw)HaAA?4"
    "Y055H`pmu9o>cgtcZ*9|hgh_bvUAD8+{}lr_xH;v9~&c->VtHDE{o4X+kp_IZx8{+{ZozvGewkR5(2>p&@r|qrMMVbNRtP|k817Lc{gfa4OUTp"
    "dVGt(>XHF}B_Y|W1mz6a<d+o)1XD{H0RBH|5<$Aw&qdM~=eJBoTLDti`wCB<%Xi5lI-{#A*;jDv7jM;iwdLVjW70mzDz+QYK8V%UBIUeBiwN4F"
    "2Fq{B2|6)7Yls#}6a=VP;f0f2Lat1pkA>i`4k`Q^Dk9c=5t(@x)myzy@Fl~@oNeiw(-FFqRQJ%u28bOdb23&8`=b(YrzF0mGD^1sfOA=0h&4Jx"
    "abNR*e6~Ns{bWg1z`m@;6RTh#h#S0nS#EP!+&to-O&B6R*#@T)lIdCS(IajTq1-%d<B+t6W}6n^L!32e7CTZ^VojI8x#}b;^bwy9kIZ9}=fjAY"
    "=I_}f;h`$3?)kgGi>^fW10u@VPJ-cSU`L2Z*xQvga+j}xE3o?Bl%PkH{;$!W+A<`J6=HY?UH}j_PN!re)bUr&O#T>pA>m7%3Bo40oKicEJC`yy"
    "ul9emcVQ4zepl`z7I+3kL<D16jFap<L=sg*RlviLN>BxuSJ4KcwI1zvqeGNbl*^g6L;efTd_OZDk86?YxM2CCcJ<0q{ZDvjt_eMu(;u;KgfSz<"
    ">;>oR%e%>=c=cj;Hcy4Jz(XxnO=nLvzvBO~aq)kyq<@iPc<p7G4|EJlw$?6ffl^RQ`9u|-*R$bla6-rA<ORAVwr4(M$*;!s#`z*|v1BWY%HMU)"
    "T)HvnYWoNB1bboE57ZHMq@$9CyWO*6{=4Z#iV8AK5^u*bvgdy%x6r*!a)>M%H%S-~{+^2~b3OCe5I9MjatPP;2KwG3?@5Z2MCxz*y1pD;Im=UO"
    "u>k`Ao3+%)mW9GU{9%qAMq-51IF@AwooDNgQmkY{h>lA=O<Ds>L(30cDiB9yBby$`lUyPr79&9Dq^p$;8y)y9B$Mv#1UMD=IwW*>;U4Cy1GpkU"
    "o2}JV^rtvP&Ga)W`Cd(X=(!IR_yP{HcTYh;f&IzO`&~lEf?WTbj%TQ_%n3Y1q6Y*td$ED#sV|(24q;6v6O95WW*R3E#I+;0d8G4hVVM=PrB1YG"
    "hJKPRP3=GEzLoFx`VZmq>`-@Fu8Os+Jg&P4`YgjWM%naZqc<nhGVNVda+XCk&A;@G`Sxf0X#QW<^~3{lQEVe3(y0kH^XdlT^VTcH`n)3bM^k=L"
    "Ko)@`+XsLQP3$YH7M9H_z7gwnfAN^rRNsQm-EC~nIz_;ux+L{}sW1O;D4HLEdlwWXLTEaE)hFj>({*vKUp$Tx{3U=YCM`+|I8QX2Rj~VZN&}K{"
    "DoJHGnZ8-hGev`Z%a3)IN!^IpR5YtWDOwKFT?Eo%xoK@XB)?ftWJri}z(!K`y0M>Wr<HXOV4{ekJw5E`yrK`5^d6l)*o8o=9JWR+m*VnooS(iK"
    "#GqK2sP)mj)#jIW{NC;~tGW*!WJcGEF!^Pf;LUvF=-{1eocg-z?2|yma&9bzj+*I>XEFO1m~h`%yB7d*LhaUUEs)xw*AWsX>)&zDN3?oUhV2`0"
    "O(}tiGEE6Yq!oP6#~dAK4$S{=()Q#8q<BH7`Xk6``5T1WOTp^?;keXz6R9UyA-vfTh2j?$MRuvS%qPkdGWHr=zw4x*=Qr<_VkMZFA~<-h@dbE$"
    "!x&Vf8GCc<Vvnb!L+7sYnLSz9n>cUSDe%DP$awZGMP3HON*ZO%0;Yb)iAFrUb`UDQX2r`dD{O0$Nz~sZa8JpRu^5Wq!4zqhMs#8|i@jV)zA$E;"
    "6%BTVkFJ#^yHRzK4Jq|~+-`PM;`2`#O$qHrC!tx_Z#x`R_9t4*SfF{(;yPuLeu~Xzw~E(oXh2xnK<3@#&7{m4%axMze(jEIi;6TvG%EFoXlU(>"
    "E|;})3{`tkp)lT?E`l*jD91unQ^^&<oZKH)cTakkbmy{A%QDbx(o1aa+dozzq(FNut=Aj|4&`y2s-Hwa^om)&O<%7Jg1473(ytp?ZclBe34QxR"
    "SYd$oLFBL3+~^a^**K%;<dGtz`)dQ|Q1aaqjI&!Hy?;@GMV<{A4bjALBlJ!;JfwqrCJiD!8)hm>3UP!Z*P2q<2~%GDj~t}*4d3K50aK)+z?OaR"
    "*v+6z>^n|gRJR{>>cM$dU##zZGjH@Y56GN8d&571J3sF}60ZY{!D7#9Yi1dee1NWjFC0XZllb*y{d38)8WA)p<dyY`z7nO?)r&Ub|M9I6VV$Sa"
    "z9#}&oW-$`CTh$9ykZenlQK*>u;z8rc=1MnGyVRzG#T@~PHp?5pLOTzA!7P)2ubaBRw9w6=+0XTaXaIOm>o29a-*<1DFNxw$2tR%metp-h0Lp4"
    "c&s9JWz?EUq2C%Ot_)ztVFy#khum-lE3>pTd`VbXyxue1L>5rsi8Cu$UJjL^R7o`2cT*4+gQS41Uc6jS@9u*r=;x`Be~q%QV)Z0Uk=)FBQtuS0"
    "Z*kBe)IeFS^1x@k37QWA`>KR378n=hPXx5D*o9p_@FF>$e%!PmcW{~rk)h8zf*=Uq7!kTLCIM<mS76aXHqDxQ%$R`?Queh>5$B3178c13j5^|D"
    "uFuU8-<mdNNnF>8Y-+yw2J7Hnz~L~Fna<zDo&%0+Gz0xm4)pon9=2s)JQh0<fagfxbJ!|J!C8(OiDY2w;A2sG&m=76PHjdLiERl<=#L#Wzs5R7"
    "ZwcfQA6nvJPmo%(oKjUSGB0lf(*$-I1o8-Dd}bTg6JZ?^ExkV#xB(^9LKlG^^TyIW+b7RMs04yxMLWJG51}N>4_HdjAxXm3P_5x#zGJEa9!WXY"
    "P9s}1M2INalEql|4t#o;bt8?NjeiQDU;2yE-a;CkKVAiL-%Oi{;#DHs)ruUiNG51l7*ti=g*1pupmi=wYW%GKua-v4v=F*pnu#>apjmMx0P_LV"
    "eP}VXrl@+2Gix+HhAKf2SaCNzug#fd8_#@Ug7m~kr->`xf3_dLY-X29*@$}bKX|g70aS#f3syejVrDw3G;)7g;t3VqVCYO~C=33Ttehs}xb5--"
    "y*n_R=yhg?`neUAWfqVV641|}{7eS$e{@&@R_~9+?@&FP@gi&nC>zqNsNyx*C3yw8s#hfJ!;#w!Vpd2$vTj(PO^3=3aRPj1FGX8uHkQpsO%tH*"
    "ItOct0{p9%d)33$qkd3FMb_KSBeNaAie9`sZJ+})c;e!cn>QTZFk=Nowl_mjASGI7H*zurr7e&#j6e7_1E^X}a>wS7`b4&uQE;;;6S*ZQTC~fd"
    "h-8dBn5$xsd64Kmm>B~_PJ*t98=enu$6sOCe!N`!@Ph8}ch(524dj7&2X-hIs(Cha(16B8-)B5FO>O9RLxilPLI3;U<7oTpo9rZ<BBz%@n0unB"
    "GN+xF=v?*4eb$yx0waB`mV>X}{0X8p$cmySczfW{ngE@%P}L>@$TYL%AC)WJ&s%!fv%4R3GPp8NeW?nDhP(r_QqOnJ9j<>D>uS*mQs3?C`mQwL"
    "M3Y<mRu%nA0!jJnaMMMaZI9B&V=KdK8)*-S+B8E8!imEoiKMAt0v+JLZvK#JUK}0KH0?y)`aXd+S>8R0V)8k^iQ2*x-scW<yUJg4e8v|M=jD!b"
    "YNur0!MyE48BndI)Q_rxG;fylm_0Msy8~Z8am*V@D58f7Vp$2MvNWW9>hws~fp(26Dz(!g!$NC3q5M)#?>!Z}ifWHLKX%%)w<L85I+@F%u2c6("
    "YB8sd#`GX;4X%pVPpF8bmxi&aj><6NZxz|10Yp1-NlWcSRc_E-<ZC5!nw;iwrtc{$uG=ZqnwnplPVCv=?f|pQBD4#JicB}Si!QaFIB+1#%PnOY"
    "EpQAS4Mes-n&gf$D={u2DNt*9SYfuF!SQ$PV^}$*-B0*#-bh_?qcKOirXyrDcr66bB&Jk%bB~J=p8U-)83PUa>S8z_<nzqzq*H5Yh^1LG61R$x"
    "!wLJLwHD*qfJ`+!Dg+n5r)i9F)P!g$K0C|G>yb3pB^8=%v?}tP$XU_S4xX^7v$NR#=i0diZgHAf<i*8Ea!^cK%rGO_l8Wurr4<AM(5Zpr49~gG"
    "oT-#`&5*C&ckaCvD@LSdgtVq=iYFT9wzYiv6|xZ6(1^I{)iPe0#A8lTXr0m3exgjy1kH^7Vu+*;8WjDQA=(wfx~QK&-EsPU0r}~~5J!Z$C-kZi"
    "(mBIx;ek*3biq01L0ozoQ$`=j3pENmnV=LVY!N1mJG`(&zKO}t5T$v~4TV1+7j^7X+O0PSzMOn+3q7=ec;b+`71J~XJ49)a?y&P;ue-+g{!-tg"
    "-3S*`k!kxo*r#gpQ5QliJ$v*J&;%3I7NVHFF2RDzahHpDuh0M`+fpnBPK#n2g`O4H(O)u<ee8$kH0fUvJc);f-=@vqlHX3Us)YD6Cp7TsJPhI1"
    "DT|B<h}qx^Zuoyr5U2ul0~iHKeo?#Pf^^aDDt$@~kw%t59Y>g=*(5BiG3Jreg?sIFglzHNp$~VJn&l!TWneoB=pxs{;66QTyCKO0IPH3j_{M-("
    "Be5RqfEGat4UQ|MA<~>q_4i|w#JUPS!+xnbpvk+Hu2qn5>XG*z`~&+04Y}O_s2g<?y1CoENlo^*K%z}Tm-E}k{sZZu^N@u5ICW3%z#B@cO{Ygp"
    "$Aw>YS(*S92VqkJDZWO5n%98#n{Ev=bgBJQ3+J}cZ&R)Sz8^L5YkJ0yh&2NeB#;3sK`k!JhgrMCwJB9r7zagV*$ZfhabcvAxyVrUzI;1sRV4MD"
    "Nkw&)>m$0JsNi)ktNye)&=TBe&!8n;JL}})gs;C}$ihLn;CKXJ1xn~E;F2|mii>rm=MG~c#R`s^2X@1;P+#s5$~0RHOLMU#cw-vZjgcNCBzIj8"
    "C>(mRsH`ZE`{XNctqW6D3y;`El=@H(B)5!1=SBw2aH2Y0juk=66x$8hhdYHcyy4$~M=2mO3iaVqllhJ4-3rx9W5~Nk6qhKGb8akczkaQhaoRM@"
    "=pJWyT|Q{?G#)}Zk*aQONi##IH%sVPQzoF1`ONs1zQbq9%4(Ex6ZdIHMiO|A#RD@5zOeZsBP>Gle&+126Ka|Lwa+HgrbBS}b8X)K=A^Dsv>H*D"
    "^BZZ0`odQ|-D>5jn`^H|!LtMKfJ)&jdH5+$3kd|g>Q5ovztFBI<4#Q|xzXpOy^9_7`8vCdljuoCjfUcQXks`#$);@!D%<tn*LK+&{&|6HK<33N"
    "Sv}%g2co!jxgkr0YCw{A{i-FaV8a14<emRIMkdXlu(^GNTcTWq1(t);Vv#hCul7KPA7U=oK|Q~vfV5;cKs*?@%B}QygWWa!1TY$nK~Y1BdEA$~"
    "bd)fAd0o`%cfIaqaTX3ETqQH;dLbFz#R}EG5M>AzjxH%^w#WN4qpPn=4s>C1E>WRL@s{Z{dM<=ko!YRJ#jzi9)zsJtBN*&!I1!~nhi#D63K{y>"
    ";<$q$XCy%Ai<Bb?ff+PTMFcd`#QslEVwhP()~Az{n<~p354RN7CEihpf2I-UeG>;cZ?4*>Jkr<J9WgZE!Pyl}t{RzN4J=sAYHo*F<}{z3Idw>Q"
    "Rk+~d%8`dA9D<iPs3NoG4Q|<QsN)k|(&ws2@m#oSaUCb{3aBQOL3}QBt5$x9K1DaNXy|tNU5R^WqvapXDYUVzWMWRZJ8S8NT2;M3lA&Cm1UH;S"
    "(?_p6@G4kMO^5I1y`N8oyZ!g)ex;QZ-qFR?smL)P^*LL$kd+c+<N4VQ%5zj4K<W1tR~CypW0Y+WXT{V2dEu{&YrGDQwN2&qQ4S2dTG75w=D=%j"
    "!raY9JI<~9jyi48CqUYLz*%fQnSA>qZ9DiZ%U@kgSAiA*b^L7q`VGA+{jX0u1u4cw2sBY((h@m>x*#3@5swJyBN-pH^L|-!EuG5$&!3VR3iCsa"
    "8KCN$_S(P@1rE)N)^SlRS<zh3-4lb5s18C?sAd*HHfDw(^6s0z;5WQfZ2$Q6Y9XnKEZSIlkyHt|0K$1`FlgX&z(UK(?zM8-S6^!p#1v9H)9X&H"
    "AxchH3@QgXXX00HmpfKh1bWqHp3}{)*J*D%i@Y=}<E`lQ-SbAm4j12NkTd!n$TJ)zuRj$EKi!zf6}ro@v@AV7{X7HaR)GHV%~hB(Diy7<RTg7C"
    "8m)}60inL;LEUB{bVX!G)0}d88h`pAUC{x{fy&7gmpuiCZsIz}O0<;)A1h_-yJ61fp#{C^0EJ<URdLso>bOXF+K7n;s%?dUbft4&&ZEc2uxqH9"
    "y%9abd!ovW(2+Y6D}D=R&pB7>L&n~AR_!$0>jS|EjQVgIvi8T$S%RBAVK>&Q>d8d!GN-srpb3W;Bjc`yo7Y5y{05QeQF5+HDPHG#F45-*KF@PZ"
    "d`csuLfmojY?=h%9r!(#t})&2g@NkiLK4v4L^P4H26&gQu)O@;s<lZrS%66>4C1#0B8=3$zp5J%dw$DvSspS&&0r^d!P)<Z)@>QyJZulVYZEXX"
    "oCC}c71GM$6r&LI`cg*+!kYtu=G_!Yn1s@WXw7j~n*6ad&xCri+dMU!e(YX!uZ{Dhokge5B7g6T8!8SJvoS<j;z48pY%c_o!yO6<fX%TQN96O$"
    "W|%r`0zAw^DG7ZCXx_W|!ME@cQ|6Umn41MJg=R|SIC#Jts1co^2ZngU>E`C=uJ&0oRp2uM(e>btY_4>9!Sk((D$^%-Nty?+vGFbpwR#o`g2jS("
    "G@Gji%Gg=3tuT1v!3#vJG~Ab{AQE)y3WjB8Xoks&Z#+TQ+PZPpb-Z$A!vZ>OmlOqmljpO5(M(bG=pC_v@_ZVNJ9vxA&_F8~(oqMbFvib}x~KVJ"
    "{CDKg?d87mVTF{`Ao?Z%(HczcPjo^74CB5rvxTLiO$N79ywmJ?^(#s)u0PbbvfPG?6yEfK`ec_3!xcx&UCYj?x@!HATm1;Hx<GOnDaQ0iR7?j|"
    "2@VDFwKRXF`!pV2fC9qkUf4nccpXBJH0oAbpF!(GkPpF~MS@D0c8}szBnQXWF4IL{#1eLC&(0fHcYX5y+S5&$KIn5)EC=5I=WWuQ;e{amlOduP"
    "nl<M4;aakuoL{J>-83@<YY21OSK5jBt8EKu=Opj^#bBm#r*+^qPjT2Lz^M4rZJFEad#&&Ux9(6eU?z>VJs}0hGe3|;IfbHrdMEdZD6w;vyL=^7"
    "bl*J2usUjrd&X;#JLQ`&KEL%RyeinP_|2#B^b#MR6Ne)+r(vA+dt&oS#1fo4Er_O1r*kuni^Rs^=ts1^P>1s3#L{uWIhfK`ByXkj8BoqWF?Dh$"
    ")xAtNn31&X_^~5?$Xob#jbJ2R?>WNe_8YFvHp@uQr-LQBXw8-b;+Nq}pJ0Z?3hjTN6^amjOzNMFr2R2{GILMj9Z|c9wO1+bNN<lOhr*ynEZn8A"
    "gfj1ticR3tk5(!zkc+8yY2l{xfArLX`>*fVkal3Tb82DaseCP&e>`nJ5`hwL5y`U>+0!igWcFE4aTBMM<yH;2;pE$V-nl2$>1YsA?bBf&J+cPu"
    "340w^6D5>G(rM0}7JWC9PFbwvssRb&F<pvug)Sici3_`gWHtP)AK)lIu4fX29NzR}rqph8y)zjix%-S@+tF7?vUZU_wuTZBxz0+gR#&wRT#l`%"
    "UT`gM>DgYEp!pv#|6E}pNYt7Vm&~nuSA4^R^dixj3*>wY?j|*Qm7?x6xBq*IEa3e2+&;GLH14I9_@C(;U_r^&6Qq{P!wmC9Kaf{ly&Mjo0!>r#"
    "TYx{Nv9-zZeXjKvb*<=)S`XZD>qq)%L(?rWin$BfU})Kyj<n-HGs=6ICmf)|&?K6tP8mfNOGyKfcM>u@j=8q7+-d)@Q+YkEdNGo9`jEDyKrfEC"
    "54%%=tgP2B7Cwy4nytF&iOjUd$wa&?F!a=^1&L+;ugr|De<t1eu*ebB6QLoSsMjz5$}Da@Qvd!6ywW^IjwS$x)oc)CbMACgFwy08XTTIsbw$_}"
    "HrnM3p3~|;h5$ywZn8r(7ysdv-JzkTDguNCUj8-As=^u~t{KbFf*?UO9HI#c&0j@?p?)zTdjphOB?$1EGA^0F;969x$jI^YM71&JgR1%7^{gUg"
    "s2zPsG3NcY1n=<{{ZP9hV1$no5(kA?hv4_Sm4C_7w0PckQcC%vU@hmf?ixOmndlr_Q9IaTMq?N8y5sjNO2=ICyP|<N*2)(mA~oc*#hhf+i<$I?"
    "PTh(7CFN%WEJveN1wOIMCcAGFJ5*~1jfPM8hLECq@9{`>ra|)Q<xJRNkST}okZC>uD8K<T*NvB?^K@oYz9AQPCaZ$LDhwdi3%gSTpyV3KIa5~*"
    "osW#(O158jH-aa%rLvbR*lM4Qe*QyjWpr^VJpr9pdSk`0vWIi=+*AXae#Dh<hf^NXRjO71U4Qg%5Fpb&nQBicW5}kGLyMg5O+Rl`535G}P<`l7"
    "V;W_&f{*j1ku@N6znuLKXD(#4;PiNrnHfJ(p$NV_tlNhY;{pfje1XaC>6l0JU-YTGAS4KDDgZ<?YfpUS4iC9k8ZT&%70423H5|GYtg_Z*FB5Mb"
    "z;6^;JJBrUGb<@?mDhdGjwswNTa8ejHstz6<DeV)!UCO<rU?Ed&FLWTw#ZPrWdQ?3=}92T9q4f@pkv8R>+KHl&C9kuG>fp+z5TZSF+LF7BF|Cs"
    "S@x`-!`~iRXk!mb?Trv$CMVOXXIg}yRa*SJ=T~CFmD>*R6UqO2!Rl&4?%%J)MUtqan(F}wj`*gjB4tl8(|4Np#$*?4OH^o(5D#(V{{+J*T1GqC"
    "0F8PJ_^<kgP&km<n}^1mi+^35=I-G4qE+I+*)dNUNbX0@Q<GhfZgCGZ=NeOG#DA#Z8H&Nao5K@i;>4ii`5ZUyvZftwJB5>A7W6BA880O1t_T^("
    "ahg5kSRUFt_$}e|`ewHkKe1|xk7rQfA`%1XEiwyAb@o)eP1**A9iN3K)X-(o$qA~9TSs7Nlr|olk4Rz&{&M%dc$MX0O<xRhImSWIo#Dvm!o25h"
    "6^}RJqrv!xk8XQo?Mi*M#X`nT^RmVoi)r$~^Zo`44WCQe)XnIQS^lO4ltFoH5VO98ZG!L|GnZ+QNbG=?U^&s_woQ=W*uG(cGz-ePr>2Uwp%BLC"
    "fnKxXB-ZDtay0@Gw6yAUfg*S|UsGvZ7&zJXtoAgT@xzn24;8deixCUg*cfG99{E1R%O5LY-&lu@H4L_g2FXM=0W1<T%E+TJ{jGbLRt<XPU(9bp"
    "R&yxd|Ex-__%daC9C0lqI=O%1<i39Dtbhb9s=9hsqftR)c6~Q36OV1uDNfDU0ef4F3Avc49BNL}V}Xo!J(KndyniFPU&H~DffacQTY9vqa1CLL"
    "*~9xpn1*J}6%z<c_blC$l}WoK2ye*{m8;7~FG2gJU2!@M0wvcFRNI&?MYr;FT~vxkh0t&Dh<VujLCI8mhd}HeVHwwN+okWlbg}FFH|dUt7qC@q"
    "7Mn7L-27Bx;G3J!$9J$@gkOk~h$}>m-W{z=<6k`V?EdhpBfqSLfJwQ<)%W^JZiN$+Y*c}K*b@W*pRwcIOHHHx0HF!xJE-N+E<~Ahx7YXw6QDGq"
    ";OAG{+(phBZ00%{C61z1N0D($zYY&TzvMgZJH4Lw==WlZlGf^Mfpgqzsr$??<qL0w4;mrSgMv(cp^yi?IiFZ`ypg+B(Zfuo^PnZqnM~-j)gzme"
    "YgGH9gWaCQKKSA;z4tR%_1u9@bpVZ0M~MHB@lN;L*{|?PFG3$$)0&G<eG?>(;d0iL|I@$cvuZi4St|-=I;F9*+I<4G<9ir_nxRHvWqa7xv9*DB"
    "JS6BO&dFl{uj1l(+j#c8IPU&Y?E0TIs`UHi`|%<GsUe&IBKPSro8SQMi-uM8{9M-7e8;b^*sxP`VY7EENAkydoTmgt21T6nZ1zDcO83r;DS(=R"
    "1<Z<7Z&<9iQbsGWzCruYg<Yr3@CFQrFBLuxRv35}03s=8S>Q2$*C3>UBNZB1$pA_MMY-NSvJX61ZrfiU9Xv(+@*nu|J)b!$%`9K^t}bh-fgbaO"
    "X_RQ;y#O<K$dC)%u&~<L&+yjiGh#m+B#a+Xn$~1T_SV~-0>}cSDC{@NA%Qc*ip-Tk^jjfUSIq}XP={QUO&UjLw_cjeBmp$s7-6X)#WpS{gO=uA"
    "p6y}rWmr{RI!+@L;6fCR=>l*qxb7)BNuCWdGF%lsUH5v+-}{FBa?{pBuCQP!8|J+SN31U7B7iGz+Jtb&zNshfFq>>GF>V;7lWm5=-t=cn$7v$@"
    "o{b)7jrSzrq>;a$<GL(H)Gu)SWr?*OjAg-g0fq;f<>Z_I?{Kn13RIPCV`6Mg!FF}<ynW_`BbUsmy;sqKu+I0$Cnn_LW?Snmtn=6RxuX9<V9S|-"
    "y2^QmcL+lIpDHz#wV9cvN*XxZuk&=*zy2p;wC3|@^ALcMm{1jSlQ;qw$r1xmpO`}Y4e?_?tO9uN6DlD)y~&$u4Omx7Y`192%ELFKhhz*5CCaD|"
    "5Jg}2vP1>=uWg<?SdfyKi?+}{KZ`4D-MJ>8(-pk~ec-19<Q|j}=k5xJML=w!t}KKKoSan{!~cGw@>(Pm;JL=1KLPVlzz=aby8`p)B<r(NV`N|f"
    "0Yk-Fx=`n(Akoy&HXFS1yoesHb*!(C^6DFsf#y7|2(2GtK}f@$YCdR33<c6@$0IVC$4X%e_3>G}3KOCxcfq6R3glZ!_*;RuE^q?RHCCyxH+l3G"
    "de*y62Wco3-FR4zTCza}-Rhe1KwDz*FO@$<uKOX*lsZg22q_3pJ|8u0JS}!qwDz$wVcoUV1U%*}RMP65?lkOvThDP^^YYb-AA(%a2c*L5g98>-"
    "SJwkd=47mZFEp&M-2OSBv|F(&D>1~s2&7Yt)n4A;Qq4a0v!*Uf*=<&&2q!#+^eM_)m_{~&)MvsuQ-l1aC%0f_iO2_ao7g9x@s?Prdvvtv1STSL"
    "MgHqwE0S^FB!cIerqMfv2|DXC`n}vn+<!%x@}DWb4aiYeJ_@Ao>-p#fotLWeRL^&&Z-=4pa9qzL`_8?kQ4kDRI*Mev#T*T7^rkge$6y-$R{W~("
    "_>uKjg+uVbZlS;Jf2@k}id5=x1>_W8cHqU46RJW7th9T7qv~H*zGp9*EGG&)_I~z<;Ss7ylE=0L395CJOWJe@Du;n3bDg>=!!vWIwZ9f<J!jQz"
    "Xk$c(D@iOmV^&^uLi|0NpvOf|LN}HVzuX;@jm(Po>3F!{E3G=^w#jS*6OBHH(XAiM;5}Y!{Bfgk-=;0ZL64siv$he+0#+brZ9breBbbK)VLcEQ"
    "9jWxb2jvZyCJYc1D8I{P%;DPKF^}iS`0Vh}QRJ;TqUR{#!`h!hiX<9$K&IMfk=fOswWQ|q0OZ#Je-q64eU(C?4W73lc}4h*3(GP<ndt%K_}{hZ"
    "ODQ!N3!qy(qQ1d)4nt+~b6^YOjJq9`y7p3-8|t+qzWQC>WA*~Cn^cp>zQWNo=?gVx#~nS6;*}Iir`mo=(BN5w;#s9+b_QoRK6DFtiwfafK|rFI"
    "K^Zgl1-h*4_|{9flt$ECTb`sf%YpBVskkhaQNcjt8u_f#SjG*$7^<SHwK<O6YXQVDKO<VWDD<K8wfWL>NRw6PFQBn$erh{7H>K@bOQ~j%(!8Wy"
    "Cwy&F(AUYyy73IgNrm;mg?~cih^2R~3->DUDvk7hB{`YIeE_uMA}@U*0-K&Z>!^+PRyNt8wTF81koVxZc@D*PSKIo=xg2}VnMn0S2oD+CXUwlF"
    "Yi}U01hHrms-15A@lsdCgPxnX#KG$SRMNavdaC;m$l{+~ZyJJv>R1*h5x!VY<-O*8<1B^8JcD4u_hT%hGm(@#5boSO8Hj9>qv6;_$`k_#wg2Fw"
    "%92gnvNd;vcw&`8(-Jsc<UvhDmSh2cy&w@>hvk3j-+2stpUUJgm;0ro#u`1qMA;NViDePrJB_UQ<nPNWBOzg%A<r7iwb=2SICT=f4^0diF`xys"
    "`kV$LdJL*$pTy{h0vXUast;i!Fwco;dydh(OlF;vx?9Opt1=UBdScD|qrsY5vrsV;EUgH=M3m##h)?<4j1E`m2_?b1wnHA6aX?KtHsZ@i2EH0M"
    "=9%4g4X9Ug6%Lkhr#;wSlO$A`jCySD*Y~s;k1uWgwguRQ$k{`rC%TO4vz>lI0HOQ6!66ULF3}pz%fvo6$?Kb{$mAGan97BlN6VpX{xn69X(5C0"
    "W~S!Nm@2DUXu|1_T^qRZ1Dh;-vh)(rWWBejN|O&^>VD<d3!XV`w{dGa7*n7*tgLXWwySY3y0xTL;Hu_H_q?@$tNN7|eX$&D_6ST+JJHdPOlCrD"
    "xhnxK&`yLGLE*Y@jhQvoBB&&vFQU!C^^z%HPuvDiR0CQDg^e8lX0Kyn7rM5jRi=k2%)UnVBpS5D(4Kd{HHMyuPvfp~wsRf-O;Tyd$vB9c+g*9W"
    "H#eLby85abhBHxhRd#+jT<6j8hGytIKjR2AFl!Z&4;%81(gKBf8L3{0T|vivCNqQUJ{Iv5qtG$l=ou~hm73m>eZzoGa6-T!LP+tQO`If7;tb&n"
    "O_vHW<LCXEWmZAIu{V=JsoOB{C%Re_sY?<7&!^Ls_Mr1%X+dHotW-h8NfCwOsr2G^72E=|I-6b6gGW?J<nd`R^;<P63K$Oo4W}uPGlH6+bF(q@"
    "Pj?em9!tcCn*sX0ZZg^jNeZ`i2nPqH?fvUVv@05zAcHz5Kih)`TMEZ27Alqn=-G**H`q@Pe0mCng0A^U3~~_YtkFMwoKNg(vh##Du3x*y_l~m%"
    "+oZ#TC`0}$)&1L4k8eT<eK{W_<*1=9or@`(sp&BwqLp<xfIqnX$*2sYLVNZnMc!zUK42pk`FfJKMm=p!>Yc7-+WAfP&oN6H?+l2D=ZRTqTCAnV"
    "mJq^xCGdj+yY9lDTB{Wp%<Y&xQ<CoGJMYg~RycVMIhS}b!fxa2lUv1flQi5qkCxl=L|p&C-T0P3YS^!<Eeq7CZymaqwF(Z(Y#f5RxrAF42pSP7"
    "MQpdeZ?*9z)P`2IJk|onM9ZC%_Fdgs;~e~;-&g9#ubwC;q4783E0J=>55rsX07!6Hrjc{Ujt*^&696UvK!sT9rZ0M*1wy5=$(0}=2Yk8clcF2R"
    "mlpAJAdJqY=hLfLG`DX#I|2eapcm(T(&Ol!+dKND1n6MWzL9RGyYQ#{1LrY*dOvpf;Y&sosECCF;6v(LIHO<IWw*@+RMJ30Ul2Y8-5=&XrvcAl"
    "Up(akWgn+dp611|l?%S`B#co|&6aT?YitNrdgRZB;V417J8LFU4`s#K;N#<ZoXRF}yViNYu1>-{sAVlGUrK!n`Uq}!isX^+f~jIUOYoE~L&<W0"
    "u{>gmlu=h$_}(9hyiMFP%hsE61e2z^1k_-=zqLvF4mt0KvhXReJUND9eV2cx=Cn~kx?fArN#Sj6WhLq9af89)n-|rTK>P{6BUUedcr;fD+-?fG"
    "wT8?Zgf|rbm0iet=74k{Pac@w&#d_T0FoUT#wzZOiYLsNr=x~zmUg&~fUdazT#0?mR)+;}9yZ8MC7cpdfR7kar5dVM69}6@s=-ow=J{l3OuO|p"
    "QG+G~Bl^%6#kP>}Ywn%`N8;`B^0r@+BLSoF>nnSTL#A?g!v8yUacS%hM-#eFED*`tDXj@okj>xT8(_B_KFPp0-LJCR9|>y}CI5+oC^mvX=tVl_"
    "jxXz}ILSMj`FJM#QLPRUvTBT?R@G6?FwlIUz*XZ|V&L6Ms9UgSm*45+3ZK9B9J*qUs)kVp^uS>6_-_3;>iB2U186XbzN%m<9|TN`u1GdH9#-jB"
    "mSHZ`g~<A(Xy)g7T-DezWrOUgWORxmP2_?IN=ErLl@Gr234q?&d#WmW-c5VBj0!Y(u(*`^@Qa0Vl$1+{j8+nd13#pD7Bjw%SKNZ0eG93lTzw+n"
    ">cR)r%4e?TN4)Q}KG5xRw4$qb<nOHmX~<Cjw!I>Yrj#<b2`MqlL;+`Q!?y|^$caANO7ZJITJL~re-6q$LGjz=_r%NJy5jMsm9}qdDO?N{%b%fh"
    "hSFIQ{9l$}u#|P=Z|(JC+Jux;(#?8aq}f+Jnz>6!6^o55PvzDJ++mE&lG@`RBdwB=q>z6k2WJh4p6IMT)(e4;I`Xe%Jwg<L#_Cds=h%N8+Q*Ty"
    "F$w(3g=}0ZoC}Z6Yew^zu?kPr!`}WmiaE3<2jcfR*T;-Vv>7h;Dvw~yy5JV$+i(zpb=}5=wIq>3NH+h5{&kC55-to})Mg2zcTE#cXLtbzjm3AQ"
    "{a8CScn6nBngq8(7bwGRjrs{D+&zA<bz!xA8(m{{XCvD3UZ;>GTM89bC3D|+<VEp<EO1;Ti@!5xh)^G*kfQ^LK>OZkmN<tUZsZXQ<o2WxP{3<<"
    "oiYa|E8uJi6-TLST*|mUS|0i_jg4re3m4+wD1cGltgAMIyT>AkJXr08k=1flBv=gaadoDXwOaGE#-u&L5(=(+ROozwFKzUe9>~y?Z)ddUMCGgA"
    "1>G^;LZ)QmlI?e%`yBTCfPbBQ9SkYf^5e3Xx+P+NL?*fi4N;evf;~B9cH3~~6|j+E3>=F|2q#6*CeeH+Mm^@dFzF7DYKwSYcpH512<(G&Yh^ai"
    "wLdX$EJF+N2HGVn+<BZqV4XBX0q|=X<5wMGE!;(I;v7={tJ}^UJ;#(B#W|xAe-TOI8FuO#D9vYzfd<X@9L!h|@m4DKMpT~Id><Bj#zxNAqsl|~"
    "IV4fx<wWqFU~})kOUf_P&{#q%2sQTUtzLVx(TuJr-p!~Xk2MNX60TsEZXye<cqC(FS5{Xs--@X{WGH2PN#3PNdwr6Q(gL{kD0Te`=JHD@_K!7("
    "TKnolCZObo$%2$%j12{5-sY7aWhF>tSSl%hR`dFiz)UrJFD(yHlD|6a=X@1Hb}KO&oM=QFg>fDJ9lAXM2!((2v<OvF=>`RFSFCiCk)Q;+)CIZN"
    "v^aYLmo9{HmZ(wYseXOy#N#i~9WRHbpXY}y_`qJ}GIH+VXC6v;HfOZCz00%DsCefrCKpS$oB8Tk`Zr5+2CHp`+e{+uk&D}{*LX&N+pY}3S91B0"
    "Npxq?ruiax1Teh%vF>U!!-c_A={m5eWa+^)=wcM7fcpJ)F@R5c0C(letq2F~$1W1SWEIaa25DlK)Xp)bbgu{|{T@Yb)Wn$<eOZ%t3}hUS5RUVp"
    "r$RVxjiq4TSJcYq2|2gr>-ed?FpF~|P2%<!sNRtvzG6}@sSV>b>)7I9Kd7#+IhbdE;WV>O<a>_uIM;R9V#uD+awDIFNn~AnaFs-)<g)Tk^u|p%"
    "x}rTr{T}5KJqrF>qYRubDr35BggC_Qr2^6Kb;?l2PykuP3N2^b_+1zlK>Dw;Lxj{F56D_HHwL7Y;T3m7p611tHW8{jRT5O^XZ+w*#>s=f8cw7<"
    "y>Zvq*ivp9@8-;@_eGA4luSA9TG^#SoxNN$ZdJf1Bwl>an{upc&2orsR2d%&`^ADq=FHMoumZL`P~=4{vB#^~T!k+I?p*#N8nh>QOWX5RohlTA"
    "`(M{Yizv#RJnCYW0UMVjEZ~6{nGpUe1h-DDK!Sg}-pwnXQ8AZ!dRRy`ZVof=0MwMk`3PgVcjU*=HD~ROqt>4%dj6QVii^gED9}UwzuQYusa@{F"
    "CS^+?+^|#^jz%e=IN{HB0a0Jqbpy>vFhiS{f9ZX<Np0BPkD8xf>H#(s(<-xve<_RBG`}-Mx~a#s)%ZbM&#yhx0ISFMVy@>o>g}g>=g{lSyt(xU"
    "n~~+8|5~h9M55+J0G#_uL&@v_L!7gAVn0`Ag0ys`(OEe#jBjhgObhXy^<4P1{FBArdnIPoq<6*T_72C8otfmPODUbO_e%y9$`cuSJHCKH9gs18"
    "$#@V3RC8OCs3$o*&jpEot#cImAdV#;4|zyKqKftxqG-5qEXxH-5Xqho62luNRROURtfk^Mfids7yTpu0Z`($lodX66S%0-5-{9jN{vw`ES&$MY"
    "V1`#AyK`*-F~UN-Ugl0=GZN$T<Fa%C^gc~{?IIeQlgF7^_EQO6S`3USLh8FA`P}+eOMktxDxLHWyK@d__<36PG}Zfh1|+Qgo&>@md%WkC>Gyq0"
    "U8GKLB94;Vcb3ixAPP}7{k5)MUZ!?rYwf3vB>OQ@Hsxp(Vhh#sLYyRWey{@{lPKR=$0epP=S;Tw6Z!@tjcMH!r1lYLsp%Y2NmzSy>U#AHyOyDo"
    "BL+e@DOOD4P(euWV50C&t>7FwdcPiWiVCVbBHVCdL5B=)$;`oU`ieLm+XZ?WqKJ&88l!sTLFo?gK(u+f_cUf|nrZ3t++wL>`Kse|VOEAycXxNz"
    "%Nk3UyWu943X8P9#8$OiIU8Om@u`@4lMBU44nv_9U&Zi^qJ$;J$Idf%cg+PsVQ_RBAP~o%#4gV)e}u)%Weq^ao_H8j8>C$UEhb@JeZhyxJbD}K"
    "x1F|NUiU3z)Oe7$-;@Mwe}r5)H=1b)gpd$adyh;QU?5WmDelg8Xme8vz>pmxw={<#*B{kt<z_`Rv0ZG1hloF*&<lV|PFDMoL+V_l#{Tg$C-}@%"
    "JG~7d?XXw|ID@6G{2(5P=*1Y_T*(iDfC5T0;<7{dfd(rk9|wc+(2TImVlaAP%bAdpm)qc2H?JZW7Uu!n^ae*fX(!Zc0;^HaLN>*#o>I3@kZ9@<"
    "V&USb;gq`iV`i8BzfCR!x%BsU^hl)dm!r=#NEoI~!s;ktjunLcsUGk^%3(C`I=u-C-S2%7m5R#ImVG~BtkI=Ra_g?f)=~Q&IEkGKr7ZT@P%jQ|"
    "mX<LO7Ca-1aY`@Z&cTDRy=kk;AS8|w6MRtTE1rcqsTRsGGv1TxyoO>X8we)`zDkDTWh7&YF8FuPj#I^QR3=Vc=W+52Ob3yFraBz_XTaiDFypgd"
    "-pMha!<IT2%-;i$a7HVj%FxTClh99PL_X8xM$J~<8_+YO0o|*w8goj4`56k>V|;#pJd8&xM3pV-CvNB&W9#rLDN(dI$F3t~==^s(xE!1E94gqb"
    "H74<+Ad&d`%x4(uNE@EQ#Np88i=v{OC>d~xaMDzbsk0gASrC`iknj3MQI8aZ3wGmUZNM(!T<&lpVcFd0dVcD|7MbIY1KPjsj<eJq`vRN_CYJCj"
    "rp$^I@9NX9|H68BCc1&`9_+<zplRUibmL&wpuBRM(shb};Jx&_2e!gLU#+2kx59g;EB!n%<jz|LAouj8dmuJr<mk{^U598R=KVB}&NJRgCRAsU"
    "j7LVH{BWZ#$|;d|8g_X#b=*=L_Ul-4ew8%KZ9+?dg7yR>i}a<?J&3`0QpO<gL0LV(VHu`o-VA4Jx~^ku{zud69MoFJ{&{R5^j}i9HrvEEa;D`8"
    "5X_GIozw_fxDn9wXs=g>!K(4VD1iMqJ+}aaW%}?`gQMi><U%&~wWpAWLtp$W#K|renjdOt3c;LR$?&1^s22lMwLmEGsbM!ltoO#0I$|OP=7&!S"
    "m~VBa&bg9_LWq69^I-cuE1xog*VCLL4*1$1?!gO1?>t~cwOxyRTU<~&lYix06fk9xZ=`f&wds$Z>VBx!L-I~lbQ}`ZBzyO_DZ$1%{!C)+N6W?9"
    "N(%2^84MfhuP#yOmuEeLx=L9!E~F8s_rfV-9E9l8P3OQ7!b`%xL63$`IN(~F*`Xu90K2JR7h7JzoqjX`Nmqz&P$&5O3V3<C>XluQ?eG`IpLSEq"
    "bw@m_vRk7iC-6whDRo5KTiapTeLw&dZ>?|0j>WKL1t|6nlZU5gW>LaCb_uTksf8;K-=8iHsZk@eCcM+nc=hd1Wy#KOX`k2xPDLU@QS~R7-ybiN"
    "R-pxXSX^K=YhcN%-T&Nxuqg+&F4>pO4|CA(`=@kv0q5&nTCY5q>;Muh9~I}7*5MW?Io<|N0)4DosuzYgOA=7F<{)3tHAx>&49eO=8K2H7^ffGG"
    "S;jn1n7UnMu$zXd8}L7%b{cF4<d7N+j~B|kpd46>c+${&`Ycj$u-ZtmC!x0D_Z9eznw&Gg`M$E4xIf!#q)$<uJ*FVIBE58dmg^`h$q?+vK{YiV"
    "55H5uJ`RmJdq6Xjox*S&kEaRtu%K*5<7jJ@u<HtCNL>#^Fo)<>Z|8&|r0T~w2~-EwAIw0R4S*!^#6X$bw&Yx|2VY?g0oGCh8+;1Ft`<zXm|@a6"
    "$JnMVcLJAcxu1`sau$(V=Z8xl+mJzuMcvUH!O3xvy(U1u>)!(+k=ODmm*SXpNmXF{KSaUdw`IX)^}*(h*#*#*U#cNS$pYz*(+t;K0x$1dNib%i"
    "z1eUytbq@CUyJ1W!1@*2?xSW_k>m(7AbaXrMgpT&1=Mkn8h|+%f;As&BJaIn5xr;$=rrF5tqo4Z`C?=3Pxw=>AMSTBhVjzu8_wMvRJz{#c;p_9"
    "xT@SMSb=Cx1?L0{rB9CHyl&^x%=I7Vs_-QF3P#o@c8SiL(vgsA=5>~BtQWdd$@C=E1M}qBdU+vXmN7pp=3qhZJ!XEtZJI{nt3K!$O4}X9bp-bL"
    "YylHbK3bc=u+rWSqlXzCvXabD6{(HB(p$W9JwpK*`oI#avecs)b-bdLEV{XSP+P@O0p)NbFViHTI3i~6fxq@}+se_nu;d7#b+&K;-(?RKT1}pb"
    "wET--<*k4X@&dqC&DBQU#?ybTwJqL5pQz$gZHNiBYJVVRkS>PDLv9JUg1^L@(;Ajn(C>IH=AZ)%X(l8-WY6W2iaVr@BqABGkYNAq4$2!U+J=t;"
    "+uZ>T+58*?DCkVc&0WH41YgNT`$BQ~`P3zT4fB7hm}%`#eDzZ~>a?K&HaGG4NE+##CS?thjC2$B-j>Yf`8n`O%5`)sDAM#Mryj%>H6|1J3@MA;"
    "^t=E(TPGn;x58roY6zu&6OPzM2uL=HS}DuCmhcrASSU3ijm@i8LoKXArjC9@@2fYSeLA~`?F-9}>_lR6^bV6~+!CvVK^PIwOPl9%<&P%$LmidJ"
    "Fh7B2D@Gu&6-^POG*6{PEm$X+)V*{~+VYUm2P@3#$S|su<A+oT;5Fqs%M3CVj?@|@ynGqBkzRZ4$S00Q3Y|2vAXD!sli4`WjH6+LE*ECW=W{ah"
    "+l_WS_v#4p@N5{+GN|DJJjC2duvB<Y*p&47?e>ccKt)!m49r(vSsU265!^ux{brFfZE%Q!&!hw`C_m%G9ZL^gq?2|?07xl-Z6$d<2wTqg5SQk@"
    "*x3YSIC5+*R<kK#PEZZHHPOG5U!kULNFEl=`24h>$1K>(+PGd;xv09qrOCyAwIg}^2MTDVjl=tHfATZL;S=vafZx3l2HLX+1<F(U=X@M-=*n@&"
    "CaZYH4+KTvvOQ2La^t2e`?NbKC&z>GmS;}Zyzwe43T|Ea1VQrd1;lEv=avfc+|soGZey-UrH3nmJWoQJAQdS4w9udLF;c;q58!ed2xS)4=tkBC"
    "#wEzZY|CxjY=L<5Z`<5Aqab`D^Koea{+Rplr3W@{^HUzFN&NdHy=OKu>J=0$cI9*yc<A*fcDIX;$!!G_hkOgW3D`<W{pl`SLg#QZ=E|zWk|myX"
    "D0fRZKHSO;+|@VjrSJSvQZf;IS4#>#`1X70FHt6+G%z|e+cyHMM>%k`^(Qr+w5Vc%jArt1xYP9QjCr;PlPA}tms=?0jrcP?ktD>A&$L;%X@J^l"
    "fwj-21i((6*zc^J`m*q<=QuMcoS-ZT=dE#8Gi?dfbAj=KO9f_<w5?iyascbcy}X_G22zBKqQu{1lr6;o1XA3D)v&HzjFVuj%m)V`y^p$Bya<qv"
    ";+)}H?Q?RzzgzDa{<~aCOs!pp9um5`>ZV1hd#IAJ9j;(afh6YJ|4(KS`Kcj3<#r4$bHS_aMxb}vo8dgCXaGb+INTFMQg;_V9#kw1G9UW=o8N4o"
    "xyI9llmHg;9#Uw#FWc4}AbCupe&-1v+gi5V0S?kN@J$Z8mb(+N{eL7rD(i+(^C4s;S78#h&|#27Cl~`aP_a8J5zP3t%!UX?o{shu>9R1WIyIwP"
    "te#AV{UO0utV}+fpwE#PVPDxQha!p5a*m@kAG%r*zcx%h(#&c}9ZrBBNnht~>%Pu+K;lSw1k#}HsZEND0$6tGzb38Fe~mbU3zYI-H}abig6V+v"
    "hUZPE_aBexLK$P~2E~tdeP>qf@(Ov+XlICzhsps<t9C;LaBir_wQj9NI%`R|piyc(q!dxj`nWayI(f#De&~yl7OLGK$G5)eM9blpU9#q4@)~bK"
    "ejvXYhD?-BkE7HnB|z{9<2(dGX5a52K@g|IlPrK&YhpX}AA6QE<OKe9w~}|RQw}w*(UO)dEMC{5TkWfDzkrvD+b%^<n;8*qXxdub_GCEB*Bd^H"
    "HjIU)FcR3N1$de+XJ5tPD^*DhTOIhrTd0`C09m*%wg^`l5)ii~2cDZ=O3E{GG-j<{%4>rvetL%B{q3ZMgV4tILzx_N9NI&q1*Oi`?9f8SKS=5&"
    "m;JnU6IXJAq*Zt`ThQ3~E&m~H^S%iF_zsqU7L?8A{R4dRY6wHU)kk2Y9`;aueVPm#*k7e^M}agY3~O2#EX+t|@7WCa9!uH_9a@ZkG(|!2{O#`T"
    "2HbqIXE(iKt}5`NG5Q!wGU9_{?itAjw>70teZlj7ZIG%LV+on`770#UCbZ~>$C<`s+)MMU9&0Vn)=0gwD@Vq1(8j)L;$5^^=^Vc7b-pdQ+FGL0"
    "Bu4Qb+`khbx>Jg>m?eF)`hYCe*~wRw3A9W>-W&(3`~jCw8bVScFpUCyLNv3B4HWqKcyeKL|3c+N2=I_VQFlZ~w251eq)?TFCLHcWBCUS-(bOp^"
    "ixriFMhHA|7UDzrK}$pv$X*WF5;=^j4O@A-a?9#$<OUD53shW7lFEAj9}|&~u;PvkVOy)co&S;gPa)hZS;u>SEf1y`Zkrl4VjB%hJRe_6w}S-V"
    "x=WQ_AUH$Gn<CV}g2WN62Tzd?t`+WN%r+1Ut`z^P%0>E>V`C^fh(ug5=qcl6Mi^3-d3}(h-wNV}OpWLVbqytpJL~#>@-t}dK6?&mPwM)X^AHyz"
    "<U74S%VR|9t(Jox0gq+b44}Z*RjU#{kSP=^SbeoLv;iQdNL#$ujA}?~)1xp5!sNDpB#ZWd8v^?xylt;?@|vVuY4&!I0=yxcn0shPT&pdHAzgB*"
    "M&@r>@+`k=PdX${y8T?zkHxvOdBB<AUR!l(gjFt9&#gI7Tls`<DSyrc5SqTa0sz5|e<8i=pO8_7;jcyDb|QaGRgfM8^-u@6`?vY5y~!oc8>|Ae"
    "p-^bURYQJQ?nhL-fTC;}BiogCgYl5zS-LJhmxJwORtk-x<>xT;lIq>D99|>P9>3oth*JV?svKih?J3T3F9d1j5R3n8Fk(AN6#Aq>>bx{WUND!3"
    "{|DKs!nN>8aQz|)r2sZfx2&y2r!~;jJT2}s6S1fb<7NIdF9?mSpg!GNxs#l=Gz&1$3N`Jst+n2_40{fwz{~-T=^mw3+{IGGJEmv{%r?YP?J5te"
    "*DU5~nfD&r3x!-qoX!J2@5(2YAu9}SLmbmaD<SYoeI_Gi_>>=zlco0wUa%yD;Z?VC4~4oCvqoH-M)Xqk1v2;7$4tTgPj<C=`}@D0_h>CGTK^hT"
    "Ui68hytPhSz{Rps9xO*~(RlrgO=1ICp+a0e=Ejvtp(NdA7`7%u^m1#!M!|`i+OIdj<3D1`m%-d(bi3kTZVw~Xx%EC5A3mVA__i1ZbxClwpa+?P"
    "C%VNa<Om5<l=HJHQ>BQr5*k~QlqvKa*B;ea-<v^_>J`A$MNlh*z1j)KYuc^_CsVTPi&os-t6GHfv<N{uZ1DOC+MFiH^?!5oiWYn!ec{${Dal?O"
    "2n0{bO85^gZ}`AAJ(!^>P0{f`PRzBgzVXJff2lY7H=Za!={V@<kd%tH;5`~AH3v_l4H6{3+to#50c-I)1-P;Kha?(H5_7%7>I#aia-tN_00`bv"
    "S-Ur=tVlnZ6DQ{TmRZP7yB13PwXNOngTKlX;cH+sC>c$+;Mi}VB%G&E(zDGgpRMsNq<xVBMb^?Wq#FFtu6~edO8y>xrhFZy{e)uEBT%=1578bP"
    "5i?I$AUyHzq{QH@g<v`~|BXYabP;}X*dm~fXXvLUrh%LeD6m%N>eTnDViq@%C#LNztkoAT1|#&Lr%?gR>Q4=Y1}f_bL{jgtKC?+Ai<`@<^tHzM"
    ")#1*GX$JB?&jpg8CUGq4H0R^QJ;J11t(0|BqsydbYJVXoq9sYyf~Yl6m)SX8Mmyr3Z|&PgQ?)qzF1Wa(S?>9(Wsp>IcFFs8#%KcrLJUNc4?~cu"
    "EV)O5*x{f}B`}O4+nb%}V1O*-j}+f<XK3v)3ylHvX-*>ugYA0H%zFSGHmkWBn8!)~Ly?y<6|v^#r_d+Z7;kjQ5>0j@Rm}p43=}C7$sTfKNHiJ!"
    "UV$5Kf1Mg0Df<oy<0@n%V1Bg2ggxQ<sfnRs=uJl!CauPRG1Si!;=^+I^2#5;@ZMq?C|fR932Gug$zf+Fp4jW{4>W}H;IR0<{-}4{Gt8z4WCdD?"
    "+ptHBi{J1WgWLY+pDv5ijq<CeMBRNsr@gz{=lP!M9*uKAVPK`dM|tb{XYdyb)k%<XN~Y`;7s8}C&>WPNzcu}P<Cmt2DM{Z?B;LL9g2Y^koUCa>"
    "mS}fC<_`25?oofR!kSZK8@*(NPVt__5b-lR<`Nq+*q*gHS^H2eRAqJFV0k0x7i4M0JOgv6sq@QWBspx?i*PLVl5tkZ7E9jXpk3Dx1TN2jwviRW"
    "RUM$fAU5lmx}>zLGoo>u#hf)>K+i=@G|;@6SVDo{7^wegg&sI9qN#B&_H{F{T8Zg;MIf)gnJ8MNHV`_w41SwHE>cs1XiAv0iDFO(X>N~tr=h>F"
    "WMiW{Ea94lg!|lYGLrJ?=TEC=VXm5aIJ+tP*hsFS+m^yN<l>zPM<f!Vhh0-xCS;_&{1L$}@DyAT0C?IaD2u*1dWxDHrmvbywqGw=$Xk6Bz7%uo"
    "=P{;?kU8<8lYlSp_W@TG?G?O7Qma@u9_h|KbgbJ3;6=gtn^%6cMgZr5UG)g#C(=Lqo&3F7s8a|-cFHJJgCw21JCkie-OVPb;ZqXvwElBc*Xt~U"
    "<5CKL9zeRB=bZ8u`3_R>)dt|0?~;NR>!@*XSv3+`A3~oQWs3<xu{ZH(o9}uICabD4GY+>r#;S)IMT32{eInv_nqoRV-T!MJo~$VDP@$g`MkB}j"
    "1>>fMp}D0!Lzi@>LKg|&S-4Uo3B=p2g9_h7uYjnoqnZ22&xg+DTY|$Sg>Q@8HQEGT@%)^a(%bvQUNoVUPXjTzLbWwyDF4agwJS&9(6*5nvGlK?"
    "F|qx-202&p2Qrchw`Of0<X0&hBbMt5=mz7>`K&sH1ALl=x>-DMl9Q=a&J*vQ7Jvr8qJlw1YXqp9$^c@ds4CPljPy{*_)OInmO7f64ov#J?*$kz"
    "MpDB3dJ}EnAqvFj9I}m$mQ)&hH7ZD7C3AMxcA<~Mtih4D$${gjcu=%xaozR=Ja2}Z<mSt*0el^FNYWutUKpx-9UD8_@Sb^@gAnbw!1SQG-b|Re"
    "RONv_d_x_D3l#`X#&GE=7Ho(&<QDz_D3sxrJA^9$X*p1V1>3ayrNc6?5Jpdd$CZUn#?SK6PGu0csmQi_gH=cH1bc|AOSH~txx+^hd3RKpwLr**"
    "2pK?*P4k|#o<X|6FiMujAx`|_8UM7!Sh3tJS}Y{NQSUcnq_*>JCw;1~$J{R^!U?83f5m(1LBtve*Krf>E4X-*@v#+M(zp|8tWKM+gy)%Q74xt*"
    "w0HwLPeJ;)y2WCKbUrK>gIMH&cEM22ZJ|VM9Eet+w$6@+NhG6M+=3t%T};$cmu-CFdXX!2D6P*LLjatLJ=P3gQuemw?Hu1ngO}cP;%{$vcinVJ"
    "@FwzpV3lMbaFshtXAZbw%6~vbpg0jx`rJf@*kdYlxi?r;U%Vdsww!4hZIm2Ra-yDsrzliat~we2crzSk31~{}`{I8*|210dCV=}}u5nISXu1RC"
    "rde~b2o0hH@9!KK*86@evI39u+zE3a7oDQk3Z~aoq7BRp9gtk`y-&l7{83!ItYPopE&mhkzNC_aj?5Py#0hS`60rWsa*rzLd6NaAr|%J2HY`Nf"
    "^H|u=JC_6hhKa2t9!|7ktRW|?IPSh%((4Y2z&&9>L59rkm$|mh8EbHwgI}{_jka@@(@E&c)FCPBV(9?8V%q0+|Lm)@xM}7@?pkr1PcA4yM6^YL"
    "L~#r&0|`_v-`DjyVx*(9=Of*jpJXEJGTJX)InaT(v$K>f5%g0KzL$Xx!A$2+p^4YO7rf2m5pgz~+2*HltEIg<AT<t{+{qmOVDKfB`gY||`?`+C"
    "Tbh!3thX^d=!z73Y$6D;t^q+wW8&d7#O#P+A%{9g0XzMz0~jte*li;+P8^_sOs8S&7EimgPgPpc-}&|lEM(5b$3I<CW|KYmv3z~kV(AYHA#JFW"
    "poeR^dO3XItT@!~=3r+WeKCWmXRzLK_*JqGU^&vxV+>H_OsZJB*+;IFjF7JK(t?gMh3A`DkFI;9M!YD?(%{y3YS1VKu;!YpiC3to=8DBIyBoVV"
    "86{J_;x}RZf@pAKLX}gc)i_r&8ii040p$qu--m*?Gn`dqd_LF0C^l^<6xo$=hWi4~`duuB7*&v{G7i#-$X+Z$<+qSz*jNau?Pn-AjXd7o@}Ei)"
    "9BG>+gguwnwjR6>7s=DAYL)O*4II%tuSs@T0t4g6i4%*=#@YX#UHrp?4Nj1=zL{iEw|uZ&y7LqB*rM}WIdNisWcYt*b|epP4TVP&-c?8eQsO4)"
    "&iC`{{x$-QY`)r4iI2(;R~~7CV2txznm;+ZK+A455iDc48A70sL58bk-|2B>MS^Okhyma*vWsdh{;4-gKd^LKa(v=-A`_)wpdBv4uaNA|x>!2w"
    "`y2)H;Oge&&B?>1H$;v>m)m|tHbJAj1xoGM|8T!!9dp{&lga6f@wH`EnrB%HWob-EJJj-iGp!Zd*CC<$1oCy=G$Y8HnnG4VZJ3N`%Jn<qNqP%R"
    "-1N@h;B^8@<}vTY>9ey0-|Wo=p{-yalw&4t!c7hG;}EERgc0S?Mh9Q%CRMQ?$?+aSN*KSSx?c;EQf9(IRK9q=EQcpLWP98`_}5Y+*m2|a%FA+p"
    "<efK#(G%`-A>JO<c@UQS?7x%;DVFIvNp;ksXNYNFX;@h83~=^N?^>NJRYkhcWGfYyz}KqC0^@v-i`&jvl@>I%dYPiCfME1x1|Ff*3?CGj36j`D"
    "lS-R1njK{<)@DrPR-3g)*9mStD<uFN%?DiZMzEPe$veS-{mzTik24j_K)EsqpQRIJX+F_$&3^TXNnA??yR+FxS<CAhmF6qI+1*~CiOb>Jyo}C{"
    "+Iq%ii;^DQ)$$VR63qlz7ZEz+wPKmqvA-N?Ur;{He5VkLzeq$rN9?QJfFevM;EEi2|J)qS66jz^+i<*<Py}6bBwu}?d+@h?jHtV2WxVO;`e)r&"
    "i}<*zn*2HA_?zifcL_EQXXtzR3XJp|dgD;isV}AUOs&F~lA>u7yI8%}h*1+2oKflgT0=x%;-yuIx~}*G+28(eSZumP7#G>@XK2SzOh*X?Ftj()"
    "f92j>UedM`u-<gtozC#d*@XdJy-}qxwy!<B6EC}%PFIdKct-{(Dp2{S(2YeP>mU<+TuKOQfPXqnaiJQ3#M)F=qJ)Rq5KFI%gb--%Wi%ybTMfG!"
    "6{{D!XU)IZ6hVOW9!ba4%)}J31_jJZ3rP#bz#h%oeeVD+VkhUPdiNdeBL(>3-srN8eTV=OK!dGdi5M~e$H>VZ{=%<o&oi`L4h8eAEB95rgVJ&;"
    "dSEtjnt{p`<DAfWbBy2rEnf$&pD2siMK%DWa=iz0Ja9n#`iOaCvJcblMyaJdd|HFh7_Km43XAKobVLBF0wL-Ms97C<VgcCqj?yp%`q~&J+I_!u"
    "22pGo&km1_VOatHJ~vioF-MxJf$J5j?6HGB_<qxM>3}to!#75bYhVi~UT{|ZJzFc~8B9zbIEM0i`ROd>Ez}OL+c9u5O)m-SygH<#70TLwyUXR4"
    "{akk`^I#Gk(2cjHv}N%gx9M(ok2wS%BAV-~UP`O?R-hu$Tu8&r6NG{l-wA?<rB!7cu$IYti_CUteJ*(p$i{8D0GET<DxI-qObFl_0s9$Y>2=WJ"
    ">8`W^GiC)Y^1HYY-pFpK)L^;15linid<1u@GtMD|71X!V(@HP~J0hsV`9(-GD{TtbpFCBVnjPnnquDm;dI+&;x-(42w>cMqH?<oHctS^M-Frxn"
    "#l{ONHr=-FSo4LgpwI~#zny9t_VS)I!C7aP)y6p*N8Mx+nWOiN*C&$;fd`*VsuBJ%Zvi+M1pnj%@jgqfm=#>LfZzieQvRBno}>u|syE>bydW*("
    "25F`seZj7?*&46ys1JvH$PvFgM{v|Z$=@?ia7{xj!~8x-2!h;nKEdCXoeZ^)Zvf_Q6qXdZ#GMr9a{SydBx7{mg@t9{B~LjWm15|m?~*i<_NbL$"
    "9v+OpFM3F~?ieY_$N<zj9%9XfB*RurnOH2olymvo;%W%sE7>%7Lz+`)SRtW@(gfLbfiL4sk=o~RMg5egf~C7yavmjczFh3)%1wD}ekI_C8x<lf"
    "46(!OL-?8`&{=BY{L?(?EgDZjC$w~AwJL$ux?_#DEKv#*XvB`z_&^lvO0H0`A7`2;$B)$hD3bkEo{!!!D#KX$a5R#N+8A<b(rq{DO*{AFr>P~!"
    "?Y}pPIAwE0);#rm4@RgU9c|kfHl|G9EglpT{wpcM+b&LZwt#t$h?Z3m>{gv)nrp#PTq$OEH<w~)o+wFW^@$?Z60oH9O4T<PF0+5+Z9T*9N%tq("
    "5=#(o-kAj8tnC@J-6h8nG|2Jip~jfUdlciafmZAVYDoce(Gk0FY2h=JgA;gR>-j+FV4iG!Ml``QKpUST!*&^rq2pvTBPlKQZ}0>cbzbUxQn@C6"
    ">HU^EJH05W6#Ku69#XWaPN2EKc!NTW&5`Q<H?U@?ilKTwePc)lx|Iih9w_xU)kWi4{djEezRMX7zunl2>=#)%nA~SdKvp=g0r4-_t@^kD6^<jo"
    "z{YUUXG`V&3TIYD&SJ7swV!%*xpsvB$+PYW<!F!25+Q^5NkqB;c_X|vwkO_bjndH|y|pBZ7bC^fi&APW?7B!a%z_IMQ<u$_Cp)IWKZtac8}fTS"
    ">pkLChC~>f&4dB~$<|bWMl{Frn_Oc&{^(;!iN7T{C8*b%CzYPJo=k>##sMRJm?poclL>0)<*QgBAZxuf=9s8TA94{TsO+gHp<de#VKm5%AX)WV"
    "xVvZ|0mC2)qaGG?o@?T9KO8OAs#fJ<)v%oL=(Ou^mUU5*=6_~pGY_G|?wDrD-h&{IKD^=ce9^QfOO^Bkd^Yp>9)qhL;d&fz(|pkI{$;6Hk*{30"
    "VIteWxBcHJ(eLGODbEZMp|GFBQ^FF>YyO6f;Uk8{zFT~8aG~qxbv4$FHwa6g%pi<B2)0l~)WP7jX|wY05Y^r$Y0TR=_LijbpXWE;hDz$OY1!mg"
    "r&dPs-GmwV=U;-(QqnMrF9tQ0z83q`<1+FGGZa!M9EfVq##06T=?;l=q9mwh5r#Ml<p7RgxD;A-jlw%VSiEtj9$S*Q*RfX28q<lX{AXMIc{NtP"
    "g{G7NIgJVGMx*9F$Y<W_mef=WuHo&VG3&KPWhKIwb|#O<T9d&X>p3aTXuzreS&=dDx}My9FN}xLANPn#15{6*jVSg>Wh?;Ak2RGJ7W?y+<hy4^"
    "AYn7Bg!HDyTQbMzw(7f2gipHC<$gO@_KaIVxI*6H2ENSFJpC(1e8XKrVw#us$5Vu&@p3+yq9qe+B~*BwkH$kK)+?dfD7o;iH%>(S#FC*&INg`E"
    ";jO(18Eg$;UlP6L5xpK7mJ~VYx1f+&!=kN?`JEil(yeFXtQuz?D^_C*Jht<95n==BmR^sd9{vGd%VrB^f3qgyxQ_9lr1#m>HvWehft%-mYq`6x"
    "tM)wtuEx@|<fZvoaPcAgWaN;9jaEXZ>rJ`mBT+xtV)$619HS^XcsQ-bAXs|TmEd5+w%BRe{bW;72zT|A#c2G3OG)M7Goez^%iYB6Ok7ic2`}*u"
    "3q+DfqG2qI1_y4YT?%(B@B4dwfzfDhen?${g;EyO%&s9Bt+Ihhy`uYrl7=7KVzInZuc)S(G8uFUe*x}QJ*wHq;ajA1`)uukummo)YnS7a-E%qi"
    "OoWA?3cOQeGGmor{jDRnh3tC6yn3!GphtF$GM_oL-iTySNCZ;G@Nj^a@lgrCU;v;H1$v!F_6JWis;N}oe)W0ABsU9(!X2mW-~LcHMsN^)vshkk"
    "-z6q6^FLjLImAuaJT6b-F&hw+son(xPJz3C3i&97S)oiqPbaw<t>&VVx?t07eJ%Uzq<i5Q|9UTz=*Qokzb&F@t)3LOyGYaLLcK^=Yx_^G(Prxe"
    "e3CR#qLiyyq)*uzHEqT$J^Ty%l;5hHp_z2G#B*NjlpP)Y4d&{_*5w3QADv4W7|Ng>PtRM~ydnf?7oON0Ro$uHsBp9uJV&Q`V~!vfmnt{uly!!("
    "3sZgIfyD#geCt_DOYicu8{>hJn6Rvc;K%;<U$vnCmB)UdoAD3KR6OZ0=_=t0`1C7X%UocIqeSrl);gdhAB<*DCt4RbK1EpYr{z{C$T~R~3=+V<"
    "IbZUToPLr5tuoAsZ>CA#<!G0tuym_Kl^-VjK%&B_)q-zn_8QA>zo+c++JO#ovJUB_>&d#-8nR3A)G3T!nM$;eV9X2w_|+gC9_FU&N-Y4K5~V2s"
    "RSf4(Pg&8*2`O|lwyseKbXBCT-FGd^$XMjvRKB!(K7u1@iJ24TD7ra@btMqQuLVo!<BKHeY=E<v_;C&#<yS1UaCvt?UTRoxqP(eF`<<%AJ@oT{"
    "eHtOTgi+codU&NU(}iM1hw+7fnj3#9?jD&L$uMvjfmviU3U|pV`&;SxPHS$&fyha<3OuzOE4NF;9ipwmrcgib-`bI+j(6#r{n5n!NNE;8?$apW"
    "fCV4DmIKl-N~$HACi;(I-=I;=q>W9jenK?U1E_Eb*lMA#*De9;uQ67<TADSVJ5VGwKVqGNW&P%3+{7+u?y6`yW{2?D6H2<O8hGMP*Tmq?f$t|B"
    "^hA`5M>ddDyLR&PSvP)`PKgM~54OaRwmhtCIr-lo=-Eugw$-hX`n6s9@dQmW#!jVSav8*riV~ERNDBm$tjX$wG*xEYPaVI(L`LsSsxIOM*b}V*"
    "F&ddzX!?<VjlhC2uXfTAKKQFX=~c0T#r)WWXpz^F*5ZIHY;JdaO1Il-Hd8K-b6n;7&kf1mKOZq6ibS&mr#Z5#viS<U5JS#&;QisEui#kR`iBe%"
    "#Ge+HFhevR3D+qH^8y7S1Mg<$rZk1n)=c2w{mX9Uxnu)g`&yI)h(*;ObgH&q#^m?OISS9c?A;4>lu01m(XK1MUZ#6Wsl8u*;<C-|P0%1hY7jVG"
    "Ay~+kJzZaDw1@E4-$(*9tj+?Z6EU9EqsR4`JX(mIiK;{)hk>Lk0^%tGE{;m=x5IhTXVpJPR9h>N*68AqqN2{gST4=9_a_t1>jw-J_^%o+Tjw32"
    "t>(KJOt4bW)2Ks+?N=(>Ke$p*uL17m+sZWQ2T-g~x_F<Hn~6Mtkh;7ApUu)XQ{sGLLOq1^&jz#ZAD4IPX8qE=&Jm%t?8Iv~Rw@#iz#^Zuh=#>t"
    "@^&~5@Nab&S@7>p3+_QqKMY3SxVh{NvAO@EjRhFpm?UZCgm4Q77J-{UI_KU3WSQ#E43L(nvI7h1@`!1pCifkm){cbDih2WE8JHuT`N0l$N3<i+"
    "(}xL2-rw=VBMPy<{$z_jvF+2@0>Y5?l!RJ2s@}XRd$@5iAed(Vf4VVCjE37Tcc)GG)l;kYeZz>d))88B3a$4%pG&D@8c%Rrr9WSOXY!1h9pDVb"
    "z5B1%YQ!@21r?K(xkwrVty{T>*OM~?{Ug-lj^+%;q<|m;9Xz(>RZ|GgY7iK*mKsU0s42u>6>0eKm(J+hQO;AH&YozlY@lDcm4gu1TN3@eZ{tQZ"
    "dd@J_atCbNlm-+pFvV&?Pt<q6Sh!$$#3i80C@EGC?}Jkk(J+zLXxZTnQCMiI2w8vaky}UImJy4EOYB24`jQzi)E;}$!uicu55N!dd_r}(BTwbE"
    ")Ao@Nnc-`l>(yUs0g8`ci))oqMx+-4VH=x}CRhzfUKDFo3siE?xI=kn<a8@VmepLT%9^qAl32@$0uPyjymn^df0v{jCUvz!!APW(%g)eJH_O$B"
    "4_vS4O4&_W+h2B8_PSmq>5m=`op|Uzo}G|#w5UZvYRMV3$=+PhHCp0e&deiLl!lcD`zx9(-P|6$fB)A>$_!BlOHl(ZFU*a{6}AZ_at5{_Hv_|w"
    "A4ry%?tb|*D%X$Wtj0DANgK;941wdVJCC#?|Jtu4zqP%-DH;sQ!nCXBjX7bUU{g36rTa7|0!zQsE{v~YiD0hTfIPT;{6{ils-xqpiW)9F(gtre"
    ";8Z^(kM6;<oBp?j>o>Ri6KVHzY)A7}(8R7y$nP?_biJpiq)N*0Pn?7k4jUPhDAI*FHj>{9dAz1|7uQOlpf+^45#NwK)>v)0?h3Caui!16Qey>^"
    "_-w%G*TB8N*!q>v4#5BIN1h=PPd-k)w6n`Zog8Z0R;^*N!>6xyI!*2ir_w8^Os7>Zf9ZOB+mQkIj7m2?_v1@VI+!ct;Z4Osyz!(p!cFADos-jH"
    "d351n-?sS6hP#S3O^{Mdk}i2JBU`fKO^Scp!AcP^r0x8B>0oN|gjFLZWvajn-B9c_Qe?@Ct9l^(QYD6^{-pB#_g$SiWVQQzNJ0!!h;XOJdC!Jr"
    "P*s6quE<<Ywz5zy7Ixmj_v%KO=S_rI_q!ybTuV+k@OPmBRKKFJ7g$OF9LZ&w;6maHiK=^x^TrR#2+PRzM~HZ#5cDg#%!vqNA#89wu`Ov(PoZw!"
    "<}&G{@m61W)3H~6?`job=BM`?w%`0Kv(BIN0kdU8py-i#oT;!tLtT0ife;uH%KU9y_GM0fI4>iX7%)St_}&lzjeBI!ZVaP??~@w&a;5r;TP_(W"
    "@Zy$jil{$Nhu4;HT)P+<^B)#Y?NO^}j-XhHYidtnifcTv73D~Uz~F}3`EEen!f3<?N8oh}qUcb=)V`M=d6-%V+Jo_%>`<gm4p{*EmIR`uAmEtp"
    "?s-lk;Ni<fh+stUsBAg`YAxMMedfa^9v_wB7S$}OlMy0##~o)k5r#I*;N{X$GDCj=8I}4tKljz>k{@jDM`k=3L-HAM4;v8v8@B_XmeFE>S|Aax"
    "<<BVmu@g_K4Ct`suM%S2xlxSlM~LG&Dig13uSBEv+bgGn+%W4#nNbG#i_E!Rs)F@t*fNQ*zi8Z%yK<lNaH>Vd8(A$i0$|A85Ardg`5rVf1c9E4"
    "7Uy%9it&nse>c>q*=*b(VHHU_7(at!1n%jKubpsD|CjT}<-rUbr0ZZ2Vuv-~15gDxP!bTLY(bMQhc#N}`LA*yU!e+POfufE0jPMlYSw2ffX2nw"
    "r+WKQt5w!qIjB~-2cEz~1VYv7K!lcMij%ztoHSmUP7STIAF=V}9h9(B&|R3T24+Cjtd_+x{=UUwV9$YHBBMY0u(dAjH6a2G(zH29_*MAh3awH}"
    "kW?rX#b}@6dwQZfTsN>oWu_5Km#Qy_3m1pjATW^6GYfg}cMrkVU6Woh9~BwiiZ*tb?CPjd$yfUhmKDul#q|<TOqg3qn;L8rJ~Ej0-2v`ApyFc3"
    "%^~(VzCWw<HWLcm1c5nc<;~*FAmu<D$H_;Lxh#VWX!Pe^Bt_={BWv>iiHqeshKc7hkr7NpJjv$vlj#hJ*}Z_x-bmDVw50(TXWW;SIrUWhAO*sX"
    ")9~`i35_EYU)CR<=m>Xxuq|iYKbK}dW80GL+uqaF==@(hfBpEHJodIj5N8zlC^GnR_$anuUrMvI%*TO0Lw%-E$&kVt;J{Ps0zkfD1g6tzXOSS$"
    "G+*Bo>;gL+U5~XE`80c_NAVFAViVmG_K7k*o$rZ7rjiUC;!)J>5jC?#82vq{Vd@P=_Sc^7gIbfGW%#h7MbF3cL`}^%bXtkOT^K8xf>C82>y^7@"
    "lkTj;sx=0{nt!T359%kd?{6q+c*;rB+BT(O%;230dkS1^p(J4fH7t|QJLc%WbTsp8|C8@((nIqyHi)@f*7p|RFV@QA%s563l}OEnJHN^#r>j1T"
    "&XYOEVW&k|rGPV-&_;<&&h9<x1R@y^2yma44pci>HJb(;K3^A$W1CN|u+Wb6BZc4HBrulpugqbIfNv-e)_FzR)HECpmJqh=PJP0|2U9H96~vuV"
    "KNj00oT0+r>AVkY<;I_5sqzCAd93SJ2Fgfp%C4?Uma!tfKTEruN@&3jjXD=POFC%9idV$b=|^D^85fZ5n4*5=?`NUZ0v6BVkEzf|fk58u6jlxX"
    "iSo1eTl13K2Ai`QDIH2m{ymf!pNUANH#1Ug7uJvRsffz`jTCP3c+Lyh@&X%Oqww&K6_vW}1AMdEJlX3OSDh~x)l=e7^p+OAxbkt~_Ua$4iy3)Y"
    "Gzt9JsT#G~sI_rItgtu7=DDD2!0yF>(!|Scb+HiR4v3fK3Fs*u5(0w9#j>APp#)J9os%joxNm9MV6$kKCyzD438Vf2QJaDBs5<|Iv<ebWq-1j*"
    "=3O8%Wi0^DMxXVqPnTkvMKigo|GG;<iAr`5SpI82V)dBw=Y@-9F!|{n@e2+wA0QF{lrWA44Y@o*!uTGdhRsY<a6WKYdo{P>$I7Z<rh8mh2+z^7"
    "7(H!aX#*wrhpS~j1Qo_fYoGquOyZrH!+&(O*lBQ!i)BILq4Q%|fC>X(tmPN-(qFi$V#3=lO;Z>k)!WIu8az8P4nkFWyHSBEfp4<Ki8nC_&I{8="
    "Y`V?%bdHtF9=VHM1HyDq!is`MbwEQNL4c1mWB60K<j@h9n8$pr@wm%$wDlJ1&^D^9LABRcyJv<sznl7Z_WSNUykE=kEW-}D`TbGyGS-szmY)2*"
    "%XN;lbQI2|<jtnQ9f+H|W7$gv1o)T{|371%bU3ku=pcemnfPXL5Y5={P>zR{kaO#T2X;7(Y(VrOD{u1y+y@UfNO!&k*`U{rb&1`)`$ZUR%l&9)"
    "(1DtrQdCTg7ZqztnufA5giF^8YWdC+)!<N}4w{96AOv|K)tA&j+6d0mYB=nl__0l{)7_!m`Qwi@V3pBfWO3cw(WWDvBh?L~3eAvz+umuEDQXz2"
    "QLdvZUxg&yr=zN0sLjySKW-*1H%Hk8{?<CC_bvLw8(pz(LmFveqT}HSd6R)3B}R{DY*QkLP;7OD?9L5SUy*>l5z0rBO-ct_#Y2y#Gg@T`vlxQ2"
    ";0h|<^1)Sw-FIlhj0%fDdQ?J3?<a`L_vT1#S2_GTa2lKUJPaOY!ec5v1U|cyXr-obRnr>B(MTE#Hr_MxX8W55-JgFEBE!lFij=dUHMwVRjZWeO"
    "^>%ticDf<JqU3SA*s1vN?;f#eG!-4_Zo^Fh8ebG3Z*}c%y$2^!Qn*&d%0OG(@qGImyLPCtP|FhW1&POie_3I(kbfJbSbfXg?KEQ&-j3~0-_TtF"
    "Tjd=Q^ga3Jz70ap3@-?MR`&44iR+)fjQi`U^i~)%(2^KeOI$#ro^&4_@|xq4x|n7ss%AZ2h6#<A2--+qE{D?zQ`arY*RD|i(XS9BJ7B?Zzc$@r"
    "ZdsMdfig8t-(T;@uehhEJaGgaC&gjw<@Psd#u}&y7G=HE{In1vmC^!3xgn*p-*#)vG-zxN_oS<H7Zm)e5Vc6jcSM18K|@sG4p}(@WMj_nhtwsA"
    "ckesPx*MCE59AP&-`3-Ni+C{`>!SRDV3+ag*&eco2Fh%sk?ovsSg;k6Bv>Q5Z4ci&iYRo`9|pbG!7z+hkm0|LFR1=!hPLwF$mg^H&jEGyevj%E"
    "g_et7x%c`HEgX0so?(+KECDz`!u%IargOpFrd$k>_)OQ8LN{Wy+N?Mz**vZ;F}j?Vxa9zTBeLbTnG~L2b8Ce*=7_?WGv<xxru0uRNipQrrnX+3"
    "Um6w}DDxpKSh7>j*{$NnR!DJRL?{Z$8rRw5<S;p@86r1MevAYtT%*{@MCI+XVj`Be8&ng!{+97=r}l=$Jl=t9E7eel6xSo%s<~+()WLkiV0$_w"
    "rdBUH?fq1?@^9n~6AlY4%xD@@!4yv{T|d3}>*J-AceQfUu02*(Kmn`~=#-Pg8cD!)L4@ph4Lq<h(I;qpLCPLmx+i`mXfm%8?eoEh`rBt|YfXp<"
    "*=Q+bDVSDKu^@NQY<KAzEEI?`QeOvb3=KB+Sg3bJtn+pz&ihS`{a#-m?`h%P3ywh(;STG_O{RR>#y@&tX={L6MapMrCYw)TEUJeG$W2rkaD{-W"
    "$fz>BNipAv+p2^eOpSMS7nP|q)%HgXJej_~6+Os;!Ke$RFa7&WY>Yd1iMjJ3!wO?+-bRIqa7|<M;6+I%KH)BrW!05MBx})NS|64Wa95%>PCYU-"
    "(6^JUrGtgH%>gD#PI`h~OVZS0{BXV$jWYh-+NsK9mN1~1XBU-uc#GIuZXm>R^KOzbauK~)Qf)S(Fn*@u`CjMd*v|Yy>z^gKf~_C9h_vxB9g7({"
    ";!7L2iy&W&`vOr>yQzgOR@IZmUBzu_Q~HfG@;&40pDglqu;?MBeyI~+ZK%1igTz}~=s<)Ju{^c5<O)rvd8G-?pTMd*zo-8)D<q)j6w^}9Pwyhd"
    "8wI01$pdl=qe@IWXqF||;4iDjiqjx&2~*DJV_Q-%wrb|h0Db{fK|oN*8Se@+V$JsH0n9wv1diNu-9^X+=M7xA+vi<qlGrJMfG+;sO7}F)s=iLk"
    "UFceWS!8Y0=9E&drH&}^f8)BHk2H-SI3wdED7-mW{(kCHm89u0Ys=GT35By+5&8KmsB)UZeM@0wC0x(9dLbzdep$UvhUuygYH($_5FX#;;KUF?"
    "3v{*T7pM+f5P_Ss@Q~zJk#tM<>qR45>Eg{&HFRbX$1gwBK=5)UVh4C{eQ*T7Hh*b<aV8iS^zB$XPA%wfyVNXRX4G&U{PFR##$~PY2s%%I{Pq_0"
    "@hEkogO9io8Ss%S?<K|~CR2WSxj~5W1M~QeiIf@M`be{-17yR|5H9D<6OKLHfOzQ~DH^VRkd5m9{qDvcpM)NMkek#?cx6YtQGY;o!LW?anwmhz"
    "1^^*^`5}_?%=x9$_9bXI0AQaAFfvHQF(H5C|5qzl5K9QPg|;R1XvyeOZZ$OcmZ&#=6+lDlH}s4-T3HulmeH$@L<=hC;?)y-d6938mzf~*^Gb$f"
    "c}|yT3KIEyieF@M!@;i{WQc7?#N1=?>(qvLA+9r^J|7j0Cv<>Dj=g1h#yh-i(Cf89xZjEPU|B>H-5qy?P5+_6B;!F8mVI_?a~$@E8Jc2M>bt|3"
    ")z}hc$HCy54jkkVMg>zLEjXCEn4qy+X~Uo2`c*8eKCNPnp%tS5!+2v7Xxrz1u{5Hl&gtvb2dDp!Us)N0`Q{u@br^3;${3A%bqX&qOat96s)^ud"
    "s}c_d-^)cd8wUf=qmYB=u^eM!x^zsM2*k(h4EZai!(BC|a$0feR^;;NGE{Lo#2_++*{b<iF<FN{*$<kPap!oPRa^_S;!v^IY+}K1-UAyaFU9Rd"
    "J4Y~W56ZfkPVHEenQ9UvBQH|FP9dZ&ZPOEa5wST=6JB#lDvyj!d2T7ZvVy#H2n{B293uU2$T`rW{{jpb0gM&3Y3H#40yHQ&FqQF$T>45_%D#$G"
    "yO98KX+*jVoDva(SWOqOyMXaUfSbd&HBlvlGM!a;>aTz=4@J|U2=jK)p+zVlc8-vG3#1UiUrFhEIy_H~7&`_)Odpok1J|v)KcqvyZ_zW3>ZJ~i"
    "P!?R?hgYn-blm-X@67NRm54e3?M>%@c?oy!aM>cD%rse~*K4aL-OYtFV|3I^b7Mtsx%SBEybT!f96fuOJ@Io1ZT|~?KUjO5F6Teyq_6-*;IW=n"
    "sqxD6aPEtJHADNTR>Nh3!5yQn%<jy^+Oz@0sF<pwk?@=KS8iXRT#n7)IvM+6+w5)M=%e5Yy~*g?WtkCaboA98#oi!M@miElO0$xfNAx)Ho+sQA"
    "2GNBqqJ^9yj8+c10Ifdng!9xY&+O+R-1c~^0Yo8KlzBfc&6&xs(GYg{TO{~z5C8-9b&az*DHG|^^2$R5`{>-!-C%yu0>wBQGb)`!Y{phfvc@Ia"
    "1S+^mSJ#!9l@%z<-3AFi0pPA5>4x(VCgyMHGGT~sc8ZN~b`y?)NfC3{q3yLTT6!YEaKr}jD0(g`7Lle#V4u-UF7<QiYtw}*e{{Z`Hp)8r%)&rV"
    "f0VwLcVmb_1b#24gGwa8(NFsAqs#{Pge@>!hn=XAw(}I*2q%EjE0Q`Hvkjzo6T7HBQ>a6mkH*kCgYhj~7)kcNy+g?qe<_DLU+I8F=j<!4{f38W"
    "`J_eKU2@aq5`~!8wWLhYRdniz6vTX|`9n#M8N2L?Qs4}471BIs(I-2nsU}3{?Id*}P&yMYs|_3tK;3GQZ%=QjE7805sm3*-+{jX>@(hC^uL}Uj"
    "vqoE#`DG}Et@Um+=iW^8r-b#bm9}myd;%32IV{hia(ObP*p^gSGbwPVxT(J|+HsXD%TYnA7kn8CLEH7bKW3C4ED3RgZraNC%AmB-_VxU)UjuC<"
    "HZLL>-Z{~t5P~ZCRD14*X=}LJyH*Dr&hd18^UJ6uQYD$`Lmc-N!BPX7yPE0Kcf<c}$*qW=J;~A!atK>kvsla1Yy;npSNcU?9oGX)%5MQGPo^Yy"
    ">&WLwe;2$m?EXiF^S1(&^x?G7AH}ZM9zLHJQ&&P_u2!dyb7|DBbjHz5{6zQn(qftUr=ajIJGP8Obhp1-(HkyWw(1JaZ~LLZ2qEiKhc5>!48_Zj"
    ">(<fOrx0+7rTl(wgy~b14$fBOJorrK9&c|p(LGYlb_oo}H3~%7kX>Y1sNyOC{7A-S-LR^<6z;rV$i+#3>Exq<+qTc#Mjn-X0h7_7O=wM!zc}d0"
    "KRy`x<@hA}VL(Y34avy52KC7*#4RrL@Fwofskz&<S?|-hra9Qt1ZvB(6=uev+DI1jC5Nb2DvZ(8Pv%#ms9J#K!RU0!YLS%6<3$K^4Nkk3iI<cF"
    "hnwGiA>$sZy=M^pYpY5Kl8i(fS*+~oWrT1FxMOKT*uLDqU{|;-q0xlB>G2yb3R3<@1p6wLs^e~v4j#CZu|{IJiaU>f(;Flp#dqy(zi3$eAia&^"
    "F7jks@Jhis7mJ(U1A{WihLU~98^3ayt&w>u%;yHPUw#h&IY)`pT*{eorrv}*t&SJ6@hx`N|LJQr5$(wsPe4*<!1oc*lMi(}i8bL6lJm^CWPCc5"
    "aWqE}6VrrII<fCG2(NWo+uIG=9O>P;K?`7p7TXRK<}{B1%FQ%2vbsSyys$n<xWKr;pwcnUy4P%L7!vKJZh}50;Yegh?SAg`(C7*8bD)#DmA&7F"
    "e=+)dF|w-!a-XFrpvlb~9GnFf<Y!e;w7i<0``ItZu~Q>uBA&Zq&2T4Ztoi}1Fj`69OcgR6M!&$i+~sUouv8nj%7f=bBoP4?bj`m{O353Z_4uSJ"
    "qMS$z2`+7QIm-Q_X|7`JB-&QWkWH2SlmJai=+U&esAbV*T**-AcKdC|E(^V9B1Hr^2IW=vOV3ucrhyX>{IWU3R|fna&rNz-Ta2#1*t>OYeC$pp"
    "6^SClsbs%8x27`T5b^T}_jay=si=ZwB62CT>*sz?lECRJAL@Zm9xDT>4*ikJp&j@8=HEiuI&Pi>)GV(Bg<AWEuN=FDp#RaYOsE~Vp^k)_BoCLx"
    ">*T2`8(QJhT@G`IS*1!h-FdByt<l0UiCHeLvb3=sf2^Raf=M%$KgLre=<RFZho5!$=oW%PUBkC7^VQ8XJ#ZR=Rn7n08=_bfegL5J=Hxa2Wz(4i"
    "NrOISG0+Vew{_!H;>6?kMiGmr<li1ps>5?avE4bY)%TE^zvE;hjp^7%#K4qxYgq>GuHB+`?THqD-=Kcw{c!5<kcxhS$;Gu3Ey|a|fJui#MWr0Y"
    "kROf6k1icUvH+UbO?9}gasCVv7H2H12gdWVt%>QAxbg6waPiJgsZ_e4#!{V-X5u0`BgK@Fc$R3%z*%n!Mf)l0?0Iyqk&u3NC<0{>(GL|a?%DJ|"
    "`V5{l6^?gd)043|Z)~8AC!}&!nNT`e;$2axG(Urq8y}uD_^fPdzvyOMZ!${e-pC1RPUmfWEHJr6gYg0L%_qMZD${xs=d{x!j1VFFW%iFsUGu8J"
    "63ecoKnpv=r1E$;k`Fin_US|nJR6q17AdT7l%$VY4lV=6guSjGlZ>ecpum412_T<@v5`p$ip}Yvv?RqZ2@vLE-_R8VsnTpV(WRmst^^1xgEV_b"
    "q6hEgXDaX5cn-DjV={r4k9V9Uq^*o_x`%*=AoDULAu*P1pBURxm<^~D2X=q}-?CAcld+g<q6MFL_jI5n%PUGLkN>d~X?sdwEbtyg<1H?cwv~dn"
    "myVH-mD(Gs$<WQFMAh#o_Mx_ru4SANv{$vrkVbo}V6H+zYVBdg18+Eu7;9pOyy5t4HMenK;gl-T*Q%Zs<zu5$z>D*u$a<mFtRQiBp1(A0rN926"
    "cKYW68ILaYgir}D31_6WGn9)^9nK4HRmY?HT5MRIB9fI7iRF<JSJ6sV9f1Ue*#1eDgSQ{g_wUtLd<sgUOiv<&FUKuq(ycx@@gbd$plLf;)^i-}"
    "Kc%lLINP7p+?6!A3U2Hdjh4?IFs^X7zdXjYMzR}XbhTDu+mhBj#m+YrQEe?z?B?&Q6c&yXT4rkj&pCVRNWcI|NTQhhO8gB^X`G;qbq$3TZ8|hf"
    "*j&_5Xy&Prm32`%owcHJPwrOc;A1h5ZrSGn!O>9T<N&V9_-7znRbQ1wF^FK+IHN}qHC;V>P;tGEX9lpH?zTNm)x(-GvRo7mla7^PuY?k=)DsFh"
    "y4-jH%9~9oqLnlqH`m8pT?=qgMh(H?Q+t#98i|=ww$V};(eX*egq9XRhh75267Qq59ghU0lMz@<h-wO$78;U6GDWwmgX-WVXnJOnlu+C2R5N<5"
    "xPIx|+6h<xypK0rXm+=QCGsmohMl^ut#iQHTRmOPlhSXBEJ1V3gGI4t55$6vtXkuS8Uj@LeHWNvm5v40^7*<4#f9pRhR6U0R)K7*%Mr3tl3})+"
    "g>~loIaBUUNczK8F_BWU_B6LAc$0eTSwtuAD9!+1OLY0liCwYK4_?-Rx9CM*d0S0BwC=cjwR5`p$5v#lv>2v-=pe`_>)6%a_WMPb^BFMLc~+sY"
    "Yaw7~xTO>h$dBsg<#Vt<7mzpii0_*cBgTPrslT?ZvSO5YIl9@qF%PI9P$JjW`KN^8Fq}kvgB<!NK~z`h)jX~E7<b1<3WRVZqLnQV2@LXjyvy25"
    "d<ic{{b}oWMwto>A=Ti8fkt*o5Gd)u=(Lf&=nF^mmlqL)g&6j@HZ`tWp2T%Rj9)F}tLfHJ?ktmwNJPL3Cj%h#fOGf)Kmi4RBf1~u;#mVO*g8>$"
    "04n`~6_8Xk+gYLq_@bd==pMEP^FI5+^N@D2Sj0dstIyP-rI}P=d?Uumo+b0Af$0PI=l^JAFp0!JCW64XBfghjER6KmrtAp#D2t}A`p2O;Iy2nP"
    "U2i`DEofM)%^_+_{T0||_kwjSm6C8ZO~%6HMnm_%HehJ%5-uYSBbM1yjFVR78t}8oD8*ZXQ#KpA{2W$-i6rZN6a5tYdkCCmq#6udc1C*UY<vr2"
    "LskxZM_s)HVKN9>1^UScQVIVf+d_<QHZ3MxX`~w-Q&&TIBYSN7h1C(*$aE+|<*r#VJ341!>U2>b8UBtY6-iQ2njd#AZoU$6iX(1WQTt~Q?8X>q"
    "yruicR&)v`o*ao42(qx#_oshYlwME`t!OKrJk)!$`>GlRH-%2y5YJ^HKZPZ}tcci<@iz$p8=hY;<<9!<9_5Imch?f3+G@5aM$TjR4jfPC@IF}I"
    "ajv+OTILlem1+r1+FN;D{E6}tQVp57qIY`gkI<rAsOh0<{PG1NNqDjD3pfqx`bVSGnb4M<EC2)aT5)Gb5vYUrSGq4m(;jgNe0Dj;HgLpG-l9A="
    "$T7clkjsEXuGci<P#FkVAIIf!h`fqe<A7jJM@9&`TYw(C=bYqqWXAmZ#T7$UM2(%(?O*+C`hwzP>qNtW`4$yCa~c!U<L9)dG7`$7W~DbE;GS&t"
    "2QFU=z$Kl^)J*SyLh<IH>&DSL%nccgdE;id<CWpI{ae@jt@};TyNNJfk<`5Jh8-61YMovhczuB^0`1R6DNgo}p|>DZ@qkFiJ5*kQn49-LlqVNO"
    "?E&^7X7kk@OD6@dQPC_3x;VyXkHuE_@Vpo}W%7VSHml3~7VXz~RnbMp4^ZNb&jHUmz-wq7ZLMDFO~!gOj4gXTvSG0*MD;qh{L~Tu0MhcaM64KM"
    "{#3-Jut1pkO~5j)ibc)o*5oB%6(_v;$TfkXD0q6qC8;EG4=^zc##%O55{K-v%gLlMo(k~a<li1_5B2QgQ_}I?f(`$uKU&2fALqm!n`d+ni>jg6"
    "hkTc-W6)_<UX|=b9_CX2oeuiA1Jy3bVPn{&EN&~ILdD4a-$VdL*zbLQ4r&sK;IAbvJQ%hf2Xk(9v0h%%{IpOLOH~vg4MC@SSJ_&XcL;#T`G;0g"
    "C@xLs)M}BCV*rr!S7)3$k!Hc~ff~-3)8jloce%d#G*`pT*wWP8E+_vE52UDJ;EWf;+&&fE-1xzqw>JmPrj)(SkS^lb*H|G`+@sVO7nK2(i9pEo"
    "o^zWxRqIe(6~s~Em1I7T{6&>VC=qP}Z^9!1<Wb$!p&cje{O0C&>fzk|u;_Wbc=$OIQ(mr?JOy|@(NHcQK%}O~WkV?T(*;We0NbE<<pi=Uts*3{"
    "mk!_nAIc-xdZN(%(TM-#eGdsOv%$n=gXuHYC7ysl;Ydw9xM}8HA$@T_$Si+wNsi*r+8wSQRl>=krT*hc31V2La^mA74yJC3uX(i#AHLxee$N$R"
    "pE!-!UJNku7{z}yvI`;PRDefnx{sqhZ#q%Y*HXnpEz<(#0T|@!ZYQ;0kf(<^|FJjS&|P-ge;A;zrU}R8P;C^R-<+@69LB$?ZKE5@N&C!_aZMMZ"
    "?e^cz1KtfcZBx-+MX~Vai|jmpv}Z9_{o{$)DXG7silr5tv2|IXqowJ=n$eV!zGE5%8+z<FpqZ1w%bg4p_w8H~Xp3akr8Qq>MPRP38-jreR+W`t"
    "W7o}?wGHUUTBWLO&FldVr<N=e8(PaJGNWV6^JF~V10PU?Tk=&;A#D_0;%Lx<?BYD}H;}`>!PH8XP?loA&6R|5wOi&TaziZW(>)bz<UXnJ<dky}"
    "+x#c0#gqm0c|SGpY$hz2*i_kMa+>rf`GyA|x|^2Gn!KSWSrm|(=I(8+%f{QW1-m%PA<u{iV$_;H5=WJ;9Hd9a2jKjg@N==Cv#uG&bpp2_+UT9="
    "W)2b4LD6mz5q$VT7bLSnG!8t#P8jxeVub~ucN1RFzmEZJvc)5w^RnbK1>B-He0sGO9x!-2d!B?px}{VHgNC*}*JT$0)Ta5tSKPf@phTiPIEKmn"
    "u5bcvB=p{x5aq#AapHc8`QvGSb{dh^@efk&Pau#eIpf>bk|8f@UDalR9PZqn0_A!ofeM%wO~m?lQ}~Q&#JoH>?9KzPs)CrwVh#X}06YK7##G#2"
    "XLF494~>lBg6eNP^DXD`puyVnZqF&zz*{^6Nwk<TT(E0B@4K>4*$H>nPtGcx$l-01uF75$`iR-#dL^ruG*Z$jfPBkl5m(KGWkZ=dh#q6zt6B71"
    "=IU-QmZ`7^i5liDMhI9Bx+%wuEBt13oZQRA(Aw&22z>yxA=_0XDo0mcJD$-7O|{W{#3grnl+7A8xi6Q%%cq76;C>i~dhu~q*kn8o(Mq}hmDWNn"
    "G4%j17%u0Uu}?<{*+cw1T-6ooDe42O{Y_NMApuJ--Jz2rjYt2A>bKeG3_QcXGTkuS<>pu+XHqKhxNIa;fn*>S<$n@EvcwvU7F$$`Y%$bXY|<8r"
    "z|(hdbSy$T(5(J|<mZ<&x*6PJr&`~2UZaN7H)T~1=NZ-P-PC=}O+bH`-h>}|Ll)&{cIYOKT^}kp{3m|o%r^NTZw??aVDsQ}wc%oDC+c~vsqxjI"
    "XUk_y6_Qf2N>w7mJKHK15q45Z$J=sG;qO*5C@y;-xgKh`V~IWX?+^6Q5_evDSsE|Z+~UaCF4ia%L*aX$+FTuw9?3+K4t&D(XtozQ$yGi9$dtK5"
    "{R&s^j+tQDc86Jn;#@{cWY3-EY4lSxdiNDw7^Re{7ZA{ou5Go5m-`eA;cc&?DL=3aj&f(<R=)ZUb=2WBU!bR_YZzaQ{HyQNxv#@P6KmQz^MRP-"
    "T-5dD>hwlqY@-qt0+F6?oE{@Y0Rl1iUd1OgDXVk!!@SlMGNC$3KH8gXzXMp9kMutt*xYQeWJ`w%`M9uZ`8H%3!M@HSv{}mQWd3kTzB)_E#S2H4"
    "8Wx2Wo2NQJ3>JxVWPC_hXNyRJMC>q(2J8!kI%RA_rt*4CSj`#E9KDDrJ_4<<q>Qe)`0)=t>Xj$DtyOHaY732;A$2U+)wywsb3OXDm9kn$H!soZ"
    "cVcPqgdCYe@q(3Mt9qyb^$uKc49#-8o7Lq+C!l_82O{%*wF!_JDkWfpUPDm#cx#bkY_<*2)X<9aVz(=oEWKz@3=~GIPHzXbg6egk@LV5jx%dqK"
    "bSK(Z46HJw2F3WWh(JlGQz-d~8?7L7*1H^xN)(qxG^$Zvl5`2`mqCxc_&sUSmpHR86C~M$Y!U{PQV%(Z8A`-$#l*r>DO5Y1y3<5)ZD(9-N(R)@"
    "v#XYAtV92A;dM@AM50O0*87k+WmTV|-XBCdw7`bTFtseL6@KQYHg@&yU0mpz1?%7TTwUkTa0t_Ok^ee&+SE~uWG>V=FJo&M+#^8jsBs#V-a)Qx"
    "2JZ>#`=;jRIR2%G*Fbzn>pMI<8n=4>J+9p7#6oA5cjLq*6|s?$`)ksignmR$cOk;zCK;tq)2rTxaMkZc82i96Z@8Ipb0lL|8BGyifD*>rSDb&1"
    "cl(3}z8OHC*q%w*w8$=i>cp`-IcJpPBCrF8M(ye(AZ+(b{mb_NZfkXPOfnoPUzL1gyOza~0$cwu2NkN=EX~Ix_~lF6X<r2Yml5Dmow;C*FA^bZ"
    "F3GbJ>UjftWskxEl{Jq9btFemF|b1}mnTevbZ+>8(jmL0YGu+iZZFDMx&I>xtopx=WJ4z;%x6$QGGucK0jlJhYY+W3%eo5p-Jwpn@hRC7;V*oJ"
    ")SLXHD!2c21(b4Zd0>Os%MY6*x@Q{d>8|<CF-N-^7voO{aPAe(LS&zEJi0BZ*@ETO?qE)6g36J`Hdo$0Lr+tTv4~*|ll&g2$+%L(tj#dlzbm#="
    ">aNys7@AJ7%o*g1Byx3{;x5$LtIxxHly)tH#K^1gg5(E9yP52iO!@A=U%Y(j8cQIFH$`7u_QFXSE>A{1)Q9vRTcz#*-)B%NU8PI3=2Fkc&fe+-"
    "!LKG@i@IZb1v!~x`|~^YaOlVD=>I9u9TAe0uTZdsM6Jk3W9%e*TbL10Fa~KnaunA>rYtVkY6j11IotoXSbMO(2V#r@(FCkCAjOOSW2`?jVk=?T"
    "0vl26<y6e=^V4PxT}pfnzcE=Ynq3EroE@vjfpR&N*Iga*7kXW`K{u`JdeM_S3q3_9A0r+}@0sbs?4c>26l_Bt3tp_vnX4jrl7b{t$obH(V#6rz"
    "I{K~}o`{wF&H(Stj}B+Q-LWK2&iwJfHpbKq<fCQ=9SqaRM#x|T$ozWjzntJ#B_!w*Mdd@Z>k!E4%ww`e770CXj3Di>ECFOdlb^k&^GHACIxjA1"
    "_MAPNEIPp?5s;asAUQEKyB_tu-A3S;v6xFN=jBQZj<5fpuB;hnsdQru+&erdXXXy0g<u@V0E>9hqlEmOSTtfzQ*d8#y_Uw*wnwx0kMzQf>|Sfi"
    ";YaL~kXvOoHwuN7nh<`sukb3;{R+k)WM(lmGHg--T@w5#0(bAfHpHCTqHFh(L$L}H|J`HD0Qi?h;)@kD28eIjrqp9&#aGVyn_zd(q_oVA>q;?1"
    "3GfdZP*_w#_@tlU(ZY*0vD+;Ou0Ubx=77g5d@H7<?v0CavW)&W!qD}U2SVtp*i@JU=qjG{{5bKKkw+3-FfS|kRG}=D-!zT=+JA@Gi1pUj?Ype%"
    "yGUh4BG92_y8J4)el09m$rLqdi-%igV5l@Uq>PADsvZM(u<bFsk7}FF%q-W=#Ka)>u4A~i3vzteR@b}o26hA_9~T8mJjUm`1ZNCe0Sogh{}bG-"
    "(Qj8D7Hd;Q>{NLvaYN`_Pv)06v@!qsNMGY$Kup0o;|$sJ<_G>c2V)VTe%j&fXk>5%FPGwT_*!)<2R|iOhRubv()t1P3N(1(u~hLb=)B0lg?E_@"
    "F&Bi+YV6m-Qieqtxq0Xv9;n*~UWdVc8BI%<{w`?lwRnL;eub!)mOcZGg-N<?z7J#1kn5tjY{<BKD@}H%HBOMkzi>w;9x}bcK3GM9n9Mhw%2VkY"
    "q|}X`9zYRbD{dsFf(rV2U}vl_kzf|?=%H)|4tRrtef7cU$N@p$yi)r-h(6=Vrt#N=MWwVHB%g>rG(6wWm63PCVu<52EBJ$}P7?h#pf~;VX@3#m"
    ";`u<52hj#+F4R=0vLjLyxF3FX+pb^vke<Z)v|y>7tzVXf<DXxqJD&>1)`~P71`>D?-q_P(mk$~f$P2hI4Qqc`KODBq?{80|^BJ*kUn+Yl+CwUa"
    "mKoxg)RRL*b+aNH8;nMxwXHoOSJ%AF#_4q+WC2KecLh3Mo<Vxwd#ETxqHB&GLovBXGbuvL43fg<+($KT1Wfv<#$J1rSwnuF!8&<t3rX3pSrT>E"
    "PZCWLEim9NwAWs+gwRlGhHz<qI(1yQC~=H_7l+kroS)0!?AVM^ZuLpjHmGi^&ng2*LQpwV;;3bw3X`L{$*elw-|zcxSmybJl#A80QCNFigE*6O"
    "l?*OrWhFcwq9;qIg=X35ft3GC#z3x43{v0}dz0*fTsvS{8vQJp&ZnZQL;m|TY{anQp)e`Fe)SmW&NnFz*GdV`hhj*sx0C>vLnmK7!}@cR;+1{("
    "AIu@y&cHeo`zPJG7PoN(-ofiSR&1ma#rvkj`)_UT1=BP_7l2(f!GA^9gHlz?I+sd#zOc;ZSGw-{B=fJ<E{#|RGW+`EO$&U{k<<CR)%=lx>mP9S"
    "yOxH%q>cWJ-^<ORYcCbnH=x=a3rLllc*O}Z{EPF)VNp($LZcrGmhGqOWF!N@W|^Y>a3qtGYq(1uZ><nEy#RqA!C{jC1;IEVa}20o0}aC|1iGJy"
    "Xr<;@*v*OB&-jy6mi^JE@tf$WaDEE;!}0!!JeC!|N3}K0mh1+nePNB39DM;(=EMopmNdBH-I$zzxm2t!N3j(egasFI@N*VX-zw!n3?^=mfk~oJ"
    "qXEB!vGJ%xnY^ek?>AAK*=o1}EvlKi@}`peg-P=^vS?iIEz2*BGg3#`5ze2%gmGeWw{>^u6RGRJ`T>iXq3Tis5fJ*qq*0Y(^>DC0lKlkKvk7{v"
    "VQi2e3ul(Oc7rJ$5JMqKH)lGRoqt1)mK9zxty8pUg{<%oQ`ep}4y}`LX(bX*wxGm}aymyBBpdLNkaB+8g4WOqZm^Us$UOKH*Ht6`TK7dRh(SJT"
    "`iU9FlJ&9g=#N(oSUUP1a-}aMlo+snX|2V24FXl(=hh1Ic5v6Q0r1$*liE6V_}XwCjF&MDRu7KYTQzTJuPACT?tOCTI@m|wh=XM%CrAC?BTz?5"
    "p&=i*kov}u`|4uINl`eQGZ#)O-s{|2^zsR&XT;OslY(T{xTm~Nt0>zU<BuhmHY6Ck&io2t<ak*=e`J!P2Oc;{Ns+SB=5YA3P)DMA09Kyr3fO#^"
    "xao7H$SG|GGbJq^Ox9hSqpdTMAHp8I6eUir4;RiQ0?B89vX`M8>~z7Y@K*Xt8tKl+kWLmocJ%iu*AFEb0^ZKlbifph<b@%+EH`o3(WcX3EzBkh"
    "nMaNnK9-rGEf6@@e4gKBhlA4VxlKnD+i)yt9c1tUF0-8iFm@Ql@VHCy0xwg>PNM&%`JTgL!c{`)`{R(}8$$X!Tx><lQXS8Iv_Nw{(iOP#A47^%"
    ")8KAARuW-j;VGqyl%bLISxr^lBuhkgG_N*nQA2x?N`^!XtC1b2E9=cX+%JxaAG~-v4DqYM0&LHPf<_#~(cT!ZPqw$^d`eVM3*)mk5BcknOEkcA"
    "+FBw(dJ@mo^9f?`6!!ddf>JOA835OB!Phut1QlG<3=Nw(SIz-+WjC<Mxl-#hU_JRPt@Ow}9zD^z^xn@iAYL>{Mk5M&QCPaoo9Zzz&J}aE%39Va"
    "VJvqV<mo=eX^jg%h_d+b)0*x)fLo^)dMHv4mfH#|%ZSErQVVtP{W`_uj)c^$tg0dL&^vU)@vXy$h*%UTlnvt(sR;1Pbtd0s#ff0rl*KSWErW9Z"
    "4~Hg24JlapiXZPC06X77Ep{n2?aCk*&2Dbh8`>H_EDkjNci36c#mU&F7)KM-9_!FD0glErif!b*ka0zM(ak|%p3s>YkN;NG`R82#Q`O6N(_spx"
    "S)(3}vn0*`)rUqnZHS+-y)glGaL6ogftO!FeLt8mE~mufC4d@6V=i==R0@oZ;}~CIRU0pCtJ<&`YflQklt-$nZ3ur~*)PES9PtSew!TWu{%AET"
    "V|>&V#dg%urS;nF0vhBmcEA=5SZiPa3ZG*$8OdCq?pgqDrl$764w2o39qDfK2pCUUJz(JxbX;P$TFY@T9e;uo@fs#TGkhHm(IBM^-63VMyqj6H"
    "W+4ic>w8-Pcp>|FudXLv29#Rpx|oL4x+t-_snZlUoTTTzWd>@gkT75Wb9IN3A8V<<T7Aza6D1<E6S>Y9KRGpIwPiSP)xO$dP6)x(T7=y=;Bu|U"
    "wFv()3pl<sdP4U@^-*!U&reM~;8XaBmuIcOozw_)#OMR#3(J(EERq{@K1O_yOF+St_=6#PX{b*)Q~t^7=WFzMftOZ}B`o%nq>2O;!l+q0fn-AV"
    "YGMzJwv`T0>*rol3~!dyhJ^cPpZ=xyghNRJlz``8mC^`M4&QK*J7R~eLj<5zThPTLbTHzt4fwmgqh6K9E5Lf%;yAP-fXN2_Qn}6FnhU?TXsDr4"
    "B*SMdPK8Q}spx8a%o=o({uais`O|fn_Lo|H*qD<L$Jscs037e_m-fv}x59zjJ4UBPZRB23%YkgBb1=17fF5E@dF8!ZBYQ0u(b=_jv22;;Hb7Hj"
    "UEc<u(98&G<;8eg5a<>vC@47{MGzgoiSB^z&|#*%l0#VKu<cx>>&+>nj5RC6O{pZ%K2BqVFp}5c+KduqznZcLH90zh_|>sNEV#ls#je3u>XGLC"
    "LOs_z*}v*aNb0Wq+r4<iXKU=Dvrs<1<=}%O*{&GRCX_KNec}~#C-Fmi6<DaoKay@cz_HVOd`!`X|FwY!ar%j&Hg6b@KGS4<w}G8O(KA2glYeul"
    "{&Sn#NeFr(ic)(tREl7rs`djC6ylhgJ46>0ZGaI-oMYbnWnvuymU9=?E37EXtm1S9<v~`i2%z3%u|8{-5*v&F@YGa#j;x|BI;l3B_5y``kpRO<"
    "Gqv^>%pFX3qBT&FNxfrC?n0j;^B@W3lwo6vnRadY>?)$ud@bPB*ksiW^hskvg6_LPFI)~LdoO0_9_^K$2pXxMQq9F_3>>v$9KDA;2{*-q0}!7U"
    "J%#P>;?FGxP^oXxi~7tEpij_?>8@o_sBahkznb8eL94`Py0z9P>#T|(F?-7!={J86nZE)UC_?@ut9-3<Wy`4bu-{xdh|wQEG4(|077#4MpOc&X"
    "t~)CqOJ58zh7XL16>W;FwqxicRX#IWgG?ersyqJVSSm}%^July5LqrlU<{+S!RAc#m%JD%NSO|!(AyIUnVZQ);vZ4@>WtOq8=S5Osv6!rG@Y`C"
    "RMnpco0bA2Fm|vnf$u;EXm5s~3%I5J)bS6#71;=@vPa>U>wi~#&Wj-`=n%L-xyBM)mcvCBTm1v;>^jgn_5MjgQC734?I2F;-Tvw7C{j;Ni6onX"
    "9!a-+Gkj@uO=I)^tRaDpfA9e%$)o{T^$%y}Jv?x<H=faH(4u)wfDw2Feqy<U4}HvL+fuWX_q6U>$LTmDM>qI%C6*>m{m}Y|LJbl5#`J=Cs;z2c"
    "fcLyh%rqVdsG$PJlr+YTf88YVj`*<VGi2Q-)se)*AkVxQUS;xsd`vuE;in;-YaUU>K0UJC=aa%f=*V<%&iFIXWsJdTaPA~CrIXDgI9bA#i#O<G"
    "QV*!1S=#$Tn)iQZX&l5XX!+97)hSiqur>X7K&xnZu_#7;3vN!nLdIFJ3>t3r8TlCVce#J|55oU2ZzxZ;4S3j_O5MmIOC4RgKUl;T4zvu9ScswG"
    "`13qX=98@}ISyuHlIAn+eN1)&{X?6BN<;>Az?T5id^yC+)i@EEWWX7cG<Z7JM?Y*dLZvF-n}rVn`IEdsh(g)l_<0vxQAtxPkZ_PF9IKEBd%dcz"
    "yR%2{^R7Rd7st&g=X(XN&Ajojr)^=q7Q79CN@D!yea3mA%$>5YBFPJXLgNqJfM)*|1R0T|*+6wO(Ne5wsfQfbv!a2H|1tX1tm|`k1p^0nvar~o"
    "Uxn(Vr(Avs%NUC9pEa>V@D0@^IX3F*vr0+YPKV_U-(SxY<PLwWw_aqtmBMnPypkZ1wgzeV^f3frAZdyx>V%zSW-;)R`}ArZhGakjTCK>`$K{h4"
    "c|ldAh}xg^?Z04iVD|aV0tiGl#~2whze%o9u2*d6-Si~J0xHgAl079R!dzXeqHHO(mYzggM6f`@`D6Jc8dcESvFYs77)tH{#rz4_RUZxR3V|v="
    "!|DBp8WDnbW^_XXEW~PWZ0p#03W)Kb#=o}*kJlTL`y9ZpJ*i+`VvTAIV?ep~+T$E6Qli1d#$kA9(Mri|&1PNj)&gWIWWmU?acQ>QGUhno3=c6f"
    "VD;rP|Nm6#QRxY#<}*oRx{G41Y8U{+k^C*67#d|8t)DPi;YB0q`zE&}#LNo?F3DaFk#M(?cO_-!9s8O<{4=ZPgC%_zNYb99=3J0k8-~_FlN9fS"
    "X{QoEi7zYob!J$PCxjW6RHyC1pxsv`YL6EjOi>du16%URMl%eV5-Gu?Lsj8{!n%%A6M%VN)qh(O3t*Op23<yp96fqbiWr1{3~YdobQVHD!8Dl="
    "y3;W@g!}Ga-XypbGu?q_k0sEDSms=NmcAJ4Gb1fR5x$d!lFFQ3*EI({I(v+;#bfg6xo}bqyyT^j;<}92&nM^P9Rv!4R1tx)a?9s?V8l)@j#n{="
    "eONLUbOH0h)(OQ6^vXZ)pzQc?>zU4;9K(HU4sp~(+D)m)y1BT81}=mx=Qv<P81{(^(~sg)rSk)(*;@y^zrvs~OS}zB8mMk!Yi8PGbGWj@PlSlG"
    "b}TH7Y9*Kd9nZE{8g?u5p7-OMTw@ej53#!R+Vk4_v7n}<f_glkt7a2D@qTo;CYzf4K+cK7L6MiU!o1k9hEVBAeYqeAkLFpfS{9{p?ce*uJ63x6"
    "+B*COI;3u4M51FXJ>?m%7N}}NZKP=AovFxwekvvkZr`0XxESR-cLokGCB6ZPwO(zTBFqpkV)!_s%LgHjkO0+(zS*FGJ+M_iAf-*NWeg|4P}-F`"
    "S8L?|G&tp=R_=NtL!F}kRPp2xQ7xAkX~6P=|E)T%^GRJ2cr~!CUMDQNnM=Bem${>}=&a$pj{StJNT|bj(F8RHcV0I_xM_l>xIfExfJKiQz9?t8"
    "n51E+<$`;HK{uqtTg11_XstmlT85PVX@#RIqOtL@-fz8yjmd=}Dtb|FkpSry1R=b?l<9eumbx;PfWg<O=Z_wPZ^(YuR^Zs~b1)s2FD*M;ex-z|"
    "(s?ekrT2B(g$;n6RrP(qEm@zUrq1*DdlId)={_7Et}1JOuM)8bq}?ug1Nd-(Z?>AgIH7Pg=TLM>Y?Bh%Z>fAT?|A`C``azac_>bH-dMWB%v+M`"
    ">V9__)5lv~)f|^!pIo(<efZ;JiX6R_R+q;e1P7B5r|sx^_T!*BjAlb(l4=jlv!u2y;JL#(-)Y+_^uJS%_ZIM=aH^)WIDMi10X%t3f`5@0oQtv|"
    ";E3bgg9s&N<ffW0m($l#rmeQCQEcHvAsoXg>BQ>y_zDOltK9R>QZ_=J8xpmd-4y6h!JV%yeEuV@v~rm#Y}ar)Wg}TAZ~7^+Wk&z)r!-)-Z{^fl"
    ";@)xS-LMgE^Ga62cGzV7lf&;88WtjKlvv<AjC-W3oqP|ZM(?L{Hhy_PTAKU(C{6*L8Q02Vf|ehYmPm)%rf@F@=g4bN?)!pMqJ688ypf*3C;BZf"
    ")&$I!+Z)HfjC4(dB2RAL>?+108foNNn_XX4d(_`m8n0X>PP;<F<g%`o%_*aMJS)p!pHImJAm67wHRRdj%^iYtX`tSjGLSXTRQ~G}$C`&Vk1a+~"
    "GUx>PElCH@h<p$Of%~y9@No;EL<+k}%IFo<BnapdYhQ(nUqK?QA`Zs@@l88eeHZNF=!?X+05V6ueVP2(y7;gSxC}W(cf;pO<D&;B;r9hr&eKMu"
    "OI~JVK;6-`C;NWZ_|$zGy+jIoL0h1xD8=>2I?f@}$PuTo5L0FsAv9cY;#ZA1c@Bq9!jEHlbtb1I(-r_&ExsjS6=B9T9DQ+fb)=lc{+zU|>wdz?"
    "oj-ct9?YWX`DZdYwD9R!OQ%a7{5HKE95y%kaxu3yfETvt5L+q2FaNINmT_orYTNRab(^dUAx6@(d}uV?9mg_%^aaUTYyq?b4zy{7pe$Lz)SWS{"
    "Kjn~~Vs_~$;Qpg$70nMy7wcC0D~FcIslJS5HmwR6YJ~s953#ilfUl(9h~{3^LzV>}<JY?Sd{t9#wsuXOc)QuOXvbR<4y*KVVk2mm?TlREI+M#o"
    "1gonwLel2IBJd#tj&1d`<=%vD&t*oK*i)VP@q#<#6FO`(A7Hp(;TDXQBozR^bS<xgF`pc4e%95z6%EQ=Leg9!Jy%qtyyS=M>CBW(qXXBV#~8vX"
    "9cqWip{CBf(BBW#0L<TTq`oSlX$m~IMdB57z_~H9|I<9~9)2;~FV9;-d!E<xc6}jlnUiYn>gx3wqb+}<YvRcC5Hx|^@4EcrY6@=+1Q#a&lJO^U"
    "#kM7FVjkT44ko0Z9%|G%;L@S~9nBDpqzTt)XgBAfyZdZrl`2DviRVog8;q<^*Jqu`+uh9F-eIPt7=KCkojoH>-GUaoq<-F=mPgXK!NC~sR9XTT"
    "?I@FT=*2i_(<UB1fIFX=-xIKViVcOO)w(l5E@=YWGjj{p_c)Osasec5#)sa{lp`}eM?vBTb_Li5kqzOVV;x5_WP!Hr8a3<JO+%*-LWp<SJa{YF"
    "1@y%*JoulZ&^S#_Ccjb}>>t@Fz}U5UYY9ML6tM&{(??^%^&({9zU_##RJ8CHp0D2IMu`u3YQbK8gXF!gK(m&!AT7z38WlK%qKlH&!uYt4G@$LG"
    "NFS3S{na2X8dPicCASYtJg@;tOd(77_yxN3Am2AP%=De^A3XfCX;C2t-j)jTpR}X^ajWHUOAoh!ud-Byaj>T1Qiy3a+X!;75IotA7m8PDBgyXW"
    "|0X=HeTi%8lJAB(gt$BGE^Q`HwBj_oGWE1;u#`EG9(b$CQ*oD?eChEbnB>PoT@Pp`9RBk-KUx~gk{S>rF7-scO(RkYi(AG`v|HXPMCqwfX4{X8"
    "W`_2Xa#p^KZXq><QIE}Gc$)mPxN;+y_j?BA9l|ygrVt{4grW1T)sUrHr9dXuYm)96zfAFB2EfYw(%}PhzDaBMe99AK2~SdbbABHy?;n}g#wO##"
    "i>G^V;6@XpX8(h}A>Q1>EI$#~RPh#6nqL}qX7kz8U=JJHCjlKj;t4k83FwEtjnF{o<b|nH?1pGxu0Ua)X;L(vu)vQ2siO|V26#0c18KSEqiEew"
    "e6L7Jk<kv-lce9dC+~YEZnTN<(EJ^%+>NTt{+U({AIm`~@3b@X`FkWnmaj#!?woj!lYz@cGi|u;aU{qV4f0m#N5Xd-X@V4c?r$V25LS-6fDHu?"
    "j;Ksz!jL;bP!ciht*7>dPc<Thh4J<v=nyO#cHy$6Iz4;;_*xrblP2Gbt%RsVzDU1Z^~-&;iU!+u#yZ*nRbZeD&C7b*gppR(AaTt8dr^lRePCgl"
    "K(X(greE`$@fO6T+rK5agZp9T3@eX(*ZIp|R>M2VQ#T?N(*m@Z9jV+sgK-+kC}u9l=%LJUK>pg78mC(RgvvzklZI(N@|Mp;g8ccL{(`7R^$?(<"
    "{3vDlZQrg4VIsK7jVizRH%(Q<%9&&ae^Rh8naW_s_|{=(yLm(d;grTwE4-}bhOdnj55oCn+=`f$LZMo<S5(jus8LN=nUJR4EMT|A%GtR>6qhD|"
    "ly(nF&gd?y)q4%QN&d>vfgUVP`cs>>rI0;Rp@?J=^CpDR9*D!Q8}Lr@hUBuXMWe#pp;qVsr6-z+5b|M^ktIGnomEGhO^}Gzx{pv@Sx4`5g?%1S"
    "Jki;iRoc3P%`e88)qL&Ip!U4nRZUs~)NwIH@IuvS=HveXOf+@4^@j`L+OEr~c2cI)ninUN9Ylmqw2l=6o71D8^(xMMorVorJHT0B%DtDireWAf"
    "K*ons_78+9g1{R{Mj9S=W--|t{On8!N7^2bjHq*O#gh^z?SwVlIz`S9vDA{wIlnu^jVC9F71X^5X#bWL&?VG$NAywLP@%#JzR;>*RBQas^n)-T"
    "5Ss<=jC`gYxyHMbaZ^{qu|9Xs*>}=ez9sm|d!g-wm#N1Y&Gdtq#ClX<5m>KR%F1e4wNTz9bc@J-4MA2GXwh#*K=DQ}CGq67{?UnMcXOMe2}};l"
    "rFQ;miB%>(VZzf((IxuVur523=z(++uO?z`RETv4JRa>MHmjkh<EWw@T*lIS_IMF#?AVtiW2ih^ZI=f_;XYx;5hASfM<0mz`C**La;3(HuOIjk"
    "MMZ&@?za{m4)I0zis;P?fq!sPO*$#D8zG{XTizL4LMwS(5+NsxXl8WxsD!+0pHN45W(?K6<}o@knCTN*wcw>+O4=TrK9lfgi$X_Zc6SHo?-#T$"
    "3&zEPbEQl}c#&W`h*+UNglE9uCfEP4=DT!ws3aH;!3snreul*|&G%MA%|s2ar)=EJ)H)cNZ_z{5s{ac5Vj0}Tb2Z#CIE{2vZgy%&!Qtp|NXLW?"
    "cu)C04kAj8weLS|HWWc0UKp@g^$m0oq?N@yU>wrmCeWpA{{w#beer;}FO!4j<G}npXbq*9CoLs3&XmS^O22I-LA*Hl+tR?YsGV#e&9XURQz#=A"
    "xs7~FM>rAb&LQePLnid^I+0eJ9l0U%6`m?$V}4EB2pm(B&{Hmb>e1kjd^n_ACEIp?g<2~CYzgm+n-;?<8E*$e-Eq-0dfHlppt%0c;scZ_mF8I%"
    "pCUv_{s(dolV-%(Jq9b0(e`#pD*So-L59l}iax2(UPWS8vhr)2)`*WdQU55bZV><ZPp>L&30nvAZVkh!FQ5n_=_XJ2rMo5}jt*RLr|~#Heuh;N"
    "d$=eMUY$Nl>Xmmc)`5?4YcAHOmdB4J<l572d21ImJ$SJz|F)xj#{p8aiE_ayoqSC5X_CH^US*0xxi%VnH9wn7-tn~CMTJ8ooOKa=24@DRX0Q69"
    "j^2Q&j0kO+_dBO!0y9?cO@g3S^j$ApuFfl4E|TY2nQ(QEq6F&j|J}#;akVn`_A>zPSCl%8!!S=sJL@KZ;^U{{h_KL2BXh>mHHEVn6io6pYuRjc"
    "O$znaSd%2X>LMb_`*NUtdDrjK8zh+kVF#QN!k(Z^b_e}bO|c%jwrz1PAD|JKOw2Fdn8K!i%ifpPV3lVgy25mOiv*yKq*62W>F%xG7rtwl8GvTj"
    "IfXrjZL@VhX!++TFDcFSnz6K|BG==ZwWfk}|JRRZAz&#o8v~0N>;uApe$$$L2tM%+>uC%FV2^eC*_k-x-T{_t8)lD`%9$#5Dv`b4`(>Lgwc`r9"
    "3a&<FcZ=gBsaQtf=NAV8{A6s!X>lQxgj|c_?6pzb)ox#TxvW)qT!Pa>#L3xEEq%;{ch8wT+19;m?E;KDWHe@zogPiro*`EW%*OEl>mY#!w7*Xk"
    "eZ`N=K5Uvmiq;^@H$#p>_b=!V<_jwQad~~dYn3Nb#v<>76Dk59d)f)cD9y|diHIx9@^U}ZJ;GjO+G-!vQ!^`vfZQ1S85hB{0@@eZVi2a5W*tY}"
    "<Pcz`^v=SM@@shvLPXf9n;_jk&Ty`ee?z_N0_%S<&zE8z^e0$gq>kc0{ql34SZCaSDG+^1qBKNg{|yazg*dsxE+OxVQXMk0enbo8&F3wH)b_5^"
    "7?2k^k>H(w1_bJ68|Smy_PcCYZ4(f(*N$ys9|%4dRHVi1Ap}d#U!(aZY5}mTZ;bdowY3i(d#t9ST(wW{XmfYb?z90b4nZfEFJazt)sYiZ1~qmW"
    "HQBpR;xis*GC^?RhHNYByr$HC{3?cHw9kwU+a*ETi{|R>FdZ7D*jZC>ENzz_V{Zos?p(r$7tY}t9|i9oq?8MRL4x6m#F1oA``PPyN_0u(D})df"
    "9BFka4<2%kqdIqy(Xo@wNs854$o=aBP}Ep$|6wL|3{GcG(7N;lxONH0#WaRCIMs5wgQVgQJ(A*&=O=d#w0a|u%l4Hvmt^LZf$7<t28wh#vxw`F"
    "jojh@^i68Z<ocpJo)AY>O8rF2htKpHS#yg!($j7MUAqjq%@}N8DUBvV|4%WeT(RGfve@n};K7zpWaj5Jk5|z*GI+Bgj&HPwUN!u>&lSa)+`sF|"
    "_0ij@*~*|()K1q-ni%s}q|06k>b8(WzMKINij|!~Y7GMiq`4JmxvHSK*yIf&Lb_mPZ^gfjW(=<?{l;|`Km2i~?^ZeRI@1z=pIbH$?0`rW3I;{)"
    "p}srG2JQO#CxP4km2y1%aw#Ac)6d#3)3jy<&c&yHjM1hlK-;R~I$<=fHC<ai8d7t?ha_k`FLhw;`nmB#v|YQgQ=E%Hpj~0?*-<D#`;X-#qx<t9"
    "oYFrle_C7=Lu}w~lV<cZxM}`qL)%D+3F`vVkCjW1{1FJAX<^DLd4QI_<tWGB;!&0@*Ciw|57=pAoVh|k_aKB0OVVpjIGiOf2s+uZ-m91Mw=YEs"
    "*$!fq!KyT+k2@GKyx#xvwduxpH**F=X@5`;xVgj;&V%0kfyP1Zs_~5$^3)i(Q#>8tzHYB#Rm<H^05?=P1k@v|(E1K;{-6+0)AtG*EtVmcY)T6j"
    "NJG6DsC9mSmk45<sSRzh3zc!lNPMGXzKLlLE9qp)@Fm_P$cdMpr%!Rc*u_Hf(ch*p|HPo%V)w$sm;{IRqwC@6W32zh06abSWUw+FH6Xzcb-mZs"
    "O)KNG+Py<ErU<pZn!_;F<kIWPbq6aBiZn4;EBs43P-&mI2s|;jTJ-+BgdOmuUn`M1DS0*#ka+RiGAHmlaWXx_7F)Za3W%=ncNxoA{6FMHo$(@1"
    "okBUVd!?ofE?q7tBTy{S1V6?L5j`AzQ4<lgEoib|B)%~ixIab3I#(2B#r_}C7m76$V!U#MvKU6#>=s^&+CP=B!RmHC<?Hbo$AemTP#<1tr?hC1"
    "I-wt#{v&y}rSQYfv7hS;Ie{&G0ZAn?)o47SzT>9g+}a}(b>kk&vI^fGEzkd*)seT<*eyprXir9aI+$4b6t-v}8D;?ZEs<|&Ir3idM0wyUZ-Xr9"
    "EzcZYy`_a=lU+3~gqEYH@fhggi%mGahBfp(Gjlc$du3>~Ac|*4V#{Oj{5=eqM0O=sW{BFzZQdo5)tS;r>_y~a_I-Y~ch`N6<#+1gO%*jKa{JK1"
    "Qi2h%*b8dt=V`W4>?P;yDsc!R2j0Rhdcp^3dZ1h+2OK;1e$-~=`4bkQ9xA=<ZY8Ki=^Yy@XzMM$cJF!KhYlRA>`~|kG0SCGx$B9C7`)lbL?QAe"
    "h|d+Z9STHeExWH$iPu?~{u;9_Vkuo7k}3Kw8Ni95zi)q$At<m~j8HMFjA*ZHcaP`n05Gi(Y+ov7{7a=XTIWRv?&yUh7m6|VFZ^0luC?8vnJ!un"
    "zJz{X6jiF8g@p#!o&5&)qIgtrMsIZ(=n2q}_BQv5R)NUmd}Fl1LbW)%PD0H0nNq_pEIDb3LD39hsZ+jxJC&j6)3Vct?gO2VM80==aLxY+zYTyS"
    "4H3rw|0^1SB>C{SS#+sGd;Vn}TNAN?M>I$EV<3Fc*Z7_pp$z*jRKq;;)wiTmeF897;R1Ul>Ws(J$72Rq%1PU<3}9w0BX0v7h&qv;amoT<I@X`{"
    "TJ4%Z;CAtyJA{y4<>j@j8~lcR_>u5ZD-5TE8j;-?FEyo*43QDUOeS`M*GXv!u8;YylBFnQFsoR5chDa~L;Kal_+okj8bzcQPkj~M+*b(Y50UAA"
    "tNfU9{67UEu3YvH4p6yAUSu{D;Pu$>D;y~_?XGs>RQL4^_L0s*YHBj#N^gjt_7BSST-M`i@o%0%`VQ|+)#dRwk*$$c4SKA9-h@j>YUvObFvk5="
    "<y`t{y;!kF(uM*_Dk%m<@mqaZM-0rp-~C6IG&LqB2=>|d%Z|aj(G>_#4sn8wmdaae@g*fdT=mD)k@v$8p>l(~ogaXd$)cYi^lQpQ2<5=zDbzj3"
    "EE~4<zXb~z1;~HGFzq$6|8V{8;yTE4n12lufNVyJs0J4*Ob6&BA6eaU;k3uWM}02Jt$6L8m#$Teb~is?)wQ>pbU}S6CDnBQo|r=pz@}oFRd3)F"
    ";avmMDhr|^h7qG+iC-nkfCC5gSi(1gDPgv?Q(tk(@o0_t1(ZMjK_aCaNCSbPo!F=M58SmA4qFvdlJl|4ic0)4xZerrY33?e%x~G@Y6fA(^Begj"
    "CXE~b%pYS*s5E}vuiGfz5X7F1i@ohPR_)Z?Zb4LdE0lnco1=6ZR7jC=`NBH+t};?Fbac3eG=!NG_1Ci<6F7Nqdlk8#L`3|ZSp#vfz{9S19Za({"
    ";#4YfNexS<6;hKmULp&{sr%F%$aGx$<c3HC#|5S&!1!(a)Klo{I0cEIT5z$yI&mc9vtcp&A`k}FXm1B&%PpC#jK3Qb#zXFFfeVmOa=(vC^{#s$"
    "+{RWRB{d+noYha00HyM><fF+Hf#(eX=Yrzf51prSwI0A6W~MZi(~GEQ1qUO9Edps!C!p9gY6I~5H#mLqRnlEV62%)#R+*_2Q712O9Tde62jW+M"
    "kh}~@-YlWCf~jX$iWMiKHbSk@PA+&d|4Bzd2B^SbQeU{fj3i&MlW<EMo7u6uP|Q1OcJ~>bmx<gU?$n?zwuoJ^)gaTMppFW6A1}Iv$eX~fb&0Z{"
    "CoJMe<A*+Z(7QyEq{E}q`dsp<*h2uIo+Uv~yxVzEyN-&#8Tb-r6+P)v)sPscH~Ti3idIu<XJEkX8gMDZ`<x;AB?#u|v6{-cxAt7@a-E`-%Ni6!"
    "b9*NwzJ2b*JqKtwpd0kNW$Mx!*=UVQt$O0@%Ybl(%4D?m3z2WF4f*hwyVa*TE96Bz0hcw>f4~GtJCXgUTE|<&ESDnongK0&ODL;zl*eOCQjk;L"
    "Mdt^CqrIEwh3Hg#@PbXazhBecZ0#40{xtMUg&DDPaTTh!L-hj1n-lKJXUe%}Y|6)D^Pz+}J7;eW#q&qC{rWNx$cRJUs48Cv&yK0j5i9fw%$DhW"
    "D6h_jcdt_j<?V&OxzXe?(Imf#g4g1`S4QMwd;fQ6TBga$XBG4E_=(QIiJ&8kh4rMHQsK^f`2msB(sS=1;G;LR&V<jzErRnKw6e#|<L%}-1C~%+"
    "1@klpc`)t~<C05Y<=0A@#m)`!ie}upaaSx+SA_O2=Z?yC>Z+@OaXaE2&|y(Qp8Vt|%jZ#H5=)9|PiGKDpcwz-AxDoR5x^mNzKS&ioeyct`&j;`"
    "&v3+WxzuR0hUnS9bz#FwX^FfMUjVr^MrjiocpgxpDrP<`9>V>AG*ls2wmgeYHb&3#7y4y)aZ+ozt#TU!J4=CVs!Vy?(lxUKfr-(rdww-fC}K}}"
    "1#13M*%?4JJP>vna~UF>KR+EiA1;`A+1K4I`H^rPvx>xN0S4agCDK0nFa?z8Dbyj8_bQ1me6E9QkE~5Sdb%@mn!un-$Fo>cy?~hW_c9Rab^4>z"
    ">VatK<js6=oaF^Zh)=?Zxe1p(rx#7(2gu*#vLCv3J#I2sp~H$-_8)<Gupjlf2gqlT_`INB9F$yblrwEv2v5prHL0?jxLoG(>iG#bA0~>%BA2##"
    "oc{#FPZ~&e^B>3SDEC4L{q~-PlUOE%Kj<+Pq<y1xFnu!F>yQ(P^lWC}NX%Uc?A+c5Nw$K)>w2f2^}!g3w+qC<u2(N{HNmzW=Da3WGXJnwcnxC7"
    "M_+)*+qX^{v$S4KvKpw9jN8ox`^alp@empJl?85%e7vuuusVOO_gV$z7=Y6~KZw3)bFC}9jC<N3%yp|C#{B!n|7P4lxhAQDCIkx)iNDgOTy}WA"
    "m|Awm2VnT>cV(Y;q+6a4Ubp!jzBilmt90Y23-qQ6%CYZUz+b&VTvW<kai#;MsX!07Dp-<N4c8rR_;;AiS>tV%kj#}#0^_%)Z%=j$9GPe1j0>v_"
    "DSHV$>hhN{6aZs`MCxZ#LPLh=v4iFSCS?LYem3uIGDp*gqwNrj;Z08AibncEscSOQm3`YDO|n92{JFf@xQ$O<p4R3gD2zz9{xX@1y7=l6f~JO^"
    "ZI5k;+|sv(prXAvQU?^>qNh()ti-dJ<Z(759<PrmuX65uNzW*)eSa&Llzb3=7t8re^X9b6_Z(xmn~0mM{!jYXw34z%Iyg<=s!&0z_Hg}~s@N2D"
    "d^R|h=BM6<G&M0GOTt&7Ks3SJO7&g-ur1{GCaD&~p`PN*Cb6)D0%0WJA)esDJbgFix#HKtVc4AQ@at<?#R2~tf&+l}_aPNnwzux16OTXlQwLAF"
    "f54Kbt91gn?SYjii%^MqTCq3xv_GaB@=?sxyh4ZOQ=UYc<lLOOqoN>VaqecpP}5IpQGMB-B$WdY?GA6o2wK)n$e6!Y?DVI1@k7ZpjTpM*FLWZu"
    "3rpf4B!~|8Z$~P4;DdsbC6VVNH!lIc6LY@ua2`WJ>)|7F*lCUNh%23LEOp6ArOg8w1$I}vYD#zZxAImBzE}bs1l8`LesUF)Yx!u8u0whaGYUjm"
    "_R!kq@H=V)<sJ1mlljok5*qis0CV+a(vu~hLw^%n#Ypr}g(DdlqE#v87RyjELpSzx<BIb*C$-4QNr?BdFH9d|Hvrj}EzX0$hWm#=CP4|`P~oZ|"
    "WSlpUjhNFQx3}atZA4z3l*g)t4{tIxDzH9o`a^nV0h?7Y1WKLt9yqAiB8oIQ&<f021iI-0tRW3DZWrIGliBP6QJ>$pE@`_!Ku1V)?1zRWRm&vU"
    "6~RCtTZs}(z9+TGUEa*i5T>No%LBl@%Ih(X5S!b{$7h+ldc#|(SrSePw3(DoW0pbWDO5_c1vUpjTZszATe3yg2cBPBhx6oLqc6x+#MI)szjUvL"
    "MwIDn3VxrgxzJZvSz2NX6H$q%SN`OY2l(!Ohx;I#Lb+>x*AI{AQPAXP(T_wbp_x_YTLL2BNn*!yrmKkKhA*XjYJq7}q9sorN)w>}1LO4LuKn8#"
    "5_l(nD!h!s?o{|@c<IPwj2V8L0pjGc&!qGO1oti-PMknuo7`(ToOVu1|K$g9a)jNlPS|`_5&DqgCMD60>~(_{`Tw(GL7mN@*8o_!QM34V1a&U8"
    "ZT5|OjFaRZwzvVSbo%bTo~}=kYyJ2Sha1`d;&n3U+o@ne-E8tYY`oTYE{XE<L@QvSY0PjuuZ}#qUDoR*=iS2bq%OB<5+-G>4uU!3hAC8RWMx#N"
    "U37~D1{I<)1H3uC?tZmJqe@5Sz^v^6hzuK4>qvdkU)A<2do2ZHELtKbWmo06MA|7p8;P~=r0~mr?FKtQf2>}anM`sV?wc@<iRV_8s30N7i#Z(X"
    "v)L@C8qldB0*ljA3@q1-=-UpdMlk{A2Q&-@V|E3V$=+$54S)h?xyLTghZ&R*k%9!R?9M}OjS^K#yt{OzYEs=9Q#=}58DiQo8f=${;gMACL;ol8"
    "9YliWEHC0^&=dJqu@kzSGd_iz`Ab?lybOaTYyoI}-Mr6W&g%^iRl%s;Kn0|MhKqyWBlZ1Qkas&V8*Ka*m|gSu3#0}s2&N0|xWn>EH?^pvTDPL|"
    "GoXp7t6RKMvh@9x^VZ&a$IH>yqG_4U5FR+tyL)0C!71L|8aCI5Jw`t?-TYDsf?UJi+Z|awr6c5@j#@f4&hI<Y{fO9$7-}qDEyk%wg(n2@m>@lP"
    "jgz}8H#^DbNs7R#SBVRNAvW;*j3R8^S3yKI%t$pkIosq+Wk-~k5?oXAaTAR48qNlX7gpB32JVJ$t3K0~0z8W~`Z@UOh+mztxbLFmVW&FkN1K#t"
    ";rf2$*G{_Ci_4pC=y#+vHqJnRs-j6B5J(FG7#naryz5fNdwv}`ix)~82g)u5HZOg+WhT}4qxC#12nlsc4`R#|M@m54T@^N)?il|X6Isf*eOOkL"
    "N*DeqlmCGnmEa$t<+4Yk2O}#liVezF>FDnJaOut0f1O6bHasiOOV%(%XaPRkl}f5#b)VJm+K!k=%Je>+iE$4{{80``wsGuAXkn@^A;W(}48i{5"
    "z_AmHpig7tJ(=ctxG@IevEAoVH;53WVi|p$ss{IN9Dq%J&n)P_EXUk7=$0hTaike1Mg;)pCT8CB_^Cn}HW6&3cu+-pa}xArwU(WjlTvu|FDz?L"
    "sek)cTF$Lk^(B)PTDf?79IS#ld_2q8FQ2Um05{i2KDb0<U~(>#k@znMfAmn>79b}TKF+G|8@R@a&MixoJtn*e3KjAaqx@2o0DspTSfJ}XpBYxg"
    "IGY&V0IQFB7zXcfoch)jZ7ae}wfc>4X)shKuq#GxVOysNc=o~>!EOD$ts!T)|M^ivK#dU%lhrgO+&y^f;*rC1eXaxpHuVk6#}tF?BON*8Dx_gJ"
    "oWR&NzWB@gYpdM>?P@3}J7adpmnf<FB1(cox^%8NW!f2E{bQ0kcPA&`i+<mIar$MWPS#Y5Tst~<YT)&uN4Ul!oZcNLyGoHtN}OPWW6op%h`PPK"
    "57mSGwQg$V`0|Efc<XX)b`Q<}q3y6Kz9Ht`2#ne33QunG43IJ-Ta3j$N_O>-RngxaE3H6YxVZA6*{az)JVqFC4IUK5Z%)s<_r$O{{{3eMG6GwO"
    "{1RF(gY>^QS;{{}S?EPcGUIpi&+x0FkPHdQ;uogMbb26kjR6DT<_R#b2}o^g`Fc3W1%dRI?!~mMZ%}pB+;BTzo*K|7)TF5*B~t(F{AuLKgP(@1"
    "(lI|cK<&$Sfql2SOV>DeGSjH-E?Q7di_H4XYjS3uRqMGMHiqEtIl)I?6<~%Rl6*WU(8tCChjU9bN3QeRmuB8j>%R+av36*Y+Lwjor!V`N1;5no"
    "$X6u40EBs(+ePnw#6M};gf0BjX#3Bz#OjBW&zp_@-4A6f>tUtlhbV~D@q}5CDH&~PWJSEx05vTL<cau@(R)2fSSe3?y{76ZeK}sRz))ZcoB;%s"
    "c;$iOhu-Tka(F7?XYd*<R4LT3LU1@$s$b`FK~c)f<afEka6XRB1SvPj1#sWjL>P8ndn34`Rm^_0wj5Fm(DpkPzYsqz2Bav&%ELDIe}9{`$~Yot"
    "n>W(wG-oibHpRCiCfG$D+7{_!t@{~q)SS&*@k{$i(brKtY>CJl!z9+i-1EohQezocJ4n^}m*XweC<sg^31w@RcBhBqQJ5vLv;$&%OITNq;5_*k"
    "D3i}Wh9e%2SD0>pcuDhj6&Z&qD(Q~(lf=S3w}{L6|NR_ZYI3v@75|5gy=Jdlk;uF2Mwf8wD9@Mbura$F$sD7NiQ~#4=rd)q^IA$#P-kStT3MvT"
    "D|&<5aflpKZ)|LMY<-w^EEmaeZDt!V)L#cMtsDQJu%63ze=e2g-QHVPmFs9-!3>GXB#E-Fb5LRN7+k{Xg+OP0onH-tb{JNWbA%xE^W{7o4^s&?"
    "5JB2qqWT?F0My6_Lj1CfQkiYlA?}ROl;TG>Fu+^6aSZBmc53(jCqLbir(Uj$u>UD(>5HGFq5ceovWou<OrpclL)fGZjVpUT5kUAGx$mgHMzL-`"
    "UGychD{syyOByCxRguTJ=d)YU8XE_SyOK7%d(R7zbR0gt&j8L40UdP!z0%KKMf-%FeLoK*dWOTryUa)S9bb|7E*vmzV~iO+K=}T>W`jS|A*ACS"
    "nyp2+Gh@iedm4WPbVVT6#G~~`K++xVH?_JY$mdqr$a<=kT(2OePP`d41qm(Tp*iW*IywPd?7u31*2gV3Qd{_(>Th{-8?AJV(9HRg&E=aCq}1$`"
    "$Wrd2vhqXmazVPdZ6{_RF2Mo$=+pY0>*V=19<zp%8io38)+ruem4~Jv)2;y~n&L|(Kt$-UC}ncfG|%<?)Z;^j@d`rnqOz-Qc@icKS*sTs^LAFg"
    "1?!xo5SGrYPi@>Kg0+;@C)mKQq9V*=>qZC>?BN=9h>5U_qgjgnv6cR0z%@Hg)KRZy`=O^G2j6%T)|$>rhc4b?#rI3tFtMNgq``JQ+Xhm11L<49"
    "Y9|)=3qebtRgZ6y>`ph0<V|(fr~1*kAPZrNkQ$_`ozTZk5Lpc-g{sDRxI6mOry6u#8Ao2A*X0fTzKou_e+h3)^?DwNt^-_QkCA$_aW)gx%S;bt"
    "O0Kw@R`m2Is5p$=u+5BZWx*5abdIUx)A!g!ZnD^z6YY-h$(wME4{uWj-0tbTnclE`1x#WwiIidPhz{N!8ZI%GeQ%xulf)X2I{Vs~{p;t(tFJMp"
    "-qlLm1U4ehHDD!6BiPFTTT|q_Cp?e&9KKV9h0T<M=FM}!4g86?4S|3Q)K%$D@jwMKiCOVFIUghh|4sm<{u5mJd`{tXjWS<qy5FaL1^4%dvI8}U"
    "RmXn%+cKAJP5p9Rq%*EMDNz||8=CLHQqv(Afeel9MPS%o&h1O8MY#JBK2Dasu8|C^L=cwYc!9GvKr72nD`ByFU?v28%R6wlPmM(eEqLS8BUpwd"
    "oIfJ!NtVercr${#JK4VVo<@^Hj&o8xS<+2?4(bNd13hraS8E6Pk5*P{AQ8z*@mWSWj`vMt27n<9I-1wFxt-ZFJ6?slxMK7NcC%Uh5%A!6$_0~A"
    ")uMf`ehKnkM|PL<c|wQO`wfQKC3scvq@R;Eg2?n!`|c-^>^svky@y;+pQ)IGf4J9$rP-4XfLS0SX%N^<zAR{BG5>SUIvfA-Hx8&a6nrJj&w1|9"
    "8-nxIYsVvlTHybsGSXnZ5qZ|Y#U`P94R%7@B_-2iUTV*ym)lr1J)}Opn&$4xWmt_D>NWhD2qQ@~l}Jsy9FfpcP2~3|)n>mI0p9vGKh?|u3+;^V"
    "Lv#V_8S-HB7fvrluoJUL%@Z9Xw{aFunm~zJT=Rts-D9ZN$BA4x8?B}85QUcNTGix2DadYTW46a2Lj+89E2yBGke>;j3OsTGkBm}&*e;ZKNQh2<"
    "4`TTN>zxBO6HFYD{b^zZkGLLbv+2#5^B?xf2BYw(=XvNqX=sGL!lZPa6!eQ^-&xbB!WcjYVb+1`;R~*sWbWkaY8c6eSIvQ|Bg#lfpM{7Ablv<+"
    "vK!2ZEZR*R7C=ZSNV=ChmX?LX#fmfE`5PyO!T&4%hy@)*8!oxp9u}GnFIEB)sm1%%fkp;fTaU&hw2mLIQ1rg)sNktvC~?t#=6%Sqe((2{d&bv#"
    "_+`m?ZAV@vbBJz+8gtuB&W(A;TQIYbX*J}05Fr@G9R--Bze)HWiy%NR$n1LToS>(y-)1RE^H_F6+Y)#8hE{OKqgVr$*&K*N=(LnQxC9RIt9|3v"
    "hh%ubYj(DN;i^Y0K;))bl~j-PrM51ST;Lu5uGM$QJ|kv~9yT|Ox@vYOg_3qT;xmy16319ACFCSJUn~82Zh|fKbq~hGi1<I3$y!Pb6R}{47?5e{"
    "rPGF%eX4}}I4hU-7Cbs{qG{9jMFtO8_%+tF-uNBt9TR7XM1hPhks@UjQM=hW!}!e{5n<eH4aHj?$mX3{&_HHSa?P{=;`2Os<YvU26?F%BSY*QJ"
    "DHo+N(Tz*EM<cFL=XmiA?MK&hgN#GBDXKW6!nzs&WnDfpLUj_kZH<~2X3RFHA6C<*y}<qr?(L!xf|@WD=Qrq(M3R35?}Ib)a~|mX@=$unVyVLE"
    "TJn3~s^RJK(xw<Blh1t!Of>vU0sD?7<LBda%C~=3r)*XmMNwCLxrDdcK&ZNVWnM9%uE2!z#6KV?8m`y}M+pT_rW??J7IV=6yNinTR7b2?zZ5~3"
    "Y{wB|29o9F8a_cUTN*+{Dnl}!PczKmJk)*nu!r6Y`kA(kFLuzq0JFbzTl?2r_eDZ}Tk9+c8I4Q_96(f?;QEW}ZB<rgisIqF&@S4S<GYRaP9Ap4"
    "7L_7<CCLAH@uLmR$RCaGNK!%8(18|>nrBm|{9RHS6J$c2$q(0~)fLn3oS)a2=+o`)uf_&hsXBc@AN|Yy;BIe~(qsVRQYIw@4QL2ovE5v?LzTFS"
    "ANtb=SfffsmYo9Ke=r$CtTPdALB)M_RO)Ft^_$(_SEqHw0YY4-w?t)Do*z)D=eNwAWq1FffcpTTJ#&?k8Amt2nIb_@<t@JGN*u%OG^Z!8<5_Gl"
    "ZES_*e3}j^+y4K&jdDEM+-85ZGA|`wUtp-D!VwHdsMM)53Xrdc%zBDlq5sgYrYyGa+1a7NEBYF*Y-z-Vy0@U`uHfbqb)d?iBG|75Ck{jwinuk_"
    "l5Ju95Dr0aT}c{60}RGCS??0pG)K#ZJjn(9=Th~`wK=}=Q;;nJniWid$YnoINM09Nu^<8WdD2UC*XY0m{ZPRd8s1m!Jtbshdcf?xq2F%a>gK#8"
    "%&IV~*W@T5R$BT@<nV@XitlfQc*S@hAwKw`USlkSF&M3CRz_4Ny2JMiTMgln<^ftU7lM>Z=m`%IT+zIalvAI;F@e;-!$p;;s~6HsYe`)5CSo4i"
    "@&pVP#4suBC_SBo%Qi$Tbi)RxtyAFXZ8+EkLSWq!?~Y-~4O(b#DESq?CIv#P{GOSaOfVM7nkwv{R#gK&PZZ6~B>C2)%zmuBs_}tcu-rb)>HJO>"
    "-gOE^z)PB#i5W>33qn~KBTXL5jG_1FIJ;|oqk)K844A!vmHx)Z|GX81CyWaIpexrhpkyomI&5>cS?iwrwoGJQFUI_Vl>;jn2&;Yht6{g}@bE_o"
    "GJ5nT<3+X#smCviJ1~2NOIaw<o3WtYjA@q@R5?VctL-tkQDoX6snY<S;4p8SrowYE6%c751A{DrCgP5V%EEk)-)5hCIr6TyVCoS<qYn=O+HD%^"
    "g{f;pl;2hFiUK8u=2rUKfFCeAxIICMT{l#Y|MA%<=={rT@^yHJRlFct85NN7Fz5&pSE75?);9ozlpn6sI?)O#``)qlLbQ(mO#nJ8iz(N7Cz)pD"
    "@n9t1^~GtvcOHBWT+k8E<^oyyLx~J;hq_tUxj>W;(A(juNpP(-jDaxm&|$Qw^F_P)&H0s*jeO>fW5+8cTQ`L3(UWLBEGB>(Ya|o74#;=kW+rBk"
    "-M8+9(5?>&Qn5cBx{;-@@u_cjtXt5{8RUXT8eTMq>|rZz*+Xy$&AT*4TVk46>GV`VuCIDkVOW(ps50+bQHf9J-!gQbj@vmpwG0Sbh$#$I_|KGC"
    "fxHuWah=({Pz7Erz$j_S#TDu!(72Ch_49_#Aj<T&hPev1|Eu4S^Ie$xVIvE%l6y1=^k_(o!)?o$nknM)JBKdWgll7V2{&y7tsACL8VTqRd?|f4"
    "_R+sW^_&E=%7yjIGtF(Vn$wRKCDKp&Q{o}u5W!o0m1%78HBZebf*^|SJBM3+OMQk;5EOfWIhfJx7Y|Q3iJ#Fc1FQ@B2B8U`Th#pTbj`}%?(^d>"
    "wF>%nwS9fwTd0+Plo_}5-s)4(Y~|;|c9<zL^g>p-vmr|D&8y0gFc;jAHYFhf+nU1mzMU8=#lpFq;65r7l(g-Qx@UM8|G&5qNGGS|0}q#XNk*Ms"
    "Ohgyh-c?_VX)U9Mod0cRfHtE;!z9&Yt%C7apsdQ$YTWIxBdi7^<ea%!zK7^p2`OT?UTU9&uzEjb*4&Jhx3`cD|BifBMS(~MybBtq<gKGzS*+t*"
    "ZGCRODxVnV4sO9bC>A~*DM=Sr_%7)#-=pu~jAt#~kS<bZx$uUhwUyX6w*-b3sU;ytCzA`@{L*3X=qdtHoIGJn2<~e1G7RdFKJ3x}M+(dww(eWL"
    ";ucop3bt|C;~|uD7UM_`-RlDCoaE$OsKe38oM~=Ka$J+X6x9saMo+0hQhB8*hCTJ3dJqzCs5=~88>#bkj!%C9<Uj{sHu_&0eQAn?V!en9Fa~WC"
    "vLrrzohLiFr(mZ_Grk3FjL3k5#w@<xKUSs%wY@C6CH}Sox!)z1T6qPuZkcgOGdsP(C4p+C8kL7{z0UwLG1ESR>@f0YGJcp=Jl9Ds)Ak!_y<Ioy"
    "6TXgNK<UmvVk*&8aV`3m?H+)NU#<Bi8>Ty9g@hCMqw0_v7dfn@dnI)hLrXW9n%_qQ{D?fTFOz*b1*aIUop=P2VMaqcnHujv(i^jDD;h78o?^_|"
    "Og$i%nwJrJZO0Igz5)RI{$8n~lOb|;fSEmzo(hw%;FCX77k=w|J-pAe67}iEj{-cdLqQR6{w2skf4Dd*j*2V|=R1+(M9r@juMm-2(vM{CV@GUP"
    "_nw^%q$_FKUN%?mmbZ`}*C>e+osPekG=;oh!2d5q3H+O9UhCuui71W;kSmf%x{zdISO$pOZBntU0M&t11a2LfYT&<CS&r;QY_z1Jm&AcoR9?N>"
    "I5e0(khyC?sC=h;&lA+{7lAf`88z}V%$8Od`h%WcdTM+6PoJ#|5N(IV(jetfir37p_FvoO3#Is8^>rR6p@Uy21MAK3Hbd8r4S|PbYWAcY{{I^Q"
    "!j7KF4BCQ8FTN`LeM1gmMz5ouRDHs{u8GkgOaYM6&i#$$ZX1Ufa>gFB0gMUf;24Sv0;Ga+z~}^Ay0^$zy+KZvUJnQiR&Xc4FO}CnA9wI1*}yw@"
    "Ru*1L-6xFi8(TgTgq6AZS{JUm&qE`{j;*6gGBvA_Ya-xT?M12gN3ce<YhqM_zpt(fEBJvG3k7KaG{8_DLo)rPqLq58WH~+7KDii!I-356J!O)^"
    "p(kZmxJvRV2u45Nxi!kc{@8N{unjgeMr7Xb2lN)7ioh#G<5FhbVCbB*AKldh+eWT|ErRy2-EFhMS}wp7(*y)WSJAt5eU6ILc8PoeRFzUOD5`5f"
    "A{WdI*kPYGq&ojW>=ZcX|6I=q<)iYNmh6Q^I9x7^*8+7xB-i+}CxM}2Sajx7%<OWo0*HsQ)~+dKIHDW8W)agCoRZqJYv-H7?J6lwt!e^_^I-G&"
    "Z5^J%M0I;#1k{#OHQ6_7KfYKh`NCFR2Wj9py&M|Gt|pgPegrn3#(&*(8Sr1c)(^j)D&Si<$(!T&(TZO`nhU0}DG6-dImPZnMSDM~%N==0_#5>~"
    "M#+9=B7j&Wp)#J8p_M8s=X01IG3Cd71_?~zQntFiFKx4+>(>fiv!Mw?Y#`0#@n0A(1o;{w{JL+rnn~k?-_1NsFMAmwI;{9JS@e{PnB=q)so=L<"
    "m#F*+WQ?DE<7j4?%MC6NS3qpQnUp?^61r;2HR9721Is!>H&WwCWsQ-gqJ&dqtS-SlV~t4KrcPEsD+TwN>p<_m3reiUxRTg&;0?_44(lHqB{j>h"
    "vx!C-;t$-iO?xp~pEY?052kyR|CI~WIp$i2e|29n%3HrknC!dfU_eQ`sFd0JmLyb<JqvmtxhYNV7cn*e*zXCQ1ZWV>_$7r{&LAaxU&$&`uFSqo"
    "^Z;u(0hiSr;CLI8u-;wfkQlSDmgS14j>p>W>aY87_2>MUk)y@xfyt&qkvw?CSkB!YP##*A=EzjgI)Pno83&^BG31i@<`&ZbP|lb(u4sejLgA@)"
    "c3di2nqQ4j+&|`ATf(8Jae&iaqL%CVK7%!MCdFipb}IBm_sfmcKBYK=<pH0_-x44n5wwUD>6$ZUd=>G`+Uxs(;`8*QyXVSSOGj%4<eGxD%7;yn"
    "=wDZsYw1ZB8NZ@ot#(lQy7(LI&tch_Al!nF*X*$4M7c?VZ6hIXJXOAe4Kt3}&Vrs~YoOaV3uF17+3+P1TMR5V?I2gtpbvQ5eXpdlbEE@e;~alt"
    "pla9Zak`8xL38!)37{V9VJikM>0FMebGqntA%$6wTX=mFA5y)um{Wv0-Ap21*zx!$hUM4zYirMZ#j;V^81PpA8E4C8N_t6#MTA>yxLH62hSqd?"
    "PYS@b8nnI{YbzNo*x8C;P&xaF@0R`JpfVfFu9~<M;S5nxI(y$&0lpt;B<2XFpqB#j0A^g}spOCI$Ips@;N;FIRl&M|@&AW%*pyHQwVoJ>N+VD<"
    "GDKX`A1mB??t|uZjrxL3X-3*TK-xE>iDaE`OoO54c`;Ta9Qvz_iD$PJ$;7<Ea~c|N--!4Y;x>i5kc=gOAvn1g{EgrPTAhdeo9~U0Xri`LvZCc?"
    "?s`;jCRFv*ccdO+Tp$-U1dH5XoRf7lYlKBe@F65ZXk<)qYCAdmSe4@sPC`)_V^$`W0F6P1y+c3tHj?@Su=~&CJpA3p?KG{W;Ku_&BEM*I<CX7F"
    "uC2MOh>)FWYdsVpv$`gxsHKaA@ZiA}{figW8slp8SsoodhIA)jYaEK%G}Di^FD)QQc~}!Efnq;z``G|YV9l@sn6_!Nx285)G0&Av<j&QFmW;QK"
    "!5XcT<^-%ZeMo@ra`ccdx_$;)1adB}B8bpXSahX2@Fw+m<{9d0EQ4&xDDZx=F-^UHVZu&W`({|9Yw^P3RhWIEqFB1=bN*$t<>3VoJWy5Yhn4V0"
    "@Yqu8F?muE9PY?$&4RIcPGh97{ngawySc>MY6RA%Y$tJloYAyU2CQ3TtlnVr>vg&eNqi?t{owiEt>Z(j7k_9YR06*>bsvV}_L|%T?@$GEn9fEl"
    "P}}`ltoENRNWjDctAOH0)wre$fi7`bWJcw;aJg>vBK$DH{5{4#$c)GiSOPJ|g6E$$Z&2X(wqg`_6mHmZ<%>RgHa+H8vY_0Mip|6u#NALGyLZWu"
    "5rRqBT16C19))cZ-hH1F<ShBvZ^+i9IROfdW`SG++wTBh_o%dFXOFEX9mqb~Tk^W*w7DdHQy=?bnB-u!p;ga~G(-ub4B}~B9SMTE?^gOF&fG=n"
    "fNc2EH4ws4(b_R7s3!3d73PUvtR}?@M6IUT-~*gGEcK)|Z1(qxy@gMAiw+o5bO|;mebRpPglQj&OH3pCUZ#+)sDgaK!m}%wJ*vN$En(XjTF4l8"
    "X5P9Tjg-k)ss{E;=NYY+A7CK?FP5_DR_ZR7i86)4k)_SG0(H+y*HW(A7+pbNi?CuB`_Y#)|B3O3uVY2#5Y_O>P6k8~Pz?PmHV-w)dcD!66_oAM"
    "o%7FeP=CnVDuE}K7E1~~mpsGngJWIYp#$>eq;AH<o)gZxn%^*@oZ2ehjQ-&wy}QgQGP7%l;8d?|hYKf&bxfjc&s`r{)6m9Abnsj*01)B<ME7%U"
    "C1QNL-z3<1;&aJgEH_XTWELi?L0jgn843<`B!WOt7$|TcVSC{3))9~n%MmOR5yn4i?Zna+8tN^uPMzpp32@qcZiYW^c6Pxj44_3ZJ7=UU#x<vF"
    "|J5|Lg3(`f@)4p?Mg9(EWA<T9K!I7{mpepBj+8E+TnNyys-&+*Y8xf5$N3dQSVF)+#c1t#8hAn%@k}hp)_b>840gS~MIg)@;C!r8DmONE3cNLp"
    "4VX?aD&vJJnTaKY=*ELtrOtf%1_;dQ>SZuRGazLKD4~Q+I-b=2b9@eIzw<b^IyWNMV{pQ*8{tixucaJF4>uIZCu=pe*mO~@-QzkeYGxcL=)t6G"
    "kNYX|Daw|h4TdV>n|5U_gm`E-0d(-zSFrx-3D}QrqOfbC>-9r;I_lHok#B}ZMoElcsytgup(ogb^xad-4Xk05%5p8e0e6v-^sf4dyV$JQe_4E!"
    "UPg4RM~v~BM9gx$?G497Rt)ha+nB*t|4VYBiF6S{9Ux1B`c&sGNc!9QUHO~zI(|A8nuhPo!8pxU!n^f_3hBnJ$t#>^*xYLlp{8_ci@>A_$#2je"
    "7joA3A*opXIej^lT`djNSBi|D9>G-EY^)dk;3KL^KnN{<lmZ~sdx}~-68L(DK+2SH?3(mwZZJeM3yzNAjz*T-p4Qsf4V&pm+N0@pKbNJ_SHz-r"
    "<z}S(4^Xh7dT1u4=(-HCSXX4Ic&=R|XAXMdVHK0j9TAG-dG9u3>UzICOU6_A7hP*4EVD27IS;Xv(uwuG49aCckr6~4+aNvM=Cul12&~$&c5c}b"
    "6;JaOCB_o^i(V8ARa6NVedx)w+RyIM7Y6`j9J@4ae?eKW#_So$omq{|=Y-2(g}M*?6x&jFQz&Z-*nnEh(UFx9U&L#bAP+-ig<5%+ZKa4r4iY7*"
    "dD`9lOB!oT^CEwv#>GN4R3yfZuCr_y(07Pa$+jSKwyb}3agTs0$|l*riGF9HYExbMNI2i;wdkO07)%yVc$BL43WxrfprN~4&H}cn%7n4vFS7Nd"
    "KUcSIa}4HGswUa_!Z`Zjkex$r{UP|d=qS4H{a)+ggjhU{1(;2xg$d#-Q-sP!y#Jvc^OkMnJs4S<qjYQsA2@y^S1vQuQSwId6zfJGC1i~cti+$K"
    "lHlGq{dDL;RKod(v!Tyf7GSUhYeGk9`!H)m`75o=V>2z^Kl!i)TXfm1>@P1)I<~TEuZkjs#M(z6!A_K=1(oIPeu-M}uvxjLmAO37s#B*%HEQ*l"
    "LCp$<pE*rPd8ETOCjYZbKq$g?tB}*Rt<X@gnL;mBd(wQL{-}^LVl-mpsg?|ui$o!9#*E0q!snGLz;68)ry=WWQjyBs$b$e`UBzQqZP&W8Kd*2j"
    "LT?KT%0YI(F+W?m8n^B~AWk`y=lH%kiJHtIWwf_i8>0ps;#``X*#Wv6??ZA4pA>`E(GU@Ba=KpyPrD;z3=2gn6)ft2|BBB{J&K}3n2`mGG%7a;"
    "HKgcDD)~YC(#GZG0CeuLuXk*?a09Rhr*6ZqK*Nsl!^`KZlC1iYxX~7XEbW#4#58idzENrs)3P@B`nKU>!|X$2cbhoVmf}T`+zF|GweBhKTJm&;"
    "|Lc<{-@>N~Q@014cFDrwU2dTMZU7<(Sj5<df)48caEaK)!2W;^iHO_aJ<s(of|u(KhvEAknu%X@g2#O_GM{9ffm24~)}`BCZaYHv9m<#J%{nXf"
    "OVV2ub$={B@X7&Cvr?hXn*D|o^S!!ajfMn@i;P=`;A`=pXR$W!P&lKh{0`FmumbJld6ZxMUUWyVSOyLfaJYPOU{o?<+DC%EjAcxCvj2<)xs-^R"
    "!RXO;YfvFXJytMLyc(yHR`_~~_p`R9r}>_CJldfEL(-*@6St*w>`L^`>9n{`7gC5kcy#+UaK$$Ltwfa~8pL6=qU6VmY-Er-Uyd<aBkgpDBwFf("
    "g^z!TWT;8PG%_$~FD#rq>YfHV1Tg1RZ^YqutzXJIBYt;#Rx6qi+yE}*p#f!5gQCN~)<K_TdWt~i8OO&qdp<wv7;CS0U&Gu_fw^t<%npy!3H3hX"
    "^*0(6)g+7Kp7sVFm@%oi>{m+s;%*NzhZ?%mZ7>`!f}1o0&Ou=SHiGZFBaQ95Uyn6~6Z~uoyk`D_;zLd)7p>iXF;WUd-YDhMfHyi@pf<c~$n1K*"
    "$XK=b928bpQ=Jh{G@c=af=$n)O>w$kp41xbv}XGs!ZTIwQY-A6mqxwmop%l|0y&{+R!$}-KbV)AW&@<373s<yjpQSaOpEZQ(Zq?5;}!w1{NKEx"
    ">=GA1=vNM!kXQ;gCV8Q=g&R`@-w&Q0ZsW89(94d;3n&<pj0->7d>gvdQE^02L#caxH@4Pu+od6U5$ENI_S-6$yi*L}4=v?@fb%Kg&jBel@ls3>"
    "IqR}?SS8gAHlNjdXCDwaO>QYn@NI=M`{xNIRMn0AXrJz`ERfY?E-sa2O&V?6is9s71V$GV{BP+b@7<AH1W!am%PX@_t4Hxft^d4gL@8L#smC~i"
    "MMoM*^XAwuIq3)OqJnThy2X@77Mjhs<bmVF=td)M?#dVR=_qFI+aNk^<e(f{vn5KS`<IbVBNk^`h3^1(nNn@n1ri6tOKlyG;?9e?Q52Gu%PI|6"
    "UlHu!=kMNgc>sBztZ;ewYUy*kSJU_B>`?|P^?|&u$PJ>LJdzTZ0s4jKZb%cg+r(3ljo>u+-VW^iWY!esP&lvzIYSk_9c<hH3APo)gYE}~EqxjB"
    "@!W=*wv!Xw5|_JgE@0}m;ws{>c7Y@Vg?W+YO4%JX9LRsQ9y2hfZ8O^XJgjRB@cgU{!@z;P>}cPCpeYgi%oYjnqA&wh2dg7&%}JmavLqBK70v`i"
    "W>Hg26=*i?gLB|`Tgej&{$OslVf1&s!oATLEv~h#CJp=JrpPc=VP!AlD8?*jAgO8Of7giVU`P5%7qU7^wQEwli*IEeCLp1qAikbt@D%sY`*YT_"
    "$>lqI*($wB=A0gHfZMJ3rRC2$HpBtFr$P%7KZn!ohbJtzLgj+Xatq`8X0kYzRTyZ#>`Wr82WX_N-PvK>^x8`j%fTHC)?c>Cg8W?JB5kvTi-cY4"
    "{T89d)EevqVp*Q!!V#cNO0Xqo6Zl<EgLj;De^)#`sOwUxOmx-A14bQ7M3m`yE|m3k2=zuC$iyRJjEGuEMu;fFi>XIL8gyiUmaaAo2wF;E)hp_y"
    "B<0?S@X;O^1uJIPzoM8YdkerqH2&e2uAQHM0BRc;k^_ILY1&(O1{(BEZG^uu%x+^`<bw?__L&srJOFJQTVt1n<uPS0L*A*l4(v&)bhMh9ZQf{?"
    "2%?Qb{Z5j~Vrw85t<IQm$OTLBr#v5$mR&)DCD0jl$or{yOFbCAnW*Mc+9lswr9q;}J0GLK0|n{_uuHGU=I+HTa_0uG&M_SbM;vzajQ6ZVVHk_1"
    "HOvFv@6z{VSCd$bMP5E*8fx5a%GYZi?JP3mB1>%styG%_xnMUC*+<5_V0x3gIoJA8t2DSP70UW)GTmBEm}L=2e7XM}I%<Pu>Dhjw`%HzE-vm+d"
    "iU01x))NUPp(Vn~I~g$?Vd4E+I?`f;m>NiCsWU1eaONVr_J<_Y>2dD_|CV@28CzA;+#Uo3n{Wz*<?7V67M1Z972e{`X9?U3!Tt;`eTyAQu=DJ`"
    "Q%~9)BLS#g1_gmjxPMPs8^3V&pau?oIFPGe?qZ_RonV6HmEn=4;9eD80U&>N!gm_TOT}{qkoh7bP9wq=x$4B<5*&;7=v*vFcYMrnccm`{7ajXt"
    "gI96Rq8+Y&-B%?!e$dF8dHeaf>qCjfp{6G~4b$soGP7d8x>x2`XVO;<2H$CTsb_4(_V5h_W(&%t0Ufhj2@=WfXN^AhXF18bc+j%h#rJL1>+k@g"
    "<mN||lfuY;X+)PB!OB)y2u{Td?a)9rdai<i4tM-vc@Is%W9b8|Eo|C82udMtM|sFChBlRyOI#5M=60fsBmMng{=_*uQa5e5FxnYjX>S3P7RLM$"
    "(=+_{K9ZytJYi2I{J)ON&8>-{%uSeo3h;?cl1X59iQJa%?SJe%`6>GR`ydGuc{g8?1@V@p?<p41VC<CCPpyFTh|lG^9ycWByYF-jpG$$`O&dzW"
    "ev7vJ*Y8i1YRNQl7reU8c=g~5x-Mx=9IK~haOtH%13fllEVMt~U3vp~Bj65qd#I1&8f-TugxaTn?Q}CMDlrDM!m)zU@H;p6tCED1Ys<@c^;-B6"
    "5KFBMn7hI|C$*al-DAa4?IpZfJZ4Vl`*Yk$J+Mo+G`nu<s_{f!!QKm**tXJsLQr#(%^9(#+hm8R*((;R8a`EA95awiy;rm>0HKfYxQ(kQ0%Wau"
    "<8QBmO?k+T1p$JUmq?U<;H*G9EyNXL@ZcarmEmDzQaG{Zk~Ig|<x}VfV5@XyS5W=4OstO^E!1q#&X2&-_1bw^hon7#a>X!=?@6;&4>1K>lo}n1"
    "Z>y;FUX$S$I@BXK2w6B2*nig4Us77uARScUQE=HbFGB>xilnFqq%%@2rBPWW`S9va-}1zaJx(+^od4X&&-1PUuSom@7R&FP#8_LDT-*byc$JQ_"
    "BcywK^jU*C2fp98zKp1Et0f$QB~Zk?a`_!+NrkMH#Ts#xP={Rjn|J{FQ0e&p>a=Qe;xor3Kd%Eu^~fb|`Popn3#nDtueKX7v}KbgN!!>yTX?)M"
    "D_d?XfxG2pN`6;j)~SZ5OAC$<+{yeLeI+|Exe0k}hu%YwpKBHwlf2+;O{CyFj8iFS0<&|nit{wFPluQc2#a-OKW1zq9p}pCO032h*4F2RH3WoB"
    "DG+k9|E;9RTrZ=dzI${PT<2iL80(aHtui4h)vgI*fe{DxgYg;p3=m4%JT#BgAbV!G9_qiO{YEFlf--M6dwDZsDwWBl|H2@Rgtw-&%GHhZ#^D+P"
    "ic&|osD!|UH>-0-4G7%e26cG&=$E`U=JMT2<cszg!<;29U8)?ee0O6%HTT4_%_|7r=+4#GGW?~?6)MsjH0G+au&0S@F?b+?wCqvL`pET@AYaMD"
    "NxGhjvn#D}<ZhqRn~$F1ziSk?duZFq1%*md%<GKrHR#vvQVtkxqg*1x=Py`gb14(we7`Ly<;yP*8zd#}NIui~p8bV<V`y{httKo)#TVS{jz6s?"
    "*&F;c;KS_L@I|l6FJgKZDk*+s5NvHRDITfS45hP(&bfa-&4dkP<$pTa{u#AS$L2+Eo6vRWvq^tJbJX~NW;t#CEap7;f{J-12rd$YHwi@Y4?JIk"
    "CyXt*1>69CF<JY&y=nwt8d{+0wDHRobod=CaC5QhSNxKrM@e30-b#i)z-yxBR(5Vb<zkcW$9sQI-1;SIs`TDxyw#pWOQ672SzZ#-e;y^VX5QXj"
    "S_PW#-blXQJuzLsL)bPKOeknxcoXCS4yix*BExQ|ew(vw+90MEHsx(AiK9?+RXILl9cN`9?YIq8w)J_eLZ61FIgCWHiutwJROIB_(Rq^g1SHnx"
    "tKw5+aVVl%`)H%pG?MT!Lc;0IuQ@RWmt=(}c<e>qsl+34wpO$VBch@c#uFc_ZQ1BGFJtDD2Of-|MHn?i>H-Iv^SOH(*9!u=J5Fv~&W`NP;ZD_6"
    "liPaImM2fI2zH3_?+}f}8<M_8FR}tBI}uvM8@NbmmP}LQr-P&Ft=*Zmrxu`M+>-IL`SLKVbv2XXjC+`)mVb(KNr>kpN7y*F@-(AK$`e3@{3D9B"
    "$u)NrsHJR(#0l$KxT?Z1LDRr8&a?w~J`fQ^*iu-<mzUnm6=g`S*{zrdWP)W-gb=h$OL8;%0S}X~N~^|xSsD2giIKzAHqJHTF{Oa^*Jp!H4;gbA"
    "eEu*fo$#RIMY^?HmdO{%wUW=>g)SYG02O`+?E*y10jLAz*VAJQPl&=Ye3JS(6n<RQrwHi8){&9Pk1Qs7v;pb@a9GP#9-d4M2V8Gt@(B22nnOe-"
    "a5?S;ChAi5+u(NV^zb-L($Xx!OMS#mOe9SF$7doUEpQLVX5}a96I6A$W_K_X?qHmNV^>&-cFVl%<HH`{LBGm0OHoCoPw9v2*0_z|ZmdFsSQH@`"
    "|FVzz75%ll;#ojpSQ0p;u{|i{SppFJ)`=C!0twvXv?HqC_Lf`bd%p=n1>@#GyOJmaPqQTbX}PASsap(Xf2MoyJ>?)t1h1u@0@UU6eo^QSOVK}H"
    "oHM8)(=i5WC;G`8KREl&dhRz=Xrul`WSEg85mc#ztaa&e&U?{f#6N$)tXOps=X51fnPwtMf@AnPNFb^WkpEDQybfZhvX<?F0z#1-Vv+p&>OY(H"
    "1F(QMM?7Fnj*1s!yd}lByL0;LSDZT6S*%@JR=FAtCp(K{eKpSTWUj-+Gw#}8<{bTP14zy4d!rU+HIW46FfpHO#phjFL3uvh|L@7kqX=h`$@Fur"
    "zwyFYnE#r-y`eKIX-$4qnr^)jtqSlI2@$dHT?t4rk^1`;&fZYZQo9GrAHD1lNAH?NKWA2_+7rkt5DbTWJXQ7PF{=mqc<TD&=L3N&iCqCsvIF7("
    "Ll>jihN0Gz3?%=jYFMq?Scz(%Ej5USb`=Q65Zt?y+t_S~!ESbw?ea3}ER`9;BEstbdsaSMNnD4_;Nsk#vA4N=xA-FcU7=v-!vm0+>)C2)E2*w("
    "W{cQ<9{YCSP!O-))RozD%u;~biN}LD@xdZ*!^eV!3V6%D0L~!6P2s$|5xFZl#8Vrz@>mODww64!8UXR*$cbdw%Zk$>jJn~O5WDoD^|i<yq+d|m"
    "%bAK1nahNr?)$xeVTqkwJNa6{+<ck){kfVBe(i~$HTUM9Be7So`0P_KJa-@P)!gjJ2HJ)OOCV3(qk28O?9kLiGUD>aGrTYhJq?|A+CL7^1-An_"
    "Eqc@b2t`ep$B_BI@*Sjy88(bHNet+-l!Bg>is(+J>cTyq;$ktr^`J+y$p=Ql-a}kB|Ie_hZ8xYNT0^%Bpb!d<CG%~D1pHl{oT)wg$N2%f6t(`7"
    "J~@wTP9D6F?AODJ-^`n~qcviC4F~7rW_##E)$6x!g#ZDkxrZVV+K!`2Hv8DfkYh9l5sRukK%q-tO$@yrBtbk_KieM4+<HMEI%OU9Bdy=f98o!x"
    "X25N=sxFhxZrzmr$!~ZfukJcwqse*f>{<wAI?=-9@}v%_%9s!$aS>aH@u=F5SG-^Zlv>U(x1*~}t18igFT#Z51v~A$0q(L9+$=uVNGR4d&j{=g"
    "Ied|Ku%=%v9>9<H7J~oi9N{<YUn4xLTrzxSBmjzH0VS!cxcgH>y2dp!qMLs;zg9DqZwm9_zx#9y^ABO*3&i;$Ziu<g4W`bc<V26}j14Psv^2F%"
    "=BL%XdrjGzv;l5eD7oH&po_w%jh5jEyY3YtSJv;ZK>G5XukjKbgbV$)G>=s}yETD@(`rQq-d9R%7d%CZ8N=o$PB*g%2&tu1+()H__=DXg#{mwu"
    ">*%MlWUD^#J9=Bp3~&u)#KCPj-**ogI+?*;&<aeKfRjcqf0>BS1yo?<6M4^PWf1ckZ?$g;)$3T6iiW3&?gFaWcaJD%73M1lizy;Kz$2EsF!79l"
    "#|K^)ujJ52mCF-G>If1<qu>iu{i}G43V}>X2f)PZFmGAhoqRaY?)k+eWS8QY8Fw;$q>9n)jGl0#<!n7R*ztsq#MZ?m@1g<BCYd%+qs1};BJAJV"
    "&)WD@51}&LK69E?s61PeQk=#%vZAlz9>E~tviO<EClP3U(+0T@PF%~&()?SNJr<kU9)vDqFFY|lj{oAiODZ3bJ*6pU$3M@Bc$f%AUO}pCBw%%3"
    "w-sTRTLW*8Q_F$iI*Pd)1e(2Lrk_F7c}f};(|#0BHN$E@e&O{klGLl*W=kz<77u>$3mJU^Ch45~VzYbqHteCb!(A8RWF<cZGTFgV!o-bEuT1Qh"
    "bp@Ui8-#0L9l#8ah6{J?VipuPYfsw(RI!|Ne$c;{tV92YDm!`uS!$+e-8yCo&AR#<YI<!N*&##G`Wwy7MMrgzxuYrohV^9}$j}`2tt^~6^mlg*"
    "+i+(K{vJnY4OE8T1~d7GafVR@uhb}6gmMN(5#EGX?9txLt7tqYe)N02Iz4x@50GP8%%7QH=Z6Or1>DUR6?WjR-@1Hj3@-`<sP{!XSY`}r;ii0l"
    "78-JO#CeHdBy86a_J4KYl@w2Z?b=@){vz>ZC1Pho&iVfzO8e~rI86~_nMaR6UI4@wT(x|D9ob|6vVrvOZ=0}&00Fpz35e4al*nu0vBYQl0ssI2"
    "00dcD"
)
