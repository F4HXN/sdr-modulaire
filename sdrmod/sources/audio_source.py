"""Sources audio : le son déjà démodulé par un récepteur, au lieu d'IQ.

- « Son du PC » : une entrée son de ce PC (PipeWire / PulseAudio), choisie dans
  le menu Source (carte son, codec USB d'un transceiver…).
- « IC-7300 (serveur) » : l'entrée « USB Audio CODEC » de l'IC-7300, lue à
  travers le réseau sur le PC de la radio (PipeWire-Pulse en TCP 4713, le même
  accès que IC-7300 Scope --remote).

Le moteur passe alors en mode audio : pas de démodulation, spectre 0–24 kHz du
son, et les modules (décodeurs CW, SSTV, FT8, fax…) reçoivent ce son sur le
sujet « audio » du bus. Lecture par parec (paquet pulseaudio-utils).
"""

from __future__ import annotations

import os
import queue
import shutil
import socket
import subprocess
import threading
import time

import numpy as np

from .base import Source

TAUX = 48_000
PORT_PULSE = 4713
PORT_CAT = 7300                 # serveur CAT d'IC-7300 Scope (cat_server.py), CI-V brut en TCP
ADRESSE_RADIO, ADRESSE_PC = 0x94, 0xE0
# Modes CI-V de l'IC-7300 ↔ modes de SDR Modulaire (RTTY, CW-R… : laissés tels quels)
MODES_CIV = {0x00: "LSB", 0x01: "USB", 0x02: "AM", 0x03: "CW", 0x07: "CW", 0x05: "NFM"}
VERS_CIV = {"LSB": 0x00, "USB": 0x01, "AM": 0x02, "CW": 0x03, "NFM": 0x05}
# Entrée de l'IC-7300 sur le PC de la radio (même nom que dans IC-7300 Scope).
ENTREE_IC7300 = "alsa_input.usb-Burr-Brown_from_TI_USB_Audio_CODEC-00.iec958-stereo"


def lister_entrees() -> list[dict]:
    """Entrées son de ce PC : [{"nom", "description"}], micros et cartes d'abord, puis les
    sorties (« moniteurs » : ce que joue le PC, navigateur, autre logiciel…).

    Liste lue en texte : la sortie JSON de pactl remplace les descriptions accentuées par (null)."""
    try:
        r = subprocess.run(["pactl", "list", "sources"], capture_output=True, text=True, timeout=5,
                           env={**os.environ, "LC_ALL": "C.UTF-8"})
    except (OSError, subprocess.SubprocessError):
        return []
    trouvees, nom = [], None
    for ligne in r.stdout.splitlines():
        ligne = ligne.strip()
        if ligne.startswith("Name: "):
            nom = ligne[6:]
        elif ligne.startswith("Description: ") and nom:
            trouvees.append((nom, ligne[13:]))
            nom = None
    entrees, sorties = [], [{"nom": "@DEFAULT_MONITOR@", "description": "Sortie : sortie son par défaut"}]
    for nom, description in trouvees:
        if nom.endswith(".monitor"):
            description = description.removeprefix("Monitor of ")
            sorties.append({"nom": nom, "description": f"Sortie : {description}"})
        else:
            entrees.append({"nom": nom, "description": description})
    return entrees + sorties

class SourceAudio(Source):
    """Lit du son mono 48 kHz avec parec ; lire() rend un tableau float32 réel."""

    audio = True          # le moteur ne démodule pas : le son est déjà démodulé
    ecoute = True         # renvoyer le son vers les haut-parleurs de ce PC

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None

    def _commande(self) -> list[str]:
        raise NotImplementedError

    def ouvrir(self, taux: int, frequence: float) -> None:
        if not shutil.which("parec"):
            raise RuntimeError("parec introuvable : sudo apt install pulseaudio-utils")
        self.proc = subprocess.Popen(
            ["parec", "--raw", "--format=float32le", f"--rate={TAUX}", "--channels=1",
             "--latency-msec=30", "--client-name=SDR Modulaire", *self._commande()],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:                      # serveur injoignable, entrée inconnue : parec s'arrête aussitôt
            self.proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            return
        erreur = self.proc.stderr.read().decode(errors="replace").strip()
        self.proc = None
        raise RuntimeError(erreur or "parec s'est arrêté")

    def fermer(self) -> None:
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def lire(self, n: int) -> np.ndarray:
        donnees = self.proc.stdout.read(4 * n)
        if len(donnees) < 4 * n:
            erreur = self.proc.stderr.read().decode(errors="replace").strip()
            raise RuntimeError(erreur or "le son s'est arrêté")
        return np.frombuffer(donnees, dtype=np.float32)

    def regler_frequence(self, frequence: float) -> None:
        pass              # la fréquence se règle sur le récepteur lui-même


class SourceSonPC(SourceAudio):
    nom = "Son du PC"
    # Le son vient souvent du micro ou du récepteur posé à côté : le renvoyer aux
    # haut-parleurs ferait un larsen. Les modules le reçoivent quand même.
    ecoute = False

    def __init__(self, entree: str = "") -> None:
        super().__init__()
        self.entree = entree

    def _commande(self) -> list[str]:
        return [f"--device={self.entree}"] if self.entree else []

    def infos(self) -> dict:
        noms = {e["nom"]: e["description"] for e in lister_entrees()}
        return {"modele": "Son du PC", "bias_t": False, "echantillonnage_direct": False, "tuner": noms.get(self.entree, self.entree or "entrée par défaut"),
                "remarque": "Son déjà démodulé (48 kHz) : pas d'accord ni de démodulation ici, "
                            "seuls les modules l'exploitent. Pas de renvoi aux haut-parleurs (larsen)."}


def trame(cmd: int, donnees: bytes = b"") -> bytes:
    return bytes([0xFE, 0xFE, ADRESSE_RADIO, ADRESSE_PC, cmd]) + donnees + b"\xfd"


def bcd_frequence(f: float) -> bytes:
    chiffres = f"{int(round(f)):010d}"
    return bytes(int(chiffres[i - 1]) << 4 | int(chiffres[i]) for i in range(9, 0, -2))


def frequence_bcd(octets: bytes) -> int:
    return int("".join(f"{b >> 4}{b & 15}" for b in reversed(octets)))


def niveau_bcd(v: int) -> bytes:
    """Niveau CI-V 0–255 sur deux octets BCD : 255 → 02 55."""
    v = max(0, min(255, int(v)))
    return bytes([v // 100, (v // 10 % 10) << 4 | v % 10])


def bcd_valeur(octets: bytes) -> int:
    """BCD poids fort en premier : 02 55 → 255."""
    v = 0
    for b in octets:
        v = v * 100 + (b >> 4) * 10 + (b & 15)
    return v


def largeur_filtre(mode: str | None, index: int) -> int | None:
    """Largeur (Hz) du filtre IC-7300 pour l'index CI-V 1A 03 : de 50 en 50 Hz jusqu'à 500 Hz
    puis de 100 en 100 Hz (BLU, CW, RTTY), de 200 en 200 Hz en AM ; None en FM (largeur fixe)."""
    if mode == "NFM":
        return None
    if mode == "AM":
        return (index + 1) * 200
    return (index + 1) * 50 if index < 10 else 600 + (index - 10) * 100


def index_filtre(mode: str | None, largeur: float) -> int | None:
    """Index CI-V le plus proche d'une largeur demandée (inverse de largeur_filtre)."""
    if mode == "NFM":
        return None
    if mode == "AM":
        return max(0, min(49, round(largeur / 200) - 1))
    if largeur <= 525:
        return max(0, min(9, round(largeur / 50) - 1))
    return max(10, min(40, 10 + round((largeur - 600) / 100)))


def plage_filtre(mode: str | None) -> tuple[float, float, float] | None:
    """(mini, maxi, pas) de la largeur du filtre de l'IC-7300 dans ce mode, None en FM."""
    if mode == "NFM":
        return None
    if mode == "AM":
        return 200.0, 10_000.0, 200.0
    return 50.0, 3_600.0, 50.0


class SourceIC7300(SourceAudio):
    """Son de l'IC-7300 + synchronisation de la fréquence et du mode par le serveur CAT.

    Le serveur CAT accepte SDR Modulaire en second à côté d'IC-7300 Scope : réglage de
    la fréquence et du mode permis, émission réservée au pilote."""

    nom = "IC-7300 (serveur)"
    INTERVALLE = 0.4            # s entre deux lectures de la fréquence, du mode et du squelch
    TOURS_REGLAGES = 5          # filtre, gain RF et SQL relus un tour sur cinq (2 s)
    SILENCE = 1.2               # s pendant lesquels une valeur réglée ici prime sur celle relue

    def __init__(self, hote: str) -> None:
        super().__init__()
        self.hote = hote
        # Lus par la fenêtre (thread GUI) : dernière fréquence (Hz) et mode connus de la radio.
        self.frequence_radio: int | None = None
        self.mode_radio: str | None = None
        # Réglages de la radio relus (None tant qu'inconnus) : gain RF et SQL 0–255,
        # largeur du filtre en Hz, squelch fermé (la sortie USB de la radio l'ignore).
        self.gain_rf_radio: int | None = None
        self.sql_radio: int | None = None
        self.largeur_radio: int | None = None
        self.squelch_ferme: bool | None = None
        self.etat_cat = "non relié"
        self._envois: queue.Queue = queue.Queue()
        self._t_local: dict[str, float] = {}     # réglage → heure du dernier envoi d'ici
        self._index_filtre: int | None = None
        self._actif = False
        self._fil: threading.Thread | None = None

    def _commande(self) -> list[str]:
        return [f"--server=tcp:{self.hote}:{PORT_PULSE}", f"--device={ENTREE_IC7300}"]

    def ouvrir(self, taux: int, frequence: float) -> None:
        super().ouvrir(taux, frequence)
        self._actif = True
        self._fil = threading.Thread(target=self._boucle_cat, name="ic7300-cat", daemon=True)
        self._fil.start()

    def fermer(self) -> None:
        self._actif = False
        if self._fil:
            self._fil.join(timeout=2)
            self._fil = None
        super().fermer()

    def gains(self) -> list[float]:
        return [float(p) for p in range(101)]        # gain RF de la radio, en %

    # appelées dans le thread de lecture du moteur (commande_source)
    def _envoyer(self, cle: str, donnees: bytes) -> None:
        self._t_local[cle] = time.monotonic()
        self._envois.put(donnees)

    def regler_frequence(self, frequence: float) -> None:
        f = int(round(frequence))
        if f <= 0 or f == self.frequence_radio:
            return
        self.frequence_radio = f
        self._envoyer("frequence", trame(0x05, bcd_frequence(f)))

    def regler_mode(self, mode: str) -> None:
        code = VERS_CIV.get(mode)
        if code is None or mode == self.mode_radio:
            return
        self.mode_radio = mode
        self._envoyer("mode", trame(0x06, bytes([code])))
        self._envois.put(trame(0x1A, b"\x03"))       # le filtre du nouveau mode a sa propre largeur

    def regler_gain(self, gain: float | None) -> None:
        """Gain RF de la radio en % (None : on laisse la radio telle quelle)."""
        if gain is None:
            return
        v = round(gain * 255 / 100)
        self.gain_rf_radio = v
        self._envoyer("gain", trame(0x14, b"\x02" + niveau_bcd(v)))

    def regler_sql(self, pourcent: float) -> None:
        """SQL de la radio, 0 % (ouvert) à 100 %."""
        v = round(max(0.0, min(100.0, pourcent)) * 255 / 100)
        self.sql_radio = v
        self._envoyer("sql", trame(0x14, b"\x03" + niveau_bcd(v)))

    def regler_largeur_filtre(self, largeur: float) -> None:
        """Largeur du filtre de la radio (Hz), arrondie au cran le plus proche ; rien en FM."""
        i = index_filtre(self.mode_radio, largeur)
        if i is None:
            return
        self._index_filtre = i
        self.largeur_radio = largeur_filtre(self.mode_radio, i)
        self._envoyer("filtre", trame(0x1A, bytes([0x03, (i // 10) << 4 | i % 10])))

    # ------------------------------------------------------------ CI-V
    def _boucle_cat(self) -> None:
        while self._actif:
            try:
                with socket.create_connection((self.hote, PORT_CAT), timeout=3) as conn:
                    conn.sendall(b"SECOND\n")   # jamais pilote : l'émission reste à IC-7300 Scope
                    conn.settimeout(0.1)
                    self.etat_cat = "relié"
                    self._servir(conn)
            except OSError as exc:
                self.etat_cat = f"injoignable ({exc.strerror or exc})"
            if self.etat_cat == "relié":
                self.etat_cat = "refusé ou coupé par le serveur"
            fin = time.monotonic() + 5
            while self._actif and time.monotonic() < fin:
                time.sleep(0.2)

    def _servir(self, conn: socket.socket) -> None:
        tampon, prochaine, tour = b"", 0.0, 0
        while self._actif:
            try:
                while True:
                    conn.sendall(self._envois.get_nowait())
            except queue.Empty:
                pass
            if time.monotonic() >= prochaine:
                lectures = trame(0x03) + trame(0x04) + trame(0x15, b"\x01")
                if tour % self.TOURS_REGLAGES == 0:
                    lectures += trame(0x1A, b"\x03") + trame(0x14, b"\x02") + trame(0x14, b"\x03")
                conn.sendall(lectures)
                tour += 1
                prochaine = time.monotonic() + self.INTERVALLE
            try:
                donnees = conn.recv(65536)
            except socket.timeout:
                continue
            if not donnees:
                return              # serveur parti, ou déjà trois PC connectés
            *trames, tampon = (tampon + donnees).split(b"\xfd")
            tampon = tampon[-8192:]
            for t in trames:
                self._lire_trame(t.lstrip(b"\xfe"))

    def _recent(self, cle: str) -> bool:
        """Vrai si ce réglage vient d'être envoyé d'ici : une réponse plus ancienne le déferait."""
        return time.monotonic() - self._t_local.get(cle, 0.0) < self.SILENCE

    def _lire_trame(self, corps: bytes) -> None:
        """Réponses de la radio (vers n'importe quel PC) et annonces « transceive » (vers 00)."""
        if len(corps) < 3 or corps[1] != ADRESSE_RADIO:
            return
        cmd, donnees = corps[2], corps[3:]
        if cmd in (0x00, 0x03) and len(donnees) == 5:
            if not self._recent("frequence"):
                self.frequence_radio = frequence_bcd(donnees)
        elif cmd in (0x01, 0x04) and len(donnees) >= 1 and donnees[0] in MODES_CIV:
            if not self._recent("mode"):
                self.mode_radio = MODES_CIV[donnees[0]]
        elif cmd == 0x15 and len(donnees) == 2 and donnees[0] == 0x01:
            self.squelch_ferme = donnees[1] == 0x00
        elif cmd == 0x14 and len(donnees) == 3 and donnees[0] in (0x02, 0x03):
            v = bcd_valeur(donnees[1:])
            if donnees[0] == 0x02 and not self._recent("gain"):
                self.gain_rf_radio = v
            elif donnees[0] == 0x03 and not self._recent("sql"):
                self.sql_radio = v
        elif cmd == 0x1A and len(donnees) == 2 and donnees[0] == 0x03:
            if not self._recent("filtre"):
                self._index_filtre = bcd_valeur(donnees[1:])
                self.largeur_radio = largeur_filtre(self.mode_radio, self._index_filtre)

    def infos(self) -> dict:
        return {"modele": "IC-7300", "bias_t": False, "echantillonnage_direct": False,
                "tuner": f"serveur {self.hote} (son {PORT_PULSE}, CAT {PORT_CAT})",
                "plages": [(30e3, 74.8e6)],
                "gains": self.gains(), "unite_gain": "%", "ajuster_gain": False,
                "remarque": "Son reçu par l'IC-7300 (48 kHz), lu sur le PC de la radio. Fréquence, mode, "
                            "filtre, gain RF et SQL réglés sur la radio par le serveur CAT (en second "
                            "d'IC-7300 Scope : pas d'émission depuis SDR Modulaire)."}
