"""Réception WSPR en USB avec le décodeur wsprd de WSJT-X.

Les balises WSPR émettent 110,6 s à partir de la seconde 1 de chaque minute paire (UTC),
dans une fenêtre de 200 Hz autour de 1500 Hz audio au-dessus de la fréquence d'accord
(USB). Le module enregistre les 114 premières secondes de chaque cycle de 2 min, les
passe à wsprd (12 kHz) dans un fil à part et affiche les stations entendues : heure,
rapport signal/bruit, décalage de temps, fréquence, dérive, indicatif, locator, puissance,
et la distance si le locator de la station est renseigné.

Dépendance externe : wsprd (paquet wsjtx). Horloge UTC synchronisée à une ou deux secondes près.
Diagnostic : SDRMOD_WSPR_GARDER=<dossier> garde le WAV 12 kHz de chaque cycle (à redécoder avec wsprd).
"""

from __future__ import annotations

import csv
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
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)
from scipy.signal import resample_poly

from sdrmod.modules import Module

TAUX_WSPRD = 12_000
CYCLE = 120                 # s : un cycle WSPR, commencé à chaque minute paire UTC
ENREGISTRE = 114            # s enregistrées dans le cycle (émission de 110,6 s à partir de la seconde 1)
# Fréquences d'accord WSPR en USB (Hz), table par défaut de WSJT-X.
BANDES = [
    ("2200 m", 136_000), ("630 m", 474_200), ("160 m", 1_836_600), ("80 m", 3_568_600),
    ("60 m", 5_287_200), ("40 m", 7_038_600), ("30 m", 10_138_700), ("20 m", 14_095_600),
    ("17 m", 18_104_600), ("15 m", 21_094_600), ("12 m", 24_924_600), ("10 m", 28_124_600),
    ("6 m", 50_293_000), ("4 m", 70_091_000), ("2 m", 144_489_000), ("70 cm", 432_300_000),
]
COLONNES = ["UTC", "dB", "Δt", "Fréquence", "Dérive", "Indicatif", "Locator", "dBm", "km"]
# Colonnes masquées une à une quand le tableau manque de largeur (UTC, dB, indicatif et locator restent).
MASQUABLES = [4, 2, 7, 3, 8]
# Ligne de wsprd : « 1348  -5 -0.4  18.106125 -1  EB1A IN53 27 » ; locator absent pour
# les indicatifs composés (« PJ4/K1ABC 33 »), entre chevrons pour un indicatif haché.
LIGNE = re.compile(r"^(\d{4})\s+(-?\d+)\s+(-?[\d.]+)\s+([\d.]+)\s+(-?\d+)\s+(.+?)\s*$")


class Souple(QWidget):
    """Conteneur qui prévient à chaque changement de largeur (disposition responsive)."""

    def __init__(self, rappel) -> None:
        super().__init__()
        self.rappel = rappel

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self.rappel()
        QTimer.singleShot(0, self.rappel)    # une fois les enfants (tableau) redimensionnés


def bande_de(frequence: float) -> str | None:
    """Bande dont la fréquence d'accord WSPR est celle du VFO (à 500 Hz près), ou None."""
    for nom, f in BANDES:
        if abs(frequence - f) < 500:
            return nom
    return None


def locator_valide(texte: str) -> bool:
    return bool(re.fullmatch(r"[A-Ra-r]{2}\d{2}([A-Xa-x]{2})?", texte or ""))


def position(locator: str) -> tuple[float, float]:
    """Centre d'un carré Maidenhead (4 ou 6 caractères) : (latitude, longitude) en degrés."""
    l = locator.upper()
    lon = (ord(l[0]) - 65) * 20 - 180 + int(l[2]) * 2
    lat = (ord(l[1]) - 65) * 10 - 90 + int(l[3])
    if len(l) >= 6:
        lon += (ord(l[4]) - 65) * 5 / 60 + 2.5 / 60
        lat += (ord(l[5]) - 65) * 2.5 / 60 + 1.25 / 60
    else:
        lon, lat = lon + 1, lat + 0.5
    return lat, lon


def distance_km(a: str, b: str) -> int | None:
    if not (locator_valide(a) and locator_valide(b)):
        return None
    (la1, lo1), (la2, lo2) = (map(math.radians, position(x)) for x in (a, b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return round(2 * 6371 * math.asin(min(1.0, math.sqrt(h))))


def lire_ligne(ligne: str) -> dict | None:
    """Une ligne de wsprd → dict (heure, snr, dt, frequence Hz, derive, indicatif, locator, dbm)."""
    m = LIGNE.match(ligne.strip())
    if not m:
        return None
    hhmm, snr, dt, mhz, derive, message = m.groups()
    mots = message.split()
    if not mots or not mots[-1].lstrip("-").isdigit():
        return None
    dbm, mots = int(mots[-1]), mots[:-1]
    indicatif = mots[0] if mots else ""
    locator = mots[1] if len(mots) > 1 and locator_valide(mots[1]) else ""
    return {"heure": f"{hhmm[:2]}:{hhmm[2:]}", "snr": int(snr), "dt": float(dt),
            "frequence": round(float(mhz) * 1e6), "derive": int(derive),
            "indicatif": indicatif, "locator": locator, "dbm": dbm}


def decoder(executable: str, dossier: Path, donnees: Path, signal, taux: int, utc: float,
            accord: float, profond: bool = False) -> list[dict]:
    """Convertit un cycle en WAV 12 kHz nommé à son heure UTC et le passe à wsprd.

    `donnees` garde la table des indicatifs hachés de wsprd d'un cycle à l'autre."""
    nom = time.strftime("%y%m%d_%H%M", time.gmtime(utc))
    fichier = dossier / f"{nom}.wav"
    diviseur = math.gcd(taux, TAUX_WSPRD)
    audio = resample_poly(signal, TAUX_WSPRD // diviseur, taux // diviseur)
    crete = float(np.max(np.abs(audio))) if len(audio) else 0.0
    if crete > 0:
        audio = audio * (0.5 / crete)          # wsprd travaille en 16 bits : niveau ramené sans saturer
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    with wave.open(str(fichier), "wb") as wav:
        wav.setparams((1, 2, TAUX_WSPRD, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    commande = [executable, "-a", str(donnees), "-f", f"{accord / 1e6:.6f}"]
    if profond:
        commande.append("-d")
    try:
        resultat = subprocess.run([*commande, str(fichier)], cwd=dossier, capture_output=True,
                                  text=True, errors="replace", timeout=110, check=True)
    finally:
        garder = os.environ.get("SDRMOD_WSPR_GARDER")     # diagnostic : dossier où garder les WAV
        if garder and fichier.exists():
            shutil.copy(fichier, Path(garder) / fichier.name)
        fichier.unlink(missing_ok=True)
    stations, vues = [], set()
    for ligne in resultat.stdout.splitlines():
        d = lire_ligne(ligne)
        if d and (d["indicatif"], d["frequence"] // 10) not in vues:
            vues.add((d["indicatif"], d["frequence"] // 10))
            stations.append(d)
    return sorted(stations, key=lambda d: d["frequence"])


class DecodeurWSPR(Module):
    nom = "Décodeur WSPR"
    description = ("Décode les balises WSPR reçues en USB avec wsprd (WSJT-X), cycle de 2 min aux minutes "
                   "paires : indicatif, locator, puissance, signal/bruit, distance. Horloge UTC synchronisée requise.")

    def demarrer(self) -> None:
        self.executable = shutil.which("wsprd")
        self.donnees = self.ctx.dossier_donnees("decodeur_wspr")
        self.locator = self._lire_locator()
        self.profond = False
        self.reglage = (self.ctx.frequence(), self.ctx.mode(), 0)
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
            Thread(target=self._travail, name="WSPR", daemon=True).start()

    # ------------------------------------------------------------ réglages gardés
    def _lire_locator(self) -> str:
        try:
            texte = (self.donnees / "locator.txt").read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return texte if locator_valide(texte) else ""

    def _garder_locator(self, texte: str) -> None:
        texte = texte.strip()
        if texte and not locator_valide(texte):
            return
        self.locator = texte.upper()[:2] + texte[2:4] + texte[4:6].lower()
        (self.donnees / "locator.txt").write_text(self.locator + "\n", encoding="utf-8")

    # ------------------------------------------------------------ bus (thread DSP)
    def _vfo(self, frequence: float, mode: str) -> None:
        if self.reglage[:2] != (frequence, mode):
            self.reglage = (frequence, mode, self.reglage[2] + 1)

    def _audio(self, audio, taux: int) -> None:
        self._recevoir(audio, taux, time.time_ns())

    def _recevoir(self, audio, taux: int, maintenant: int) -> None:
        """Range l'audio dans le cycle UTC en cours ; à la seconde 114, le cycle part au décodage."""
        reglage = self.reglage
        if reglage[1] != "USB" or not len(audio):
            return
        cycle, utile = taux * CYCLE, taux * ENREGISTRE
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
            pos = instant % cycle
            if pos >= utile:                      # fin du cycle (114 → 120 s) : rien à garder
                i += min(len(audio) - i, cycle - pos)
                continue
            n = min(len(audio) - i, utile - pos)
            if pos == 0:
                self.tampon = np.empty(utile, dtype=np.float32)
            if self.tampon is not None:
                self.tampon[pos:pos + n] = audio[i:i + n]
                if pos + n == utile:
                    utc = (instant - pos) / taux
                    try:
                        self.travaux.put_nowait((reglage, self.tampon, taux, utc))
                    except Full:
                        pass
                    self.tampon = None
            i += n

    # ------------------------------------------------------------ décodage (fil à part)
    def _travail(self) -> None:
        with TemporaryDirectory(prefix="sdrmod-wspr-") as dossier:
            while not self.fin.is_set():
                try:
                    reglage, signal, taux, utc = self.travaux.get(timeout=0.2)
                except Empty:
                    continue
                if reglage != self.reglage:
                    continue
                heure = time.strftime("%H:%M", time.gmtime(utc))
                try:
                    stations = decoder(self.executable, Path(dossier), self.donnees, signal, taux, utc,
                                       reglage[0], self.profond)
                    bilan = f"Cycle de {heure} UTC : {len(stations)} station{'s' if len(stations) > 1 else ''}"
                except (OSError, subprocess.SubprocessError) as erreur:
                    stations, bilan = [], f"Erreur wsprd : {erreur}"
                for d in stations:
                    d["date"] = time.strftime("%Y-%m-%d", time.gmtime(utc))
                    d["km"] = distance_km(self.locator, d["locator"])
                if stations:
                    self._journal(stations)
                try:
                    self.resultats.put_nowait((reglage, stations, bilan))
                except Full:
                    pass

    def _journal(self, stations: list[dict]) -> None:
        """Ajoute les stations au journal CSV du module (un fichier par mois)."""
        fichier = self.donnees / f"wspr-{stations[0]['date'][:7]}.csv"
        neuf = not fichier.exists()
        with open(fichier, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f, delimiter=";")
            if neuf:
                w.writerow(["date", "utc", "snr_db", "dt_s", "frequence_hz", "derive_hz",
                            "indicatif", "locator", "puissance_dbm", "distance_km"])
            for d in stations:
                w.writerow([d["date"], d["heure"], d["snr"], d["dt"], d["frequence"], d["derive"],
                            d["indicatif"], d["locator"], d["dbm"], "" if d["km"] is None else d["km"]])

    # ------------------------------------------------------------ interface
    def creer_widget(self) -> QWidget:
        panneau = QWidget()
        panneau.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)   # le tableau prend la hauteur libre
        self.disposition = QVBoxLayout(panneau)
        self.disposition.setContentsMargins(4, 4, 4, 4)
        self.contenu = Souple(self._adapter)
        self.contenu.setMinimumWidth(200)    # peut rétrécir : _adapter répartit alors les commandes
        self.disposition.addWidget(self.contenu)
        layout = QVBoxLayout(self.contenu)
        layout.setContentsMargins(0, 0, 0, 0)

        self.lignes = QVBoxLayout()
        self.lignes.setSpacing(4)
        self.repartition: list[int] = []
        self.dialogue_ouvert = False
        self.bande = QComboBox()
        self.bande.setAccessibleName("Bande")
        self.bande.setToolTip("Accorde le récepteur en USB sur la fréquence d'accord WSPR de la bande")
        self.bande.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.bande.setMinimumContentsLength(14)
        self.bande.addItem("Bande…", None)
        for nom, f in BANDES:
            self.bande.addItem(f"{nom} · {f / 1e6:.4f}".replace(".", ","), nom)
        self.bande.activated.connect(self._accorder)
        self.l_locator = QLineEdit(self.locator)
        self.l_locator.setPlaceholderText("Mon locator")
        self.l_locator.setToolTip("Locator de la station (4 ou 6 caractères) : distance des stations entendues")
        self.l_locator.setMaxLength(6)
        self.l_locator.setFixedWidth(90)
        self.l_locator.editingFinished.connect(lambda: self._garder_locator(self.l_locator.text()))
        self.c_profond = QComboBox()
        self.c_profond.addItems(["Normal", "Profond"])
        self.c_profond.setToolTip("Profond : wsprd -d, quelques stations faibles de plus, décodage plus long")
        self.c_profond.currentIndexChanged.connect(lambda i: setattr(self, "profond", i == 1))
        effacer = QPushButton("Effacer")
        effacer.clicked.connect(lambda: self.table.setRowCount(0))
        dossier = QPushButton("Journal")
        dossier.setToolTip(f"Ouvrir le dossier du journal CSV ({self.donnees})")
        dossier.clicked.connect(lambda: subprocess.Popen(["xdg-open", str(self.donnees)]))
        self.ouvrir = QPushButton("Agrandir")
        self.ouvrir.clicked.connect(self.agrandir)
        self.reduire = QPushButton("Réduire")
        self.commandes = [self.bande, self.l_locator, self.c_profond, effacer, dossier, self.ouvrir, self.reduire]
        layout.addLayout(self.lignes)
        self._repartir(1_000_000)

        self.table = QTableWidget(0, len(COLONNES))
        self.table.setHorizontalHeaderLabels(COLONNES)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)   # largeurs posées par _adapter
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setMinimumWidth(10)
        self.table.horizontalHeader().setMinimumSectionSize(24)
        self.table.setFont(QFont("DejaVu Sans Mono", 9))
        self.table.setMinimumHeight(6 * self.table.fontMetrics().lineSpacing() + 40)   # au moins 6 lignes
        layout.addWidget(self.table, 1)
        self.etat = QLabel()
        self.etat.setStyleSheet("color: #8899aa")
        self.etat.setWordWrap(True)
        layout.addWidget(self.etat)

        self.dialogue = QDialog(panneau, Qt.WindowType.Window)
        self.dialogue.setWindowTitle("Décodeur WSPR — SDR Modulaire")
        self.dialogue.resize(900, 480)
        self.dialogue.setMinimumSize(240, 200)
        self.disposition_dialogue = QVBoxLayout(self.dialogue)
        self.dialogue.finished.connect(self._ranger)
        self.reduire.clicked.connect(self.dialogue.close)
        self.minuterie = QTimer(panneau, interval=250, timeout=self._rafraichir)
        self.minuterie.start()
        self._rafraichir()
        return panneau

    # ------------------------------------------------------- responsive
    def _repartir(self, largeur: int) -> None:
        """Commandes sur autant de lignes qu'il faut pour tenir dans la largeur."""
        cache = self.ouvrir if self.dialogue_ouvert else self.reduire
        visibles = [w for w in self.commandes if w is not cache]
        espace = self.lignes.spacing()
        repartition, ligne, occupe = [], 0, 0
        for w in visibles:
            l = min(w.sizeHint().width(), w.maximumWidth())
            if occupe and occupe + espace + l > largeur:
                repartition.append(ligne)
                ligne, occupe = 0, 0
            ligne += 1
            occupe += (espace if occupe else 0) + l
        repartition.append(ligne)
        repartition = [sum(repartition[:i + 1]) for i in range(len(repartition))]
        repartition.append(self.dialogue_ouvert)
        if repartition == self.repartition:
            return
        self.repartition = repartition
        while self.lignes.count():
            ancienne = self.lignes.takeAt(0).layout()
            while ancienne.count():
                ancienne.takeAt(0)
            ancienne.deleteLater()
        debut = 0
        for fin in repartition[:-1]:
            h = QHBoxLayout()
            h.setSpacing(espace)
            for w in visibles[debut:fin]:
                h.addWidget(w)
            self.lignes.addLayout(h)
            debut = fin
        cache.setParent(self.contenu)     # le bouton caché reste rattaché au conteneur
        cache.hide()

    def _adapter(self) -> None:
        """Largeur disponible → commandes réparties, colonnes secondaires masquées si besoin."""
        if not hasattr(self, "table"):
            return
        self._repartir(self.contenu.width())
        if self.dialogue_ouvert:            # fenêtre des résultats : texte à la mesure de la fenêtre
            taille = max(10, min(18, round(self.dialogue.width() / 60)))
            if self.table.font().pointSize() != taille:
                self.table.setFont(QFont("DejaVu Sans Mono", taille))
        entete = self.table.horizontalHeader()
        largeurs = [max(entete.sectionSizeHint(c), self.table.sizeHintForColumn(c), entete.minimumSectionSize()) + 6
                    for c in range(len(COLONNES))]
        dispo = self.table.viewport().width()
        masquees = set()
        for c in MASQUABLES:
            if sum(l for i, l in enumerate(largeurs) if i not in masquees) <= dispo:
                break
            masquees.add(c)
        visibles = [c for c in range(len(COLONNES)) if c not in masquees]
        surplus = max(0, dispo - sum(largeurs[c] for c in visibles))
        for i, c in enumerate(visibles):          # largeur en trop partagée entre les colonnes
            part = surplus * (i + 1) // len(visibles) - surplus * i // len(visibles)
            if entete.sectionSize(c) != largeurs[c] + part:
                entete.resizeSection(c, largeurs[c] + part)
        for c in range(len(COLONNES)):
            if self.table.isColumnHidden(c) != (c in masquees):
                self.table.setColumnHidden(c, c in masquees)

    def _suivre_vfo(self) -> None:
        i = max(self.bande.findData(bande_de(self.reglage[0])), 0)
        if self.bande.currentIndex() != i:
            self.bande.setCurrentIndex(i)

    def _accorder(self, index: int) -> None:
        nom = self.bande.itemData(index)
        f = next((f for n, f in BANDES if n == nom), None)
        if f is not None:
            self.ctx.regler_mode("USB")
            self.ctx.regler_frequence(f)
            self._suivre_vfo()

    def agrandir(self) -> None:
        self.disposition.removeWidget(self.contenu)
        self.disposition_dialogue.addWidget(self.contenu)
        self.ouvrir.hide()
        self.dialogue_ouvert = True
        self._repartir(1_000_000)
        self.reduire.show()
        self.dialogue.show()
        self.contenu.show()
        self.reduire.setFocus()

    def _ranger(self) -> None:
        self.disposition_dialogue.removeWidget(self.contenu)
        self.disposition.addWidget(self.contenu)
        self.contenu.show()
        self.table.setFont(QFont("DejaVu Sans Mono", 9))
        self.dialogue_ouvert = False
        self._repartir(1_000_000)
        self.ouvrir.show()
        self._adapter()

    def _ajouter(self, stations: list[dict]) -> None:
        """Stations du cycle en haut du tableau (les plus récentes d'abord), 500 lignes au plus."""
        for d in reversed(stations):
            self.table.insertRow(0)
            valeurs = [d["heure"], f"{d['snr']:+d}", f"{d['dt']:+.1f}",
                       f"{d['frequence'] / 1e6:.6f}".replace(".", ","), f"{d['derive']:+d}",
                       d["indicatif"], d["locator"], str(d["dbm"]), "" if d["km"] is None else str(d["km"])]
            for c, v in enumerate(valeurs):
                item = QTableWidgetItem(v)
                if c not in (5, 6):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(0, c, item)
        while self.table.rowCount() > 500:
            self.table.removeRow(self.table.rowCount() - 1)
        self._adapter()

    def _rafraichir(self) -> None:
        self._suivre_vfo()
        while True:
            try:
                reglage, stations, bilan = self.resultats.get_nowait()
            except Empty:
                break
            if reglage == self.reglage:
                self.bilan = (reglage, bilan)
                if stations:
                    self._ajouter(stations)
        maintenant = time.time()
        reste = CYCLE - maintenant % CYCLE
        if not self.executable:
            statut = "wsprd introuvable. Installez WSJT-X (sudo apt install wsjtx)."
        elif self.reglage[1] != "USB":
            statut = "Choisissez une bande : le récepteur passe en USB sur la fréquence d'accord WSPR."
        elif time.time_ns() - self.dernier_audio > 1_000_000_000:
            statut = "En attente du signal audio."
        else:
            if self.tampon is not None:
                pos = maintenant % CYCLE
                cycle = f"Enregistrement du cycle : {min(pos, ENREGISTRE):.0f} / {ENREGISTRE} s"
            elif self.bilan and self.bilan[0] == self.reglage:
                cycle = f"Prochain cycle dans {reste:.0f} s"
            else:
                cycle = f"Premier cycle complet dans {reste:.0f} s (minute paire UTC)"
            dernier = self.bilan[1] if self.bilan and self.bilan[0] == self.reglage else ""
            statut = f"{cycle}{' · ' + dernier if dernier else ''}"
        if self.etat.text() != statut:
            self.etat.setText(statut)

    def arreter(self) -> None:
        self.fin.set()
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
            self.dialogue.close()
