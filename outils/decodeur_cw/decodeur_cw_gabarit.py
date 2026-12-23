"""Décodeur CW neuronal : décode le Morse de l'audio par un réseau de neurones.

Principe (comme la reconnaissance vocale) : audio → spectrogramme autour de la tonalité →
réseau convolutif + GRU bidirectionnel → décodage CTC → texte.
Le réseau (~100 000 paramètres) a été entraîné sur du Morse synthétique réaliste : vitesses
10 à 42 WPM, manipulation humaine irrégulière, QSB, QRM, parasites, bruit jusqu'à -12 dB
(SNR dans 2500 Hz). Ses poids sont embarqués dans ce fichier : seul numpy est nécessaire.
Code d'entraînement : outils/decodeur_cw/ dans le dépôt.

Utilisation : mode CW (ou USB/LSB), squelch ouvert, se caler sur la station. Le texte
apparaît avec environ 4,5 s de retard (le réseau lit des fenêtres de 6 s).
Second moteur au choix, s'il est installé (outils/deepcw/installer.sh) : DeepCW, d'e04, licence MIT
(https://github.com/e04/deepcw-engine), un réseau plus gros exécuté par onnxruntime.
Généré par outils/decodeur_cw/exporter_module.py — ne pas modifier les poids à la main.
"""

import base64
import importlib.util
import io
import queue
import sys
import threading
import time
import zlib
from collections import deque
from pathlib import Path

import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont, QGuiApplication, QTextCursor
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)
from scipy import signal

from sdrmod.modules import Module

# ======================================================================= prétraitement
# (identique à outils/decodeur_cw/cw_commun.py)
TAUX = 8000
NFFT = 128
PAS = 32
K = 8
BANDE = (300.0, 1500.0)
ALPHABET = ["_", " "] + list("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/?.,=+")
H = 64
SOUS_ECHANTILLONNAGE = 4      # trames d'entrée par trame de sortie (16 ms)

_FENETRE = np.hanning(NFFT).astype(np.float32)
_CASE_MIN = int(BANDE[0] / (TAUX / NFFT))
_CASE_MAX = int(BANDE[1] / (TAUX / NFFT))


def spectrogramme(x):
    n = 1 + (len(x) - NFFT) // PAS
    idx = np.arange(NFFT)[None, :] + PAS * np.arange(n)[:, None]
    return (np.abs(np.fft.rfft(x[idx] * _FENETRE, axis=1)) ** 2).T.astype(np.float32)


def pretraiter(x):
    p = spectrogramme(x.astype(np.float32))
    moy = p[_CASE_MIN:_CASE_MAX].mean(axis=1)
    moy = np.convolve(moy, np.ones(3) / 3, mode="same")
    case = _CASE_MIN + int(np.argmax(moy))
    bas = min(max(case - K // 2, 0), p.shape[0] - K)
    zone = np.log10(p[bas:bas + K] + 1e-9)
    med = np.median(zone)
    ecart = zone.std() + 1e-6
    car = np.clip((zone - med) / ecart, -3.0, 8.0).astype(np.float32)
    return car, case * TAUX / NFFT, p[case]


def decoder_ctc(sorties):
    meilleur = sorties.argmax(axis=1)
    res, prec = [], 0
    for t, c in enumerate(meilleur):
        if c != prec and c != 0:
            res.append((t, ALPHABET[c]))
        prec = c
    return res


# ======================================================================= réseau (numpy)
# (identique à outils/decodeur_cw/modele.py)
def _conv1d(x, w, b, pas=1):
    _, t = x.shape
    _, _, k = w.shape
    p = k // 2
    xp = np.pad(x, ((0, 0), (p, p)))
    n = (t + 2 * p - k) // pas + 1
    idx = np.arange(k)[None, :] + pas * np.arange(n)[:, None]
    return np.einsum("ink,oik->on", xp[:, idx], w, optimize=True) + b[:, None]


def _sig(x):
    return 1.0 / (1.0 + np.exp(-x))


def _gru(x, wi, wh, bi, bh):
    t = x.shape[0]
    gi = x @ wi.T + bi
    h = np.zeros(H, dtype=np.float32)
    sortie = np.empty((t, H), dtype=np.float32)
    whr, whz, whn = wh[:H], wh[H:2 * H], wh[2 * H:]
    bhr, bhz, bhn = bh[:H], bh[H:2 * H], bh[2 * H:]
    for i in range(t):
        g = gi[i]
        r = _sig(g[:H] + whr @ h + bhr)
        z = _sig(g[H:2 * H] + whz @ h + bhz)
        n = np.tanh(g[2 * H:] + r * (whn @ h + bhn))
        h = (1 - z) * n + z * h
        sortie[i] = h
    return sortie


def inferer(p, car):
    x = np.maximum(_conv1d(car, p["conv1.weight"], p["conv1.bias"]), 0)
    x = np.maximum(_conv1d(x, p["conv2.weight"], p["conv2.bias"], pas=2), 0)
    x = np.maximum(_conv1d(x, p["conv3.weight"], p["conv3.bias"], pas=2), 0).T
    av = _gru(x, p["gru.weight_ih_l0"], p["gru.weight_hh_l0"], p["gru.bias_ih_l0"], p["gru.bias_hh_l0"])
    ar = _gru(x[::-1], p["gru.weight_ih_l0_reverse"], p["gru.weight_hh_l0_reverse"],
              p["gru.bias_ih_l0_reverse"], p["gru.bias_hh_l0_reverse"])[::-1]
    return np.concatenate([av, ar], axis=1) @ p["sortie.weight"].T + p["sortie.bias"]


def charger_poids():
    brut = zlib.decompress(base64.b64decode("".join(POIDS)))
    z = np.load(io.BytesIO(brut))
    return {k: z[k].astype(np.float32) for k in z.files}


def estimer_wpm(puissance_tonalite):
    """Vitesse estimée d'après la durée des points (trames de 4 ms)."""
    dit = estimer_dit(puissance_tonalite)
    return 1.2 / (dit * PAS / TAUX) if dit else None


def estimer_dit(puissance_tonalite):
    """Durée d'un point en trames de 4 ms, ou None."""
    lp = np.log10(puissance_tonalite + 1e-12)
    bas, haut = np.percentile(lp, 20), np.percentile(lp, 95)
    if haut - bas < 0.5:                     # pas assez de contraste
        return None
    actif = lp > (bas + haut) / 2
    fronts = np.flatnonzero(np.diff(actif.astype(np.int8)))
    if actif[0]:
        fronts = fronts[1:]
    durees = np.diff(fronts)[::2]            # durées « allumé »
    durees = durees[durees >= 3]
    if len(durees) < 4:
        return None
    seuil = 2.0 * np.percentile(durees, 15)
    points = durees[durees <= seuil]
    if len(points) == 0:
        return None
    return float(np.median(points))


# ======================================================================= DeepCW
DOSSIER_DEEPCW = Path.home() / ".config" / "sdr-modulaire" / "lib" / "deepcw"


def deepcw_installe() -> bool:
    return (importlib.util.find_spec("onnxruntime") is not None
            and all((DOSSIER_DEEPCW / f).is_file() for f in ("engine.py", "model.onnx", "model.onnx.json")))


class MoteurDeepCW:
    """DeepCW dans son propre fil : une inférence par seconde sur 12 s d'audio au plus, 2 cœurs au maximum.
    La station la plus forte entre 300 et 1400 Hz est isolée (±100 Hz) et ramenée à 600 Hz."""

    TAUX = 3200
    PAS_S = 1.0
    ECART_NOTE = 60.0         # Hz : au-delà, deux fois de suite, c'est une autre station

    def __init__(self, texte: deque) -> None:
        self.texte = texte
        self.erreur = ""
        self.pret = False
        self.note = None
        self.silence = False
        self._taux = 0
        self._file: queue.Queue = queue.Queue(maxsize=200)
        self._fin = threading.Event()
        self._perte = threading.Event()
        self._fil = threading.Thread(target=self._boucle, name="deepcw", daemon=True)
        self._fil.start()

    # fil DSP : filtre et décimation seulement
    def recevoir(self, audio: np.ndarray, taux: int) -> None:
        if self.erreur:
            return
        if taux != self._taux:
            if taux % self.TAUX:
                self.erreur = f"audio à {taux} Hz non pris en charge"
                return
            self._taux, self._reste = taux, 0
            self._sos = signal.butter(8, 1450, fs=taux, output="sos")
            self._zi = np.zeros((self._sos.shape[0], 2))
        f = taux // self.TAUX
        y, self._zi = signal.sosfilt(self._sos, audio, zi=self._zi)
        bloc = y[self._reste::f].astype(np.float32)
        self._reste = (self._reste - len(audio)) % f
        try:
            self._file.put_nowait(bloc)
        except queue.Full:
            self._perte.set()           # trou dans le son : on repart de zéro plutôt que de recoller

    def arreter(self) -> None:
        self._fin.set()
        self._fil.join(timeout=3)

    @staticmethod
    def _charger():
        nom = "sdrmod_deepcw_engine"
        if nom not in sys.modules:
            spec = importlib.util.spec_from_file_location(nom, DOSSIER_DEEPCW / "engine.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[nom] = module           # dataclasses consulte sys.modules pendant le chargement
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(nom, None)
                raise
        return sys.modules[nom]

    def _nouveau(self, moteur, meta, session):
        d = moteur.Decoder.__new__(moteur.Decoder)      # une seule session ONNX, gardée d'une station à l'autre
        d.metadata, d.session, d.transcript = meta, session, ""
        d.stitcher = moteur.PosteriorStitcher(meta)
        return d

    def _chercher_note(self, audio: np.ndarray):
        """(note la plus forte en Hz, vrai si elle sort du bruit) sur les 6 dernières secondes."""
        x = audio[-6 * self.TAUX:]
        trames = np.lib.stride_tricks.sliding_window_view(x, 256)[::64] * np.hanning(256)
        p = np.mean(np.abs(np.fft.rfft(trames, axis=1)) ** 2, axis=0)
        f = np.fft.rfftfreq(256, 1 / self.TAUX)
        bande = np.flatnonzero((f >= 300) & (f <= 1400))
        i = bande[int(np.argmax(p[bande]))]
        note = float(np.sum(f[i - 1:i + 2] * p[i - 1:i + 2]) / (np.sum(p[i - 1:i + 2]) + 1e-20))
        return note, bool(p[i] > 4 * max(float(np.median(p[bande])), 1e-12))

    def _isoler(self, audio: np.ndarray, note: float) -> np.ndarray:
        n = len(audio)
        f = np.fft.fftfreq(n, 1 / self.TAUX)
        masque = np.clip((150 - np.abs(f - note)) / 50, 0, 1)        # fréquences positives : signal analytique
        z = np.fft.ifft(2 * np.fft.fft(audio) * masque)
        return (z * np.exp(2j * np.pi * (600 - note) * np.arange(n) / self.TAUX)).real.astype(np.float32)

    def _boucle(self) -> None:
        try:
            moteur = self._charger()
            meta = moteur.load_metadata(DOSSIER_DEEPCW / "model.onnx.json")
            if int(meta["sample_rate"]) != self.TAUX:
                raise ValueError("modèle inattendu")
            opt = moteur.ort.SessionOptions()
            opt.intra_op_num_threads, opt.inter_op_num_threads = 2, 1
            session = moteur.ort.InferenceSession(str(DOSSIER_DEEPCW / "model.onnx"), sess_options=opt,
                                                  providers=["CPUExecutionProvider"])
            self.pret = True
            dec, ailleurs = None, 0
            while not self._fin.is_set():
                if self._perte.is_set():
                    self._perte.clear()
                    dec = None
                try:
                    bloc = self._file.get(timeout=0.2)
                except queue.Empty:
                    continue
                if dec is None:
                    dec = self._nouveau(moteur, meta, session)
                    audio, note = np.zeros(0, np.float32), None
                    suivant = 2 * self.TAUX
                audio = np.concatenate((audio, bloc))
                if len(audio) < suivant:
                    continue
                self.silence = not np.any(audio[-self.TAUX:])           # squelch fermé
                vue, nette = self._chercher_note(audio)
                if nette and note is None:
                    note = vue
                elif nette and abs(vue - note) > self.ECART_NOTE:
                    ailleurs += 1
                    if ailleurs >= 2:                   # autre station : on finit celle-ci et on repart
                        ailleurs = 0
                        self.texte.append(" ")
                        dec, garde = self._nouveau(moteur, meta, session), 3 * self.TAUX
                        audio, note = audio[-garde:], vue
                else:
                    ailleurs = 0
                self.note = note if nette else None
                utile = nette and note is not None
                # sans note nette, on donne du silence : du bruit seul ressemble à des E et des T
                x = self._isoler(audio, note) if utile else np.zeros_like(audio)
                texte = dec.step(x, len(x))
                dec.transcript = "x" if dec.transcript else ""          # seul témoin d'espacement utile
                if texte:
                    self.texte.append(texte)
                suivant = len(audio) + int(self.PAS_S * self.TAUX)
                s = dec.stitcher                        # audio et états restent bornés
                decalage = s.context_start_frame
                if decalage:
                    enleve = decalage * s.hop_length
                    audio, suivant = audio[enleve:], suivant - enleve
                    for nom in ("row_base", "covered_end", "frozen_end", "committed_end"):
                        setattr(s, nom, getattr(s, nom) - decalage)
        except Exception as exc:
            self.erreur = str(exc) or type(exc).__name__


# ======================================================================= module
class DecodeurCW(Module):
    mode_conseille = "CW"     # pris à l'ouverture si le récepteur est dans un mode numérique (comme SDR Web)
    nom = "Décodeur CW"
    description = ("Décodage du Morse par réseau de neurones (CNN + GRU + CTC), robuste au bruit, "
                   "au QSB et à la manipulation manuelle. 10 à 42 WPM. Mode CW, squelch ouvert.")

    DUREE_FENETRE = 6.0      # s, comme à l'entraînement
    DUREE_PAS = 3.0          # s : on garde le milieu de chaque fenêtre

    def demarrer(self) -> None:
        self.poids = charger_poids()
        self._sos = None
        self._zi = None
        self._taux_entree = 0
        self._facteur = 1
        self._reste = 0                        # phase de la décimation entre blocs
        self._tampon = np.zeros(0, dtype=np.float32)
        self._echantillons_depuis = 0
        self._premiere = True
        self.texte: deque = deque()            # thread de décodage -> interface
        self.tonalite = None
        self.wpm = None
        self.contraste = None
        self.silence = False
        self.journal = None
        self.deepcw: MoteurDeepCW | None = None
        self._file: queue.Queue = queue.Queue(maxsize=3)
        self._actif = True
        self._fil = threading.Thread(target=self._boucle, name="decodeur-cw", daemon=True)
        self._fil.start()
        try:
            choix = self._fichier_moteur().read_text(encoding="utf-8").strip()
        except (OSError, AttributeError):
            choix = ""
        if choix != "integre" and deepcw_installe():        # par défaut : le plus précis des deux
            self.deepcw = MoteurDeepCW(self.texte)
        self.abonner("audio", self._sur_audio)

    # ------------------------------------------------------------- choix du décodeur
    def _fichier_moteur(self) -> Path:
        return Path(self.ctx.dossier_donnees("decodeur_cw")) / "moteur.txt"

    def choisir_moteur(self, nom: str) -> None:
        """« integre » ou « deepcw » ; choix retenu."""
        if nom == "deepcw" and not deepcw_installe():
            nom = "integre"
        if (nom == "deepcw") == (self.deepcw is not None):
            return
        ancien, self.deepcw = self.deepcw, None
        if ancien is not None:
            ancien.arreter()
        self._tampon = np.zeros(0, dtype=np.float32)        # pas de texte en double au changement
        self._echantillons_depuis, self._premiere = 0, True
        self.tonalite = None
        if nom == "deepcw":
            self.deepcw = MoteurDeepCW(self.texte)
        try:
            self._fichier_moteur().write_text(nom + "\n", encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------- thread DSP : rapide
    def _preparer_decimation(self, taux: int) -> None:
        self._taux_entree = taux
        self._facteur = max(1, round(taux / TAUX))
        self._sos = signal.butter(8, 3400, fs=taux, output="sos")
        self._zi = np.zeros((self._sos.shape[0], 2))
        self._reste = 0

    def _sur_audio(self, audio: np.ndarray, taux: int) -> None:
        moteur = self.deepcw
        if moteur is not None:
            moteur.recevoir(audio, taux)
            return
        if taux != self._taux_entree:
            self._preparer_decimation(taux)
        y, self._zi = signal.sosfilt(self._sos, audio, zi=self._zi)
        f = self._facteur
        y = y[self._reste::f]
        self._reste = (self._reste - len(audio)) % f
        self._tampon = np.concatenate((self._tampon, y.astype(np.float32)))
        self._echantillons_depuis += len(y)
        n_fen = int(self.DUREE_FENETRE * TAUX)
        if len(self._tampon) > n_fen:
            self._tampon = self._tampon[-n_fen:]
        if len(self._tampon) == n_fen and self._echantillons_depuis >= self.DUREE_PAS * TAUX:
            self._echantillons_depuis = 0
            try:
                self._file.put_nowait((self._tampon.copy(), self._premiere))
                self._premiere = False
            except queue.Full:
                pass

    # ------------------------------------------------------------- thread de décodage
    def _boucle(self) -> None:
        while self._actif:
            try:
                tache = self._file.get(timeout=0.5)
            except queue.Empty:
                continue
            if tache is None:
                break
            fenetre, premiere = tache
            self._decoder(fenetre, premiere)

    def _decoder(self, fenetre: np.ndarray, premiere: bool) -> None:
        if np.count_nonzero(fenetre) < 0.5 * len(fenetre):     # squelch fermé
            self.silence = True
            return
        self.silence = False
        car, tonalite, p_tonalite = pretraiter(fenetre)
        self.tonalite = tonalite
        dit = estimer_dit(p_tonalite)
        self.wpm = 1.2 / (dit * PAS / TAUX) if dit else None
        lp = np.log10(p_tonalite + 1e-12)
        self.contraste = 10 * (np.percentile(lp, 95) - np.percentile(lp, 20))
        logits = inferer(self.poids, car)
        pas_sortie = SOUS_ECHANTILLONNAGE * PAS / TAUX          # 16 ms par trame de sortie
        debut = 0.0 if premiere else (self.DUREE_FENETRE - self.DUREE_PAS) / 2
        fin = (self.DUREE_FENETRE + self.DUREE_PAS) / 2
        texte = "".join(c for t, c in decoder_ctc(logits) if debut <= t * pas_sortie < fin)
        if texte:
            self.texte.append(texte)

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        # Panneau compact dans la colonne des modules : 5 lignes de texte ; détaché par l'icône de sa
        # barre de titre, le texte prend toute la fenêtre.
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)
        self.zone = QPlainTextEdit()
        self.zone.setReadOnly(True)
        self.zone.setFont(QFont("DejaVu Sans Mono", 11))
        self.zone.setMaximumBlockCount(2000)
        self.zone.setPlaceholderText("Mode CW, squelch ouvert, cale-toi sur une station…")
        ligne_h = self.zone.fontMetrics().lineSpacing()
        self.zone.setMinimumHeight(5 * ligne_h + 12)
        self.zone.setMaximumHeight(5 * ligne_h + 12)
        self.zone.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        lay.addWidget(self.zone)
        self.etat = QLabel("—")
        self.etat.setWordWrap(True)
        lay.addWidget(self.etat)
        ligne = QHBoxLayout()
        ligne.addWidget(QLabel("Décodeur"))
        self.b_integre, self.b_deepcw = QPushButton("Intégré"), QPushButton("DeepCW")
        self.b_integre.setToolTip("Réseau du module : léger, 10 à 42 WPM, retard d'environ 4,5 s")
        present = deepcw_installe()
        self.b_deepcw.setEnabled(present)
        self.b_deepcw.setToolTip("DeepCW, d'e04 : réseau plus gros, retard de 3 à 5 s, plus de processeur" if present else
                                 "Pas installé sur ce PC : lancer outils/deepcw/installer.sh du dépôt sdr-modulaire")
        self.groupe_moteur = QButtonGroup(w)
        for b, nom in ((self.b_integre, "integre"), (self.b_deepcw, "deepcw")):
            b.setCheckable(True)
            self.groupe_moteur.addButton(b)
            b.clicked.connect(lambda _=False, n=nom: self.choisir_moteur(n))
            ligne.addWidget(b, 1)
        (self.b_deepcw if self.deepcw is not None else self.b_integre).setChecked(True)
        lay.addLayout(ligne)
        ligne = QHBoxLayout()
        b_cw = QPushButton("Mode CW")
        b_cw.clicked.connect(lambda: self.ctx.regler_mode("CW"))
        b_eff = QPushButton("Effacer")
        b_eff.clicked.connect(self.effacer)
        b_cop = QPushButton("Copier")
        b_cop.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.zone.toPlainText()))
        self.c_journal = QCheckBox("Journal")
        self.c_journal.setToolTip("Enregistre le texte décodé, horodaté, dans le dossier du module")
        self.c_journal.toggled.connect(self._basculer_journal)
        for b in (b_cw, b_eff, b_cop, self.c_journal):
            ligne.addWidget(b)
        lay.addLayout(ligne)
        self.minuterie = QTimer(w, interval=250, timeout=self._rafraichir)
        self.minuterie.start()
        return w

    def effacer(self) -> None:
        self.zone.clear()

    def _rafraichir(self) -> None:
        while self.texte:
            morceau = self.texte.popleft()
            self.zone.moveCursor(QTextCursor.End)
            fin_actuelle = self.zone.toPlainText()[-1:] if self.zone.toPlainText() else " "
            if fin_actuelle == " ":
                morceau = morceau.lstrip(" ")
            morceau = morceau.replace("  ", " ")
            self.zone.insertPlainText(morceau)
            self.zone.moveCursor(QTextCursor.End)
            if self.journal:
                self.journal.write(morceau)
                self.journal.flush()
        if self.ctx.mode() not in ("CW", "USB", "LSB"):
            self.etat.setText(f"Mode {self.ctx.mode()} : passe en CW pour décoder")
        elif self.deepcw is not None:
            d = self.deepcw
            if d.erreur:
                self.etat.setText(f"DeepCW indisponible : {d.erreur}. Choisis « Intégré ».")
            elif not d.pret:
                self.etat.setText("DeepCW : chargement…")
            elif d.silence:
                self.etat.setText("DeepCW · squelch fermé : ouvre-le pour décoder")
            elif d.note is None:
                self.etat.setText("DeepCW · en attente d'une station…")
            else:
                self.etat.setText(f"DeepCW · tonalité {d.note:.0f} Hz")
        elif self.silence:
            self.etat.setText("Squelch fermé : ouvre-le pour décoder")
        elif self.tonalite is None:
            self.etat.setText("En attente de 6 s d'audio…")
        else:
            wpm = f"~{self.wpm:.0f} WPM" if self.wpm else "vitesse ?"
            self.etat.setText(f"Tonalité {self.tonalite:.0f} Hz · {wpm} · contraste {self.contraste:.0f} dB")

    def _basculer_journal(self, actif: bool) -> None:
        if actif:
            nom = time.strftime("cw_%Y%m%d.txt")
            self.journal = open(self.ctx.dossier_donnees("decodeur_cw") / nom, "a", encoding="utf-8")
            self.journal.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')} "
                               f"{self.ctx.frequence() / 1e6:.4f} MHz] ")
        elif self.journal:
            self.journal.close()
            self.journal = None

    def arreter(self) -> None:
        self._actif = False
        if self.deepcw is not None:
            self.deepcw.arreter()
            self.deepcw = None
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


# ======================================================================= poids du réseau
# npz float16 compressé (zlib) puis base64
POIDS = [
# @@POIDS@@
]
