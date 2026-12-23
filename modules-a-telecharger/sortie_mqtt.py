# SPDX-License-Identifier: MIT
"""Sortie MQTT pour SDR Modulaire : niveau du signal, fréquence et décodages vers un serveur MQTT.

Pour archiver et suivre la réception dans Node-RED, Home Assistant, ou InfluxDB et Grafana (par Telegraf).
Rien n'est envoyé tant qu'on n'a pas cliqué sur « Connecter » ; le module ne reçoit aucun ordre.

Sujets (préfixe « sdr » au départ), messages en JSON :
    sdr/etat                 « en ligne » ou « hors ligne » (retenu ; « hors ligne » aussi en cas de coupure)
    sdr/recepteur            fréquence (Hz) et mode, à chaque changement (retenu)
    sdr/niveau               niveau moyen et maximal (dBFS) sur la période choisie
    sdr/decodage/<module>    un message par décodage : aprs, ais, adsb, acars, pocsag, ft, wspr, cw, rtty, psk…

Les décodeurs publient sur le bus de l'application, sujet « decodage » (nom du module, dictionnaire).
Client MQTT 3.1.1 compris dans le module (qualité de service 0, TLS au choix) : aucune dépendance en plus.
"""

from __future__ import annotations

import json
import math
import os
import re
import socket
import ssl
import struct
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime, timezone

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QCheckBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy,
                               QSpinBox, QVBoxLayout, QWidget)

from sdrmod.modules import Module

REGLAGES = {"hote": "localhost", "port": 1883, "tls": False, "utilisateur": "", "mot_de_passe": "",
            "prefixe": "sdr", "periode": 10, "niveau": True, "decodages": True, "connecter": False}
SUJETS = {"Décodeur APRS": "aprs", "Décodeur AIS (navires)": "ais", "ADS-B (avions)": "adsb", "Décodeur ACARS": "acars",
          "Décodeur POCSAG": "pocsag", "Décodeur FT8 / FT4 / FT2": "ft", "Décodeur WSPR": "wspr", "Décodeur CW": "cw",
          "Décodeur RTTY": "rtty", "Décodeur PSK": "psk", "Décodeur Olivia": "olivia", "Tonalités CTCSS et DTMF": "tonalites", "Décodeur SSTV": "sstv",
          "Capteurs 433 MHz": "capteurs433", "Stéréo et RDS en FM": "rds"}
REFUS = {1: "version du protocole refusée", 2: "identifiant refusé", 3: "service indisponible",
         4: "utilisateur ou mot de passe incorrect", 5: "accès refusé, vérifie l'utilisateur et le mot de passe"}
VIVACITE = 30                 # s : le serveur nous déclare « hors ligne » après 1,5 fois ce silence
ATTENTE_TEXTE = 4.0           # s sans caractère : fin d'une ligne de CW, de RTTY, de PSK ou d'Olivia


# ======================================================================= client MQTT 3.1.1
def _chaine(texte: str) -> bytes:
    o = texte.encode("utf-8")
    return struct.pack("!H", len(o)) + o


def _paquet(genre: int, corps: bytes) -> bytes:
    n, longueur = len(corps), bytearray()
    while True:
        n, reste = divmod(n, 128)
        longueur.append(reste | (0x80 if n else 0))
        if not n:
            return bytes([genre]) + bytes(longueur) + corps


def paquet_connexion(client: str, utilisateur: str, mot_de_passe: str, sujet_fin: str, fin: bytes) -> bytes:
    drapeaux = 0x02 | 0x04 | 0x20                                  # session neuve, testament retenu
    corps = _chaine(client) + _chaine(sujet_fin) + struct.pack("!H", len(fin)) + fin
    if utilisateur:
        drapeaux |= 0x80
        corps += _chaine(utilisateur)
        if mot_de_passe:
            drapeaux |= 0x40
            corps += _chaine(mot_de_passe)
    return _paquet(0x10, _chaine("MQTT") + bytes([4, drapeaux]) + struct.pack("!H", VIVACITE) + corps)


def paquet_publication(sujet: str, contenu: bytes, retenu: bool = False) -> bytes:
    return _paquet(0x31 if retenu else 0x30, _chaine(sujet) + contenu)


class Refus(Exception):
    """Le serveur a répondu non : réessayer sans rien changer ne sert à rien."""


class ClientMQTT:
    """Connexion tenue dans son propre fil. publier() ne bloque jamais ; hors connexion, les 1000 derniers
    messages attendent, avec leur heure."""

    def __init__(self, r: dict, au_depart) -> None:
        self.r, self.au_depart = r, au_depart
        self.attente: deque = deque()
        self.verrou = threading.Lock()
        self.reveil = threading.Event()
        self.fin = threading.Event()
        self.connecte, self.erreur, self.envoyes, self.perdus = False, "", 0, 0
        self.fil = threading.Thread(target=self._boucle, name="mqtt", daemon=True)
        self.fil.start()

    def publier(self, sujet: str, contenu: bytes, retenu: bool = False) -> None:
        with self.verrou:
            if len(self.attente) >= 1000:
                self.attente.popleft()
                self.perdus += 1
            self.attente.append((sujet, contenu, retenu))
        self.reveil.set()

    def arreter(self) -> None:
        self.fin.set()
        self.reveil.set()
        self.fil.join(timeout=2 if self.connecte else 0.2)         # le temps de dire « hors ligne »

    # ------------------------------------------------------------- fil du réseau
    def _boucle(self) -> None:
        pause = 2
        while not self.fin.is_set():
            try:
                self._session()
                pause = 2
            except Refus as exc:
                self.erreur, pause = str(exc), 60
            except ssl.SSLCertVerificationError:
                self.erreur, pause = "certificat du serveur non reconnu", 60
            except socket.gaierror:
                self.erreur = f"serveur « {self.r['hote']} » introuvable"
            except (TimeoutError, socket.timeout):
                self.erreur = "le serveur ne répond pas"
            except ConnectionRefusedError:
                self.erreur = f"aucun serveur MQTT sur {self.r['hote']}:{self.r['port']}"
            except (OSError, ValueError) as exc:
                self.erreur = f"connexion coupée ({getattr(exc, 'strerror', None) or exc})"
            if self.connecte:
                self.connecte, pause = False, 2
            self.fin.wait(pause)
            pause = min(pause * 2, 60)

    @staticmethod
    def _lire(prise, n: int) -> bytes:
        o = b""
        while len(o) < n:
            m = prise.recv(n - len(o))
            if not m:
                raise OSError("fermée par le serveur")
            o += m
        return o

    def _lire_paquet(self, prise) -> tuple[int, bytes]:
        genre, n, rang = self._lire(prise, 1)[0], 0, 0
        while True:
            o = self._lire(prise, 1)[0]
            n |= (o & 0x7F) << rang
            rang += 7
            if not o & 0x80:
                break
            if rang > 21:
                raise ValueError("ce n'est pas un serveur MQTT")
        return genre, self._lire(prise, n)

    def _session(self) -> None:
        r = self.r
        etat = f"{r['prefixe']}/etat"
        with socket.create_connection((r["hote"], r["port"]), timeout=8) as brute:
            prise = ssl.create_default_context().wrap_socket(brute, server_hostname=r["hote"]) if r["tls"] else brute
            with prise:
                prise.sendall(paquet_connexion(f"sdrmod-{os.urandom(5).hex()}", r["utilisateur"], r["mot_de_passe"],
                                               etat, "hors ligne".encode()))
                genre, corps = self._lire_paquet(prise)
                if genre != 0x20 or len(corps) != 2:
                    raise Refus("ce n'est pas un serveur MQTT")
                if corps[1]:
                    raise Refus(REFUS.get(corps[1], f"connexion refusée (code {corps[1]})"))
                prise.sendall(paquet_publication(etat, "en ligne".encode(), True))
                self.connecte, self.erreur = True, ""
                self.au_depart()
                dernier = time.monotonic()
                while not self.fin.is_set():
                    self.reveil.wait(1.0)
                    self.reveil.clear()
                    self._vider(prise)
                    if time.monotonic() - dernier > VIVACITE / 2:   # vérifie aussi que le serveur est encore là
                        prise.sendall(b"\xc0\x00")
                        self._lire_paquet(prise)
                        dernier = time.monotonic()
                self._vider(prise)
                prise.sendall(paquet_publication(etat, "hors ligne".encode(), True) + b"\xe0\x00")

    def _vider(self, prise) -> None:
        while True:
            with self.verrou:
                if not self.attente:
                    return
                message = self.attente[0]
            prise.sendall(paquet_publication(*message))
            with self.verrou:                                       # retiré seulement une fois parti
                if self.attente and self.attente[0] is message:
                    self.attente.popleft()
            self.envoyes += 1


# ======================================================================= messages
def maintenant() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sujet_de(nom: str) -> str:
    """Nom court d'un module dans le sujet MQTT ; module inconnu : son nom sans accents ni espaces."""
    if nom in SUJETS:
        return SUJETS[nom]
    t = unicodedata.normalize("NFKD", nom).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_") or "module"


def propre(v):
    """Valeur acceptée par le JSON : nombres numpy convertis, NaN et infinis en null, le reste en texte."""
    if isinstance(v, dict):
        return {str(c): propre(x) for c, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [propre(x) for x in v]
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):
        v = v.item()
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    return v.hex() if isinstance(v, bytes) else str(v)


class SortieMQTT(Module):
    nom = "Sortie MQTT"
    description = ("Envoie le niveau, la fréquence et les décodages (APRS, AIS, ADS-B, FT8, capteurs…) vers un serveur "
                   "MQTT, pour Home Assistant, Node-RED, InfluxDB ou Grafana.")

    def demarrer(self) -> None:
        self.fichier = self.ctx.dossier_donnees("sortie_mqtt") / "reglages.json"
        self.r = dict(REGLAGES)
        try:
            lus = json.loads(self.fichier.read_text(encoding="utf-8"))
            self.r.update({c: v for c, v in lus.items() if c in REGLAGES and type(v) is type(REGLAGES[c])})
        except (OSError, ValueError, AttributeError):
            pass
        self.client: ClientMQTT | None = None
        self.vfo = (self.ctx.frequence(), self.ctx.mode())
        self.verrou = threading.Lock()
        self.somme, self.nombre, self.maxi = 0.0, 0, -math.inf      # niveau de la période en cours
        self.debut = time.monotonic()
        self.textes: dict[str, list] = {}                           # CW, RTTY, PSK : [texte, dernier caractère, vfo]
        self.decodes = 0
        self.dernier = ""
        self.abonner("niveau", self._sur_niveau)
        self.abonner("vfo", self._sur_vfo)
        self.abonner("decodage", self._sur_decodage)
        if self.r["connecter"]:
            self.connecter()

    # ------------------------------------------------------------- connexion
    def connecter(self) -> None:
        self.couper()
        self.client = ClientMQTT(dict(self.r), self._recepteur)

    def couper(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            client.arreter()

    def envoyer(self, sujet: str, donnees: dict, retenu: bool = False) -> None:
        client = self.client
        if client is not None:
            contenu = json.dumps({**propre(donnees), "horodatage": maintenant()}, ensure_ascii=False)
            client.publier(f"{client.r['prefixe']}/{sujet}", contenu.encode("utf-8"), retenu)

    def _recepteur(self) -> None:
        self.envoyer("recepteur", {"frequence": int(self.vfo[0]), "mode": self.vfo[1]}, retenu=True)

    # ------------------------------------------------------------- bus : rapide, sans réseau
    def _sur_vfo(self, frequence: float, mode: str) -> None:
        if (frequence, mode) != self.vfo:
            for nom in list(self.textes):                           # le texte reçu appartient à l'ancienne fréquence
                self._clore_texte(nom)
            self.vfo = (frequence, mode)
            self._recepteur()

    def _sur_niveau(self, dbfs: float) -> None:
        if not math.isfinite(dbfs):
            return
        self.somme += float(dbfs)
        self.nombre += 1
        self.maxi = max(self.maxi, float(dbfs))
        if time.monotonic() - self.debut < self.r["periode"]:
            return
        moyen, maxi = self.somme / self.nombre, self.maxi
        self.somme, self.nombre, self.maxi, self.debut = 0.0, 0, -math.inf, time.monotonic()
        if self.r["niveau"]:
            self.envoyer("niveau", {"niveau_dbfs": round(moyen, 1), "maximum_dbfs": round(maxi, 1),
                                    "frequence": int(self.vfo[0]), "mode": self.vfo[1]})

    def _sur_decodage(self, nom: str, donnees: dict) -> None:
        if not self.r["decodages"]:
            return
        if "morceau" in donnees:                                    # CW, RTTY, PSK : regroupés en lignes
            with self.verrou:
                t = self.textes.setdefault(nom, ["", 0.0, self.vfo])
                t[0] += donnees["morceau"]
                t[1] = time.monotonic()
                plein = len(t[0]) >= 200 or "\n" in t[0]
            if plein:
                self._clore_texte(nom)
            return
        self._decodage(nom, donnees, self.vfo)

    def _decodage(self, nom: str, donnees: dict, vfo: tuple) -> None:
        if self.client is None:
            return
        self.decodes += 1
        self.dernier = f"{time.strftime('%H:%M:%S')} · {nom}"
        # « frequence » : celle du décodage si le module la donne (APRS, AIS, ACARS…), sinon celle du VFO
        self.envoyer(f"decodage/{sujet_de(nom)}", {"module": nom, "frequence": int(vfo[0]), "mode": vfo[1], **donnees})

    def _clore_texte(self, nom: str) -> None:
        with self.verrou:
            t = self.textes.pop(nom, None)
        if t and (texte := " ".join(t[0].split())):
            self._decodage(nom, {"texte": texte}, t[2])

    def _surveiller(self) -> None:
        for nom, t in list(self.textes.items()):
            if time.monotonic() - t[1] > ATTENTE_TEXTE:
                self._clore_texte(nom)

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)
        self.formulaire = QWidget()
        f = QFormLayout(self.formulaire)
        f.setContentsMargins(0, 0, 0, 0)
        self.e_hote = QLineEdit(self.r["hote"])
        self.e_hote.setToolTip("Nom ou adresse du serveur MQTT (Mosquitto…)")
        self.e_port = QSpinBox()
        self.e_port.setRange(1, 65535)
        self.e_port.setValue(self.r["port"])
        self.c_tls = QCheckBox("TLS")
        self.c_tls.setToolTip("Liaison chiffrée, port 8883 le plus souvent")
        self.c_tls.setChecked(self.r["tls"])
        self.c_tls.toggled.connect(self._port_habituel)
        ligne = QHBoxLayout()
        ligne.addWidget(self.e_port, 1)
        ligne.addWidget(self.c_tls)
        self.e_utilisateur = QLineEdit(self.r["utilisateur"])
        self.e_utilisateur.setPlaceholderText("facultatif")
        self.e_passe = QLineEdit(self.r["mot_de_passe"])
        self.e_passe.setEchoMode(QLineEdit.EchoMode.Password)
        self.e_passe.setPlaceholderText("facultatif")
        self.e_prefixe = QLineEdit(self.r["prefixe"])
        self.e_prefixe.setToolTip("Début des sujets : sdr/niveau, sdr/decodage/aprs…")
        for texte, champ in (("Serveur", self.e_hote), ("Port", ligne), ("Utilisateur", self.e_utilisateur),
                             ("Mot de passe", self.e_passe), ("Préfixe", self.e_prefixe)):
            f.addRow(texte, champ)
        lay.addWidget(self.formulaire)
        ligne = QHBoxLayout()
        self.c_niveau = QCheckBox("Niveau, toutes les")
        self.c_niveau.setChecked(self.r["niveau"])
        self.e_periode = QSpinBox()
        self.e_periode.setRange(1, 3600)
        self.e_periode.setSuffix(" s")
        self.e_periode.setValue(self.r["periode"])
        ligne.addWidget(self.c_niveau)
        ligne.addWidget(self.e_periode, 1)
        lay.addLayout(ligne)
        self.c_decodages = QCheckBox("Décodages des modules actifs")
        self.c_decodages.setChecked(self.r["decodages"])
        lay.addWidget(self.c_decodages)
        self.c_niveau.toggled.connect(self._choix)
        self.c_decodages.toggled.connect(self._choix)
        self.e_periode.valueChanged.connect(self._choix)
        self.bouton = QPushButton()
        self.bouton.clicked.connect(self._basculer)
        lay.addWidget(self.bouton)
        self.statut = QLabel()
        self.statut.setWordWrap(True)
        lay.addWidget(self.statut)
        self.minuterie = QTimer(w, interval=500, timeout=self._rafraichir)
        self.minuterie.start()
        self._rafraichir()
        return w

    def _port_habituel(self, tls: bool) -> None:
        if self.e_port.value() in (1883, 8883):
            self.e_port.setValue(8883 if tls else 1883)

    def _choix(self, *_a) -> None:
        self.r.update(niveau=self.c_niveau.isChecked(), decodages=self.c_decodages.isChecked(),
                      periode=self.e_periode.value())
        self._sauver()

    def _basculer(self) -> None:
        if self.client is not None:
            self.r["connecter"] = False
            self.couper()
        else:
            hote, prefixe = self.e_hote.text().strip(), self.e_prefixe.text().strip().strip("/")
            if not hote or not prefixe or re.search(r"[+#\0]", prefixe):
                self.statut.setText("Indique un serveur." if not hote else "Le préfixe ne doit être ni vide, ni contenir + ou #.")
                return
            self.r.update(hote=hote, port=self.e_port.value(), tls=self.c_tls.isChecked(), prefixe=prefixe,
                          utilisateur=self.e_utilisateur.text().strip(), mot_de_passe=self.e_passe.text(), connecter=True)
            self.connecter()
        self._sauver()
        self._rafraichir()

    def _sauver(self) -> None:
        """Fichier lisible par l'utilisateur seul : il peut contenir le mot de passe du serveur."""
        tmp = self.fichier.with_suffix(".tmp")
        try:
            tmp.unlink(missing_ok=True)
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                json.dump(self.r, f, ensure_ascii=False, indent=1)
            tmp.replace(self.fichier)
        except OSError:
            pass

    def _rafraichir(self) -> None:
        self._surveiller()
        c = self.client
        self.formulaire.setEnabled(c is None)
        self.bouton.setText("Connecter" if c is None else "Déconnecter")
        if c is None:
            if not self.statut.text() or self.statut.text().startswith(("Connecté", "Connexion", "Échec")):
                self.statut.setText("Non connecté : rien n'est envoyé.")
            return
        attente = len(c.attente)
        if c.connecte:
            texte = f"Connecté à {c.r['hote']} · {c.envoyes} message(s) envoyé(s), dont {self.decodes} décodage(s)"
        elif c.erreur:
            texte = f"Échec : {c.erreur}. Nouvel essai automatique · {attente} message(s) en attente"
        else:
            texte = f"Connexion à {c.r['hote']}…"
        if c.perdus:
            texte += f" · {c.perdus} perdu(s)"
        if self.dernier:
            texte += f"\nDernier décodage : {self.dernier}"
        self.statut.setText(texte)

    def arreter(self) -> None:
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
        for nom in list(self.textes):
            self._clore_texte(nom)
        self.couper()
