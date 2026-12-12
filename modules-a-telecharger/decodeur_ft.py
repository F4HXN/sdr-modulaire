"""Réception FT8, FT4 et FT2 en USB avec le moteur jt9 de WSJT-X.

FT8 et FT4 : jt9 de WSJT-X. FT2 (mode expérimental, FT4 accéléré deux fois, créneaux de 3,75 s) :
jt9 de WSJT-X Improved 3.1 ou plus récent, seul à le décoder (option -2). Le module cherche ce jt9
dans $SDRMOD_JT9_FT2, le PATH, ~/.local/lib/wsjtx-improved/ et /usr/bin, en lisant le fichier
sans l'exécuter.
"""

from __future__ import annotations

import functools
import math
import os
import re
import shutil
import subprocess
import time
import wave
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)
from scipy.signal import resample_poly

from sdrmod.modules import Module

# mode : (durée d'un créneau en s, option de jt9)
MODES = {"FT8": (15, "-8"), "FT4": (7.5, "-5"), "FT2": (3.75, "-2")}
TAUX_JT9 = 12_000
# Fréquences d'appel (Hz) des tables par défaut de WSJT-X (FT8, FT4) et de WSJT-X Improved 3.1 (FT2,
# « provisoires », Région 1 : le 3,578 MHz du FT2 n'est prévu qu'en Région 3). Mode absent : pas d'usage.
BANDES = [
    ("160 m", {"FT8": 1_840_000, "FT2": 1_843_000}),
    ("80 m", {"FT8": 3_573_000, "FT4": 3_575_000}),
    ("60 m", {"FT8": 5_357_000, "FT4": 5_357_000, "FT2": 5_357_000}),
    ("40 m", {"FT8": 7_074_000, "FT4": 7_047_500, "FT2": 7_052_000}),
    ("30 m", {"FT8": 10_136_000, "FT4": 10_140_000, "FT2": 10_144_000}),
    ("20 m", {"FT8": 14_074_000, "FT4": 14_080_000, "FT2": 14_084_000}),
    ("17 m", {"FT8": 18_100_000, "FT4": 18_104_000, "FT2": 18_108_000}),
    ("15 m", {"FT8": 21_074_000, "FT4": 21_140_000, "FT2": 21_144_000}),
    ("12 m", {"FT8": 24_915_000, "FT4": 24_919_000, "FT2": 24_923_000}),
    ("10 m", {"FT8": 28_074_000, "FT4": 28_180_000, "FT2": 28_184_000}),
    ("6 m", {"FT8": 50_313_000, "FT4": 50_318_000, "FT2": 50_320_000}),
    ("4 m", {"FT8": 70_154_000}),
    ("2 m", {"FT8": 144_174_000, "FT4": 144_170_000, "FT2": 144_177_000}),
    ("70 cm", {"FT8": 432_174_000}),
]


def frequence_bande(bande: str, mode: str) -> int | None:
    """Fréquence d'appel d'une bande dans un mode, ou None."""
    for nom, frequences in BANDES:
        if nom == bande:
            return frequences.get(mode)
    return None


def bande_de(frequence: float, mode: str) -> str | None:
    """Bande dont la fréquence d'appel (à 500 Hz près) est celle du VFO dans ce mode, ou None."""
    for nom, frequences in BANDES:
        f = frequences.get(mode)
        if f is not None and abs(frequence - f) < 500:
            return nom
    return None


def mode_de(frequence: float) -> str:
    """Mode dont la fréquence d'appel est celle du VFO (FT8 d'abord), FT8 sinon."""
    return next((mode for mode in MODES if bande_de(frequence, mode)), "FT8")


@functools.lru_cache(maxsize=None)
def gere_ft2(chemin: str) -> bool:
    """Le jt9 sait-il décoder le FT2 ? Lu dans le fichier (décodeur decft2), sans l'exécuter."""
    try:
        with open(chemin, "rb") as f:
            return b"decft2" in f.read()
    except OSError:
        return False


def jt9_ft2() -> str | None:
    """Premier jt9 capable de décoder le FT2 (WSJT-X Improved 3.1 ou plus), ou None."""
    candidats = [os.environ.get("SDRMOD_JT9_FT2"), shutil.which("jt9"),
                 str(Path.home() / ".local/lib/wsjtx-improved/jt9"), "/usr/bin/jt9"]
    for chemin in candidats:
        if chemin and os.path.isfile(chemin) and os.access(chemin, os.X_OK) and gere_ft2(chemin):
            return chemin
    return None


# FT8 « ~ », FT4 « + », FT2 « * » (jt9 de WSJT-X Improved)
MESSAGE = re.compile(r"^\d{6}\s+(-?\d+)\s+([+-]?[\d.]+)\s+(\d+)\s+[~+*]\s+(.+)$")


def decoder(executable, dossier: Path, signal, taux: int, utc: float, mode: str) -> list[str]:
    """Convertit un créneau en WAV 12 kHz et extrait les lignes décodées par jt9."""
    duree, option = MODES[mode]
    heure = time.strftime("%H:%M:%S", time.gmtime(utc))
    fichier = dossier / time.strftime("%y%m%d_%H%M%S.wav", time.gmtime(utc))
    diviseur = math.gcd(taux, TAUX_JT9)
    audio = resample_poly(signal, TAUX_JT9 // diviseur, taux // diviseur)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    with wave.open(str(fichier), "wb") as wav:
        wav.setparams((1, 2, TAUX_JT9, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    try:
        resultat = subprocess.run(
            [executable, option, "-d", "3", "-p", f"{duree:g}",
             "-a", str(dossier), "-t", str(dossier), str(fichier)],
            cwd=dossier, capture_output=True, text=True, errors="replace", timeout=max(10, 2 * duree),
            check=True,
        )
    finally:
        fichier.unlink(missing_ok=True)
    lignes = set()
    for ligne in resultat.stdout.splitlines():
        correspondance = MESSAGE.match(ligne.strip())
        if correspondance:
            snr, dt, hz, texte = correspondance.groups()
            lignes.add((int(hz), int(snr), float(dt), texte.strip()))
    return [f"{heure}  {snr:+3d}  {dt:+4.1f}  {hz:4d} Hz  {texte}"
            for hz, snr, dt, texte in sorted(lignes)]


class DecodeurFT(Module):
    nom = "Décodeur FT8 / FT4 / FT2"
    description = ("Décode les messages FT8, FT4 et FT2 reçus en USB avec jt9 (WSJT-X ; FT2 : WSJT-X Improved 3.1). "
                   "Horloge UTC synchronisée requise.")

    def demarrer(self) -> None:
        jt9 = shutil.which("jt9")
        self.executables = {"FT8": jt9, "FT4": jt9, "FT2": jt9_ft2()}
        self.executable = jt9 or self.executables["FT2"]
        frequence = self.ctx.frequence()
        mode = mode_de(frequence)
        self.reglage = (mode, frequence, self.ctx.mode(), 0)
        self.tampon = None
        self.fin_audio = None
        self.flux = None
        self.dernier_audio = 0
        self.bilan = None
        self.travaux = Queue(maxsize=1)
        self.resultats = Queue(maxsize=4)
        self.fin = Event()
        if self.executable:
            self.abonner("vfo", self._vfo)
            self.abonner("audio", self._audio)
            Thread(target=self._travail, name="FT8/FT4/FT2", daemon=True).start()

    def _vfo(self, frequence: float, mode: str) -> None:
        if self.reglage[1:3] != (frequence, mode):
            self.reglage = (self.reglage[0], frequence, mode, self.reglage[3] + 1)

    def _audio(self, audio, taux: int) -> None:
        self._recevoir(audio, taux, time.time_ns())

    def _recevoir(self, audio, taux: int, maintenant: int) -> None:
        reglage = self.reglage
        mode, _, radio, _ = reglage
        if radio != "USB" or not len(audio):
            return
        taille = round(taux * MODES[mode][0])
        arrivee = maintenant * taux // 1_000_000_000 - len(audio)
        flux = (reglage, taux)
        if self.flux != flux or self.fin_audio is None or abs(arrivee - self.fin_audio) > taux / 2:
            self.flux, self.fin_audio, self.tampon = flux, arrivee, None
        debut = self.fin_audio
        self.fin_audio = debut + len(audio)
        self.dernier_audio = maintenant
        i = 0
        while i < len(audio):
            instant = debut + i
            position = instant % taille
            n = min(len(audio) - i, taille - position)
            if position == 0:
                self.tampon = np.empty(taille, dtype=np.float32)
            if self.tampon is not None:
                self.tampon[position:position + n] = audio[i:i + n]
                if position + n == taille:
                    utc = (instant - position) / taux
                    try:
                        self.travaux.put_nowait((reglage, self.tampon, taux, utc))
                    except Full:
                        pass
                    self.tampon = None
            i += n

    def _travail(self) -> None:
        with TemporaryDirectory(prefix="sdrmod-ft-") as dossier:
            while not self.fin.is_set():
                try:
                    reglage, signal, taux, utc = self.travaux.get(timeout=0.2)
                except Empty:
                    continue
                if reglage != self.reglage or not self.executables[reglage[0]]:
                    continue
                try:
                    lignes = decoder(self.executables[reglage[0]], Path(dossier), signal, taux, utc, reglage[0])
                    heure = time.strftime("%H:%M:%S", time.gmtime(utc))
                    bilan = f"{heure} UTC · {len(lignes)} message(s)"
                except (OSError, subprocess.SubprocessError) as erreur:
                    lignes, bilan = [], f"Erreur jt9 : {erreur}"
                try:
                    self.resultats.put_nowait((reglage, lignes, bilan))
                except Full:
                    pass

    def creer_widget(self) -> QWidget:
        panneau = QWidget()
        panneau.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.disposition = QVBoxLayout(panneau)
        self.disposition.setContentsMargins(4, 4, 4, 4)
        self.contenu = QWidget()
        self.disposition.addWidget(self.contenu)
        layout = QVBoxLayout(self.contenu)
        layout.setContentsMargins(0, 0, 0, 0)
        ligne = QHBoxLayout()
        self.choix = QComboBox()
        self.choix.addItems(list(MODES))
        self.choix.setCurrentText(self.reglage[0])
        self.choix.setAccessibleName("Mode numérique")
        self.choix.currentTextChanged.connect(self._choisir)
        self.bande = QComboBox()
        self.bande.setAccessibleName("Bande")
        self.bande.setToolTip("Accorde le récepteur en USB sur la fréquence d'appel de la bande")
        self.bande.activated.connect(self._accorder)
        self._remplir_bandes()
        effacer = QPushButton("Effacer")
        effacer.clicked.connect(lambda: self.zone.clear())
        self.ouvrir = QPushButton("Agrandir")
        self.ouvrir.clicked.connect(self.agrandir)
        self.reduire = QPushButton("Réduire")
        self.reduire.hide()
        for bouton in (self.choix, self.bande, effacer, self.ouvrir, self.reduire):
            ligne.addWidget(bouton)
        layout.addLayout(ligne)
        self.zone = QPlainTextEdit()
        self.zone.setFont(QFont("DejaVu Sans Mono", 10))
        self.zone.setReadOnly(True)
        self.zone.setMaximumBlockCount(200)
        self.zone.setPlaceholderText("UTC · dB · Δt · fréquence audio · message")
        self.hauteur_fenetre = self.zone.maximumHeight()
        self.hauteur_apercu = 4 * self.zone.fontMetrics().lineSpacing() + 12
        self.zone.setMaximumHeight(self.hauteur_apercu)
        layout.addWidget(self.zone, 1)
        self.etat = QLabel()
        self.etat.setWordWrap(True)
        layout.addWidget(self.etat)
        self.dialogue = QDialog(panneau, Qt.WindowType.Window)
        self.dialogue.setWindowTitle("Décodeur FT8 / FT4 / FT2 — SDR Modulaire")
        self.dialogue.resize(850, 420)
        self.disposition_dialogue = QVBoxLayout(self.dialogue)
        self.dialogue.finished.connect(self._ranger)
        self.reduire.clicked.connect(self.dialogue.close)
        self.minuterie = QTimer(panneau, interval=250, timeout=self._rafraichir)
        self.minuterie.start()
        self._rafraichir()
        return panneau

    def _remplir_bandes(self) -> None:
        """Liste des bandes du mode choisi ; « Bande… » quand le VFO n'est sur aucune fréquence d'appel."""
        mode = self.reglage[0]
        self.bande.blockSignals(True)
        self.bande.clear()
        self.bande.addItem("Bande…", None)
        for nom, frequences in BANDES:
            f = frequences.get(mode)
            if f is not None:
                self.bande.addItem(f"{nom} · {f / 1e6:.{3 if f % 1000 == 0 else 4}f}".replace(".", ","), nom)
        self.bande.blockSignals(False)
        self._suivre_vfo()

    def _suivre_vfo(self) -> None:
        i = self.bande.findData(bande_de(self.reglage[1], self.reglage[0]))
        i = max(i, 0)
        if self.bande.currentIndex() != i:
            self.bande.setCurrentIndex(i)

    def _accorder(self, index: int) -> None:
        f = frequence_bande(self.bande.itemData(index), self.reglage[0])
        if f is not None:
            self.ctx.regler_mode("USB")
            self.ctx.regler_frequence(f)
            self._suivre_vfo()

    def _choisir(self, mode: str) -> None:
        bande = bande_de(self.reglage[1], self.reglage[0])
        self.reglage = (mode, *self.reglage[1:3], self.reglage[3] + 1)
        self.zone.clear()
        self._remplir_bandes()
        f = frequence_bande(bande, mode) if bande else None
        if f is not None:                                # même bande, fréquence d'appel de l'autre mode
            self.ctx.regler_mode("USB")
            self.ctx.regler_frequence(f)
            self._suivre_vfo()

    def agrandir(self) -> None:
        self.disposition.removeWidget(self.contenu)
        self.disposition_dialogue.addWidget(self.contenu)
        self.zone.setMaximumHeight(self.hauteur_fenetre)
        self.zone.setFont(QFont("DejaVu Sans Mono", 14))
        self.ouvrir.hide()
        self.reduire.show()
        self.dialogue.show()
        self.contenu.show()
        self.reduire.setFocus()

    def _ranger(self) -> None:
        self.disposition_dialogue.removeWidget(self.contenu)
        self.disposition.addWidget(self.contenu)
        self.contenu.show()
        self.zone.setMaximumHeight(self.hauteur_apercu)
        self.zone.setFont(QFont("DejaVu Sans Mono", 10))
        self.reduire.hide()
        self.ouvrir.show()

    def _rafraichir(self) -> None:
        self._suivre_vfo()
        while True:
            try:
                reglage, lignes, bilan = self.resultats.get_nowait()
            except Empty:
                break
            if reglage == self.reglage:
                self.bilan = (reglage, bilan)
                if lignes:
                    self.zone.appendPlainText("\n".join(lignes))
        if not self.executable:
            statut = "jt9 introuvable. Installez WSJT-X."
        elif not self.executables[self.reglage[0]]:
            statut = ("FT2 : jt9 de WSJT-X Improved 3.1 introuvable. Installez WSJT-X Improved, "
                      "ou placez son jt9 dans ~/.local/lib/wsjtx-improved/.")
        elif self.reglage[2] != "USB":
            statut = "Choisissez une bande : le récepteur passe en USB sur la fréquence d'appel."
        elif time.time_ns() - self.dernier_audio > 1_000_000_000:
            statut = "En attente du signal audio."
        elif self.bilan and self.bilan[0] == self.reglage:
            statut = self.bilan[1]
        else:
            statut = "En attente d’un créneau UTC complet. Vérifiez l’horloge système."
        if self.etat.text() != statut:
            self.etat.setText(statut)

    def arreter(self) -> None:
        self.fin.set()
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
            self.dialogue.close()
