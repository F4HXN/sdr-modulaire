"""Autres sources : RTL-SDR distante (rtl_tcp), son réseau (PipeWire-Pulse TCP) et fichier audio.

- rtl_tcp : la clé est branchée sur un autre PC qui lance « rtl_tcp -a 0.0.0.0 » ; les IQ 8 bits
  arrivent par TCP (port 1234), les réglages partent en commandes de 5 octets (code + entier 32 bits).
- Son réseau : le son d'un autre PC lu par parec à travers PipeWire-Pulse en TCP (port 4713),
  sans pilotage de la radio.
- Fichier audio : un WAV (8, 16, 24, 32 bits ou flottant, mono ou stéréo, tout taux) rejoué à
  vitesse réelle, en boucle, pour passer un enregistrement dans les décodeurs.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from .audio_source import PORT_PULSE, TAUX, SourceAudio
from .base import Source

log = logging.getLogger(__name__)

PORT_RTL_TCP = 1234
TUNERS = {1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}
GAINS_R820T = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0,
               29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]
GAINS = {1: [-1.0, 1.5, 4.0, 6.5, 9.0, 11.5, 14.0, 16.5, 19.0, 21.5, 24.0, 29.0, 34.0, 42.0],
         2: [-9.9, -4.0, 7.1, 17.9, 19.2], 3: [-9.9, -7.3, -3.9, -0.6, 2.7, 6.2, 10.2, 14.4, 19.7],
         5: GAINS_R820T, 6: GAINS_R820T}
PLAGES = {1: [(52e6, 2200e6)], 2: [(22e6, 948e6)], 3: [(22e6, 1100e6)], 4: [(146e6, 308e6), (438e6, 924e6)],
          5: [(24e6, 1766e6)], 6: [(24e6, 1766e6)]}
RESERVE_MAX_S = 1.0


def hote_port(texte: str, defaut: int) -> tuple[str, int]:
    """« 192.0.2.10 », « 192.0.2.10:1234 » ou « [fe80::1]:1234 » → (hôte, port)."""
    texte = texte.strip()
    if texte.startswith("[") and "]" in texte:
        hote, _, reste = texte[1:].partition("]")
        return hote, int(reste.lstrip(":") or defaut)
    if texte.count(":") == 1:
        hote, port = texte.split(":")
        return hote, int(port or defaut)
    return texte, defaut


def essayer_tcp(texte: str, defaut: int, entete: bytes = b"") -> str:
    """Connexion TCP d'essai : "" si elle marche (et si le serveur commence par `entete`), sinon l'erreur."""
    try:
        hote, port = hote_port(texte, defaut)
        with socket.create_connection((hote, port), timeout=4) as s:
            if entete:
                s.settimeout(4)
                debut = s.recv(len(entete))
                if debut != entete:
                    return f"le serveur {hote}:{port} ne répond pas comme rtl_tcp"
    except (OSError, ValueError) as exc:
        return str(exc)
    return ""


class SourceRtlTcp(Source):
    """Clé RTL-SDR d'un autre PC, servie par rtl_tcp."""

    nom = "RTL-SDR distante (rtl_tcp)"

    def __init__(self, adresse: str) -> None:
        self.adresse = adresse
        self.sock: socket.socket | None = None
        self.tuner = 0
        self._reserve: deque[bytes] = deque()
        self._octets = 0
        self._cond = threading.Condition()
        self._fil: threading.Thread | None = None
        self._erreur: Exception | None = None

    def _commande(self, code: int, valeur: int) -> None:
        self.sock.sendall(struct.pack(">BI", code, valeur & 0xFFFFFFFF))

    def ouvrir(self, taux: int, frequence: float) -> None:
        if not self.adresse:
            raise RuntimeError("adresse du serveur rtl_tcp manquante")
        hote, port = hote_port(self.adresse, PORT_RTL_TCP)
        self.sock = socket.create_connection((hote, port), timeout=5)
        self.sock.settimeout(5)
        entete = b""
        while len(entete) < 12:
            bloc = self.sock.recv(12 - len(entete))
            if not bloc:
                raise RuntimeError("le serveur a fermé la connexion")
            entete += bloc
        if entete[:4] != b"RTL0":
            raise RuntimeError(f"{hote}:{port} ne répond pas comme rtl_tcp")
        self.tuner = struct.unpack(">I", entete[4:8])[0]
        self._taux = taux
        self._commande(0x02, int(taux))
        self._commande(0x01, int(frequence))
        self._reserve.clear()
        self._octets = 0
        self._erreur = None
        self.sock.settimeout(None)
        self._fil = threading.Thread(target=self._reception, name="rtl_tcp", daemon=True)
        self._fil.start()

    def _reception(self) -> None:
        try:
            while self.sock is not None:
                bloc = self.sock.recv(65536)
                if not bloc:
                    raise RuntimeError("le serveur rtl_tcp a fermé la connexion")
                with self._cond:
                    self._reserve.append(bloc)
                    self._octets += len(bloc)
                    while self._octets > 2 * self._taux * RESERVE_MAX_S and len(self._reserve) > 1:
                        self._octets -= len(self._reserve.popleft())
                    self._cond.notify_all()
        except Exception as exc:
            if self.sock is not None:
                self._erreur = exc
        finally:
            with self._cond:
                self._cond.notify_all()

    def fermer(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        if self._fil is not None:
            self._fil.join(timeout=2)
            self._fil = None

    def lire(self, n: int) -> np.ndarray:
        voulu = 2 * n
        with self._cond:
            if not self._cond.wait_for(lambda: self._octets >= voulu or self._erreur is not None
                                       or self._fil is None or not self._fil.is_alive(), timeout=5.0):
                raise RuntimeError("le serveur rtl_tcp n'envoie plus d'échantillons")
            if self._octets < voulu:
                raise RuntimeError(str(self._erreur) if self._erreur else "réception interrompue")
            morceaux, reste = [], voulu
            while reste:
                b = self._reserve[0]
                if len(b) <= reste:
                    morceaux.append(self._reserve.popleft())
                    reste -= len(b)
                else:
                    morceaux.append(b[:reste])
                    self._reserve[0] = b[reste:]
                    reste = 0
            self._octets -= voulu
        brut = np.frombuffer(b"".join(morceaux), dtype=np.uint8)
        return ((brut.astype(np.float32) - 127.4) * (1.0 / 128.0)).view(np.complex64)

    def regler_frequence(self, frequence: float) -> None:
        self._commande(0x01, int(frequence))

    def regler_gain(self, gain: float | None) -> None:
        if gain is None:
            self._commande(0x03, 0)                 # gain automatique
        else:
            self._commande(0x03, 1)
            self._commande(0x04, int(round(gain * 10)))   # dixièmes de dB

    def gains(self) -> list[float]:
        return GAINS.get(self.tuner, GAINS_R820T)

    def regler_ppm(self, ppm: int) -> None:
        self._commande(0x05, int(ppm))

    def regler_echantillonnage_direct(self, mode: int) -> None:
        self._commande(0x09, int(mode))

    def regler_bias_t(self, actif: bool) -> None:
        self._commande(0x0E, 1 if actif else 0)

    def infos(self) -> dict:
        return {"modele": "RTL-SDR distante (rtl_tcp)", "tuner": TUNERS.get(self.tuner, f"tuner {self.tuner}"),
                "plages": PLAGES.get(self.tuner, [(24e6, 1766e6)]), "gains": self.gains(), "taux_max": 2_880_000,
                "remarque": f"Clé d'un autre PC, servie par rtl_tcp ({self.adresse}). Débit réseau : "
                            "2 octets par échantillon (4,8 Mo/s à 2,4 MS/s) ; préférez 1 MS/s en Wi-Fi."}


class SourceSonReseau(SourceAudio):
    """Son déjà démodulé d'un autre PC, lu à travers son serveur PipeWire-Pulse (TCP 4713)."""

    nom = "Son réseau (PipeWire-Pulse)"

    def __init__(self, hote: str, entree: str = "") -> None:
        super().__init__()
        self.hote, self.entree = hote, entree

    def _commande(self) -> list[str]:
        if not self.hote:
            raise RuntimeError("adresse du PC manquante")
        hote, port = hote_port(self.hote, PORT_PULSE)
        return [f"--server=tcp:{hote}:{port}"] + ([f"--device={self.entree}"] if self.entree else [])

    def infos(self) -> dict:
        return {"modele": "Son réseau", "bias_t": False, "echantillonnage_direct": False,
                "tuner": f"{self.hote} · {self.entree or 'entrée par défaut'}",
                "remarque": "Son déjà démodulé d'un autre PC (PipeWire-Pulse en TCP 4713) : il faut y activer "
                            "« module-native-protocol-tcp » et autoriser ce PC."}


def lire_wav(chemin: str | Path) -> tuple[np.ndarray, int]:
    """WAV → (son mono float32 dans [-1, 1], taux)."""
    from scipy.io import wavfile
    taux, x = wavfile.read(str(chemin), mmap=False)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if x.dtype == np.uint8:
        x = (x.astype(np.float32) - 128) / 128
    elif np.issubdtype(x.dtype, np.integer):
        x = x.astype(np.float32) / float(np.iinfo(x.dtype).max)
    else:
        x = x.astype(np.float32)
    return x, int(taux)


class SourceFichierAudio(Source):
    """Fichier WAV rejoué à vitesse réelle, en boucle, ramené à 48 kHz mono."""

    nom = "Fichier audio"
    audio = True          # son déjà démodulé : pas de démodulation, les modules le reçoivent
    ecoute = True

    def __init__(self, chemin: str) -> None:
        self.chemin = chemin
        self.son: np.ndarray | None = None

    def ouvrir(self, taux: int, frequence: float) -> None:
        if not self.chemin:
            raise RuntimeError("aucun fichier choisi")
        try:
            x, fs = lire_wav(self.chemin)
        except FileNotFoundError:
            raise RuntimeError(f"fichier introuvable : {self.chemin}") from None
        except ValueError as exc:
            raise RuntimeError(f"WAV illisible : {exc}") from None
        if fs != TAUX:
            from math import gcd

            from scipy.signal import resample_poly
            g = gcd(TAUX, fs)
            x = resample_poly(x, TAUX // g, fs // g).astype(np.float32)
        if not len(x):
            raise RuntimeError("fichier vide")
        self.son, self.taux_fichier, self.pos = np.clip(x, -1, 1), fs, 0
        self._t = time.monotonic()

    def fermer(self) -> None:
        self.son = None

    def lire(self, n: int) -> np.ndarray:
        self._t += n / TAUX
        attente = self._t - time.monotonic()
        if attente > 0:
            time.sleep(attente)
        elif attente < -0.5:
            self._t = time.monotonic()
        idx = (self.pos + np.arange(n)) % len(self.son)
        self.pos = (self.pos + n) % len(self.son)
        return self.son[idx]

    def regler_frequence(self, frequence: float) -> None:
        pass

    def infos(self) -> dict:
        duree = len(self.son) / TAUX if self.son is not None else 0
        return {"modele": "Fichier audio", "bias_t": False, "echantillonnage_direct": False,
                "tuner": Path(self.chemin).name,
                "remarque": f"WAV rejoué en boucle ({duree:.0f} s, {getattr(self, 'taux_fichier', TAUX)} Hz ramenés "
                            "à 48 kHz) : seuls les modules (SSTV, FT8, fax, CW…) l'exploitent."}
