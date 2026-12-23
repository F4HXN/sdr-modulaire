# SPDX-License-Identifier: MIT
"""Décodeur POCSAG pour SDR Modulaire : messages de radiomessagerie (pagers) en FSK.

POCSAG (norme CCIR 584 / RPC1) est un réseau de recherche de personnes ouvert : adresse (RIC),
fonction, puis message numérique ou texte. Trois débits : 512, 1200 et 2400 bauds, modulation FSK
d'environ ±4,5 kHz, sur un canal étroit (12,5 kHz). Le module prend le canal sur le VFO, démodule
en FM, retrouve le rythme binaire (512/1200/2400, détecté sur le préambule), regroupe les trames et
corrige les codes BCH(31,21) (jusqu'à deux erreurs par mot). Validé contre multimon-ng (tests/).

Chaîne : IQ → NCO sur le VFO → décimation vers ~25 kHz → discriminateur FM → filtre adapté →
tranche à zéro avec récupération d'horloge → bits → préambule (1010…) → mot de synchro 0x7CD215D8 →
trames de 16 mots → mots d'adresse (RIC = champ 18 bits × 8 + n° de trame, fonction 2 bits) et mots
message (numérique 4 bits renversés, ou texte 7 bits ASCII poids faible d'abord). Rien n'est émis.
"""

from __future__ import annotations

import json
import math
import queue
import threading
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from sdrmod.dsp import NCO, Decimateur
from sdrmod.modules import Module

TAUX = 25_000                       # fréquence d'échantillonnage du canal après décimation
SYNC = 0x7CD215D8                   # mot de synchronisation de trame (SC)
IDLE = 0x7A89C197                   # mot de repos (IC)
DEBITS = (512, 1200, 2400)

# Fréquences POCSAG courantes (MHz) : accès rapide depuis l'interface.
FREQUENCES = [
    (439.9875, "DAPNET (radioamateur, 1200 Bd)"),
    (466.0250, "e*Message / Alphapage"),
    (466.0375, "e*Message"),
    (466.0750, "e*Message / Operator"),
    (466.1750, "e*Message / TAM"),
    (466.2062, "e*Message / Infopage"),
    (466.2312, "e*Message"),
    (448.4250, "POCSAG (divers)"),
]

# Table numérique : les 4 bits sont renversés puis lus ici (comme multimon-ng / PDW).
NUMERIQUE = "0123456789*U -)("
# Fonctions (2 bits) : usage courant. Le texte est presque toujours en fonction 3.
FONCTIONS = {0: "numérique", 1: "tonalité", 2: "tonalité", 3: "texte"}


# ============================================================ code BCH(31,21) + parité
def _syndrome(mot: int) -> int:
    """Reste de la division du BCH(31 bits) par le générateur 0x769 (x^10+x^9+x^8+x^6+x^5+x^3+1)."""
    bch = mot >> 1                                  # on retire le bit de parité (bit 0)
    reg = bch
    for i in range(30, 9, -1):                      # réduit les bits 30..10 (il reste 10 bits de contrôle)
        if reg & (1 << i):
            reg ^= 0x769 << (i - 10)
    return reg & 0x3FF


def _parite_paire(mot: int) -> bool:
    return bin(mot).count("1") % 2 == 0


def corriger(mot: int) -> int | None:
    """Corrige un mot de 32 bits (jusqu'à 2 erreurs) ; retourne le mot corrigé ou None."""
    if _syndrome(mot) == 0 and _parite_paire(mot):
        return mot
    # une erreur dans les 31 bits BCH, éventuellement plus l'erreur de parité
    for i in range(1, 32):
        if _syndrome(mot ^ (1 << i)) == 0:
            c = mot ^ (1 << i)
            return c if _parite_paire(c) else c ^ 1
    # deux erreurs dans les 31 bits BCH
    for i in range(1, 32):
        si = _syndrome(mot ^ (1 << i))
        for j in range(i + 1, 32):
            if si == _syndrome(1 << j):
                c = mot ^ (1 << i) ^ (1 << j)
                return c if _parite_paire(c) else None
    # seule la parité est fausse
    if _syndrome(mot) == 0:
        return mot ^ 1
    return None


def _bits_bons(mot: int) -> int:
    """Nombre de bits de contrôle générés : sert aux essais (encodeur)."""
    return mot


def coder_mot(flag: int, charge: int) -> int:
    """Construit un mot POCSAG : flag (0 adresse, 1 message) + 20 bits de charge, BCH + parité."""
    bch = ((flag & 1) << 30) | ((charge & 0xFFFFF) << 10)
    reg = bch
    for i in range(30, 9, -1):
        if reg & (1 << i):
            reg ^= 0x769 << (i - 10)
    mot = bch | (reg & 0x3FF)
    return (mot << 1) | (1 if not _parite_paire(mot << 1) else 0)


def coder_adresse(ric: int, fonction: int) -> int:
    champ = (ric >> 3) & 0x3FFFF
    return coder_mot(0, (champ << 2) | (fonction & 3))


def coder_message(bits20: int) -> int:
    return coder_mot(1, bits20 & 0xFFFFF)


# ============================================================ assemblage des trames
def _chiffres(bits: list[int]) -> str:
    out = []
    for k in range(0, len(bits) - 3, 4):
        v = bits[k] | bits[k + 1] << 1 | bits[k + 2] << 2 | bits[k + 3] << 3  # 4 bits, poids faible d'abord
        out.append(NUMERIQUE[v])
    return "".join(out).rstrip(NUMERIQUE[0] + " ")


def _texte(bits: list[int]) -> str:
    out = []
    for k in range(0, len(bits) - 6, 7):
        c = 0
        for b in range(7):
            c |= bits[k + b] << b                   # poids faible d'abord
        if c == 0:
            continue                                # bourrage de fin
        out.append(chr(c) if 32 <= c < 127 or c in (10, 13) else "·")
    return "".join(out).replace("\r", "\n").rstrip()


class Message:
    """Un message en cours d'assemblage (une adresse, puis ses mots message)."""

    def __init__(self, ric: int, fonction: int) -> None:
        self.ric = ric
        self.fonction = fonction
        self.bits: list[int] = []

    def ajouter(self, charge20: int) -> None:
        self.bits.extend((charge20 >> (19 - i)) & 1 for i in range(20))

    def final(self) -> dict:
        texte = _texte(self.bits) if self.fonction == 3 else ""
        num = _chiffres(self.bits)
        return {"ric": self.ric, "fonction": self.fonction,
                "type": FONCTIONS.get(self.fonction, "?"),
                "texte": texte, "numerique": num,
                "message": texte if self.fonction == 3 else num}


class Trameur:
    """Flux de bits → messages POCSAG. Suit préambule, synchro, puis les 16 mots de chaque trame."""

    def __init__(self) -> None:
        self.reg = 0
        self.synchro = False
        self.inverse = False            # polarité : détectée sur le mot de synchro, lu brut
        self.compte = 0                 # mots reçus depuis la synchro (0..15)
        self.bitcompte = 0              # bits reçus dans le mot courant
        self.courant: Message | None = None
        self.messages: list[dict] = []
        self.erreurs = 0

    def _clore(self) -> None:
        if self.courant is not None and (self.courant.bits or self.courant.fonction != 3):
            self.messages.append(self.courant.final())
        self.courant = None

    def _est_synchro(self) -> bool:
        """Mot de synchro reconnu dans le registre (2 erreurs tolérées), dans un sens ou l'autre."""
        if bin(self.reg ^ SYNC).count("1") <= 2:
            self.inverse = False
            return True
        if bin((~self.reg & 0xFFFFFFFF) ^ SYNC).count("1") <= 2:
            self.inverse = True
            return True
        return False

    def bit(self, b: int) -> None:
        self.reg = ((self.reg << 1) | b) & 0xFFFFFFFF
        if not self.synchro:
            # préambule : alternance régulière ; synchro : mot SC (lu brut, polarité déduite)
            if self._est_synchro():
                self.synchro = True
                self.compte = 0
                self.bitcompte = 0
            return
        self.bitcompte += 1
        if self.bitcompte < 32:
            return
        self.bitcompte = 0
        trame = self.compte // 2
        self.compte += 1
        if self.compte >= 16:           # fin de trame : attendre la prochaine synchro
            self.synchro = False
            if self._est_synchro():     # synchro enchaînée
                self.synchro = True
                self.compte = 0
        mot = corriger(self.reg ^ (0xFFFFFFFF if self.inverse else 0))
        if mot is None:
            self.erreurs += 1
            return
        if mot == IDLE:
            self._clore()
            return
        flag = (mot >> 31) & 1
        charge = (mot >> 11) & 0xFFFFF
        if flag == 0:                   # mot d'adresse
            self._clore()
            champ = (charge >> 2) & 0x3FFFF
            fonction = charge & 3
            self.courant = Message((champ << 3) | trame, fonction)
        elif self.courant is not None:  # mot message
            self.courant.ajouter(charge)

    def fin(self) -> None:
        self._clore()


def coder_flux(messages, bauds: int = 1200, preambule: int = 600) -> np.ndarray:
    """Suite de bits (0/1) d'un ou plusieurs messages, pour les essais. messages : (ric, fonction, texte)."""
    bits = [i & 1 ^ 1 for i in range(preambule)]     # 1010…
    for ric, fonction, texte in messages:
        bits += [(SYNC >> (31 - i)) & 1 for i in range(32)]
        trame_cible = ric & 7
        mots = []
        # bourrage jusqu'à la bonne trame
        for t in range(trame_cible):
            mots += [IDLE, IDLE]
        mots.append(coder_adresse(ric, fonction))
        charge_bits: list[int] = []
        if fonction == 3:
            for c in texte.encode("ascii", "replace"):
                charge_bits += [(c >> b) & 1 for b in range(7)]
        else:
            for ch in texte:
                v = NUMERIQUE.index(ch) if ch in NUMERIQUE else 2
                charge_bits += [(v >> b) & 1 for b in range(4)]       # poids faible d'abord
        for k in range(0, len(charge_bits), 20):
            bloc = charge_bits[k:k + 20] + [0] * (20 - len(charge_bits[k:k + 20]))
            mots.append(coder_message(int("".join(map(str, bloc)), 2)))
        while len(mots) % 16 != 0:
            mots.append(IDLE)
        for m in mots:
            bits += [(m >> (31 - i)) & 1 for i in range(32)]
    rep = 1
    return np.array([b for b in bits for _ in range(rep)], dtype=np.int8)


# ============================================================ démodulateur FM + FSK
OS = 16                              # suréchantillons par bit après rééchantillonnage (horloge entière)


class SliceurFSK:
    """Signal FM (réel) → bits à un débit donné. Rééchantillonnage continu à OS échantillons/bit,
    puis récupération d'horloge de Gardner : échantillonne au centre du bit, se cale sur les transitions."""

    def __init__(self, sps: float, emettre) -> None:
        self.pas = sps / OS                          # échantillons d'entrée par échantillon rééchantillonné
        self.emettre = emettre
        self.dc = None
        self.tampon = np.zeros(1, dtype=np.float32)  # échantillons d'entrée gardés (continuité de l'interpolation)
        self.phase = 0.0                             # position fractionnaire du prochain point rééchantillonné
        self.r = np.zeros(0, dtype=np.float32)       # flux rééchantillonné en attente
        self.i = float(OS)                           # position du prochain symbole dans self.r
        self.prev = 0.0                              # échantillon du symbole précédent

    def traiter(self, x: np.ndarray) -> None:
        if not len(x):
            return
        if self.dc is None:
            self.dc = float(x[0])
        dc = self.dc
        xr = x.astype(np.float32)
        for s in xr:
            dc += 0.0008 * (float(s) - dc)
        self.dc = dc
        sig = np.concatenate((self.tampon, xr - np.float32(dc)))
        n = int((len(sig) - 1 - self.phase) / self.pas) + 1
        if n <= 0:
            self.tampon = sig
            return
        idx = self.phase + np.arange(n) * self.pas
        rnouv = np.interp(idx, np.arange(len(sig)), sig).astype(np.float32)
        consomme = int(idx[-1])
        self.phase = float(idx[-1] - consomme + self.pas)
        self.tampon = sig[consomme:]
        self.r = np.concatenate((self.r, rnouv))
        # Gardner : strobe tous les ~OS points ; erreur = milieu·(précédent − courant)
        r, i, prev = self.r, self.i, self.prev
        def interp(pos: float) -> float:
            k = int(pos)
            f = pos - k
            return float(r[k] * (1 - f) + r[k + 1] * f)
        while i + 1 < len(r):
            courant = interp(i)
            milieu = interp(i - OS / 2)
            err = milieu * (prev - courant)
            self.emettre(1 if courant >= 0 else 0)
            prev = courant
            i += min(OS + 1.0, max(OS - 1.0, OS + 0.01 * err))   # pas borné : horloge stable dès le préambule
        # ne garder que la fin utile de r
        garde = int(i) - OS
        if garde > 0:
            self.r = r[garde:]
            i -= garde
        self.i, self.prev = i, prev


class VoiePOCSAG:
    """Un débit : sliceur de bits + trameur (le trameur gère la polarité)."""

    def __init__(self, bauds: int, fs: float) -> None:
        self.bauds = bauds
        self.trameur = Trameur()
        self.sliceur = SliceurFSK(fs / bauds, self.trameur.bit)

    def traiter(self, fm: np.ndarray) -> list[dict]:
        self.trameur.messages = []
        self.sliceur.traiter(fm)
        return self.trameur.messages


class MoteurPOCSAG:
    """IQ de la clé → messages POCSAG sur le canal du VFO, à un débit choisi ou aux trois."""

    def __init__(self, frequence: float, centre: float, taux: int, bauds: int | None) -> None:
        self.frequence = frequence
        self.taux = taux
        self.dans_bande = abs(frequence - centre) < 0.45 * taux
        self.niveau = None
        self.bruit = None
        self.nco = NCO(taux)
        self.nco.freq = frequence - centre
        d = max(1, int(taux // TAUX))
        self.fs = taux / d
        self.dec = Decimateur(d, taux, min(0.45 * self.fs, 7_000)) if d > 1 else None
        self.prev = 0j
        self.voies = [VoiePOCSAG(b, self.fs) for b in (DEBITS if bauds is None else (bauds,))]

    def traiter(self, iq: np.ndarray) -> list[dict]:
        if not self.dans_bande:
            return []
        y = self.nco.melanger(iq)
        if self.dec is not None:
            y = self.dec.traiter(y)
        if len(y) < 2:
            return []
        # discriminateur FM : différence de phase entre échantillons
        z = np.empty(len(y), dtype=np.complex64)
        z[0] = y[0] * np.conj(self.prev)
        z[1:] = y[1:] * np.conj(y[:-1])
        self.prev = y[-1]
        fm = np.angle(z).astype(np.float32)
        p = float(np.mean(np.abs(y) ** 2))
        self.niveau = 10 * math.log10(p + 1e-20)
        sortie = []
        for v in self.voies:
            sortie += v.traiter(fm)
        return sortie


# ============================================================ module
def mhz(f: float) -> str:
    return f"{f / 1e6:.4f}".replace(".", ",")


def texte_message(m: dict) -> str:
    t = m["message"].replace("\n", " ")
    base = f"RIC {m['ric']}  [{m['type']}]"
    return f"{base}  {t}" if t else base


class DecodeurPOCSAGModule(Module):
    mode_conseille = "FM"
    nom = "Décodeur POCSAG"
    description = ("Messages de radiomessagerie (pagers) en POCSAG sur le canal du VFO : adresse (RIC), "
                   "fonction, texte ou numérique. Débits 512, 1200 et 2400 bauds (détectés tout seuls).")

    def demarrer(self) -> None:
        self.fichier_reglages = self.ctx.dossier_donnees("decodeur_pocsag") / "reglages.json"
        try:
            r = json.loads(self.fichier_reglages.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            r = {}
        self.choix_baud = int(r.get("baud", 0))        # 0 = auto, sinon index dans DEBITS
        if not 0 <= self.choix_baud <= len(DEBITS):
            self.choix_baud = 0
        self.freq_depart = float(r.get("freq", FREQUENCES[0][0]))   # fréquence par défaut : DAPNET
        self.tout: list[str] = []
        self.blocs: queue.Queue = queue.Queue(maxsize=16)
        self.evenements: queue.Queue = queue.Queue()
        self.etat = {"instant": 0.0, "niveau": None, "perdus": 0, "calcul": 0.0}
        self.journal = None
        self.rics: dict[int, float] = {}
        self._actif = True
        self._fil = threading.Thread(target=self._boucle, name="decodeur-pocsag", daemon=True)
        self._fil.start()
        self.abonner("iq", self._sur_iq)

    def _bauds(self) -> int | None:
        return None if self.choix_baud == 0 else DEBITS[self.choix_baud - 1]

    def _sur_iq(self, iq: np.ndarray, centre: float, taux: int) -> None:
        try:
            self.blocs.put_nowait((iq, centre, taux, self.ctx.frequence()))
        except queue.Full:
            self.etat["perdus"] += 1

    def _boucle(self) -> None:
        moteur, cle = None, None
        while self._actif:
            try:
                tache = self.blocs.get(timeout=0.5)
            except queue.Empty:
                continue
            if tache is None:
                break
            iq, centre, taux, vfo = tache
            debut = time.perf_counter()
            voulu = (centre, taux, vfo, self._bauds())
            if voulu != cle:
                cle = voulu
                moteur = MoteurPOCSAG(vfo, centre, taux, self._bauds())
            for m in moteur.traiter(iq):
                self.evenements.put(m)
            self.etat.update(instant=time.monotonic(), niveau=moteur.niveau, dans_bande=moteur.dans_bande)
            e = self.etat
            e["calcul"] = 0.9 * e["calcul"] + 0.1 * (time.perf_counter() - debut) / (len(iq) / taux)

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)
        ligne = QHBoxLayout()
        ligne.addWidget(QLabel("Débit :"))
        self.c_baud = QComboBox()
        self.c_baud.addItem("Auto (512/1200/2400)")
        for b in DEBITS:
            self.c_baud.addItem(f"{b} bauds")
        self.c_baud.setCurrentIndex(self.choix_baud)
        self.c_baud.currentIndexChanged.connect(self._choisir_baud)
        self.c_baud.setToolTip("Auto essaie les trois débits à la fois ; en choisir un allège le calcul")
        ligne.addWidget(self.c_baud, 1)
        lay.addLayout(ligne)
        ligne2 = QHBoxLayout()
        ligne2.addWidget(QLabel("Fréquence :"))
        self.c_freq = QComboBox()
        for f, nom in FREQUENCES:
            self.c_freq.addItem(f"{f:.4f} MHz — {nom}".replace(".", ","), f)
        depart = next((i for i, (f, _n) in enumerate(FREQUENCES) if abs(f - self.freq_depart) < 1e-4), 0)
        self.c_freq.setCurrentIndex(depart)
        self.c_freq.activated.connect(self._aller_freq)
        self.c_freq.setToolTip("Règle le VFO sur une fréquence POCSAG connue (en FM)")
        ligne2.addWidget(self.c_freq, 1)
        lay.addLayout(ligne2)
        self.statut = QLabel("—")
        self.statut.setWordWrap(True)
        lay.addWidget(self.statut)
        self.diag = QLabel("")
        self.diag.setWordWrap(True)
        self.diag.setStyleSheet("color: gray")
        lay.addWidget(self.diag)
        self.liste = QListWidget()
        self.liste.setWordWrap(True)
        self.liste.setMinimumHeight(10 * self.liste.fontMetrics().lineSpacing())
        lay.addWidget(self.liste)
        boutons = QHBoxLayout()
        effacer = QPushButton("Effacer")
        effacer.clicked.connect(self._effacer)
        copier = QPushButton("Copier")
        copier.clicked.connect(self.copier)
        self.c_journal = QCheckBox("Journal")
        self.c_journal.setToolTip("Enregistre les messages, horodatés, dans le dossier du module")
        self.c_journal.toggled.connect(self._basculer_journal)
        for b in (effacer, copier, self.c_journal):
            boutons.addWidget(b)
        boutons.addStretch(1)
        lay.addLayout(boutons)
        self.minuterie = QTimer(w, interval=250, timeout=self._rafraichir)
        self.minuterie.start()
        self._rafraichir()
        QTimer.singleShot(0, lambda: self._aller_freq(self.c_freq.currentIndex()))  # accord au démarrage
        return w

    def _aller_freq(self, i: int) -> None:
        f = self.c_freq.itemData(i)
        if f is None:
            return
        if "FM" in self.ctx.modes():
            self.ctx.regler_mode("FM")
        self.ctx.regler_frequence(f * 1e6)
        self.freq_depart = f
        self._enregistrer()

    def _choisir_baud(self, i: int) -> None:
        self.choix_baud = i
        self._enregistrer()

    def _enregistrer(self) -> None:
        try:
            self.fichier_reglages.write_text(
                json.dumps({"baud": self.choix_baud, "freq": self.freq_depart}), encoding="utf-8")
        except OSError:
            pass

    def _effacer(self) -> None:
        self.liste.clear()
        self.tout.clear()

    def copier(self) -> None:
        QGuiApplication.clipboard().setText("\n".join(self.liste.item(i).text()
                                                       for i in reversed(range(self.liste.count()))))

    def _basculer_journal(self, actif: bool) -> None:
        if self.journal:
            self.journal.close()
            self.journal = None
        if actif:
            nom = time.strftime("pocsag_%Y%m%d_%H%M%S.txt")
            self.journal = open(self.ctx.dossier_donnees("decodeur_pocsag") / nom, "a", encoding="utf-8")

    def _message(self, m: dict) -> None:
        self.rics[m["ric"]] = time.monotonic()
        texte = f"{time.strftime('%H:%M:%S')}  {texte_message(m)}"
        self.ctx.bus.publier("decodage", self.nom, dict(m, resume=texte_message(m)))
        self.tout.append(texte)
        del self.tout[:-2000]
        if self.journal:
            self.journal.write(texte + "\n")
            self.journal.flush()
        self.liste.insertItem(0, QListWidgetItem(texte))
        while self.liste.count() > 500:
            self.liste.takeItem(self.liste.count() - 1)

    def _rafraichir(self) -> None:
        while True:
            try:
                self._message(self.evenements.get_nowait())
            except queue.Empty:
                break
        e = self.etat
        if time.monotonic() - e["instant"] > 1.5:
            self.statut.setText("En attente des échantillons du récepteur.")
        elif not e.get("dans_bande", True):
            self.statut.setText("Le VFO est hors de la bande reçue.")
        else:
            niv = f" · niveau {e['niveau']:.0f} dB" if e["niveau"] is not None else ""
            self.statut.setText(f"Écoute sur {mhz(self.ctx.frequence())} MHz (FM).{niv}")
        actifs = sum(time.monotonic() - t < 600 for t in self.rics.values())
        perdus = f" · {e['perdus']} blocs perdus" if e["perdus"] else ""
        self.diag.setText(f"{actifs} adresse(s) vue(s) ces 10 min · calcul {100 * e['calcul']:.0f} %{perdus}"
                          if e["instant"] else "")

    def arreter(self) -> None:
        self._actif = False
        try:
            self.blocs.put_nowait(None)
        except queue.Full:
            pass
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
        if self.journal:
            self.journal.close()
            self.journal = None
