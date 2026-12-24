"""Mise à jour de SDR Modulaire installé sous Windows.

Au démarrage, lit https://rtl-sdr.fr/version-windows.json, signé en Ed25519 par l'auteur avec la clé du
catalogue des modules. Une version plus récente est seulement signalée : rien n'est téléchargé ni installé
sans un clic. L'installateur vient uniquement de rtl-sdr.fr, sa taille et son empreinte SHA-256 sont
contrôlées avant de le lancer ; il attend la fermeture du programme, l'installe et le relance.
Sous Linux (git ou AppImage), rien de tout cela ne s'active.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QPushButton

from .. import __version__
from ..config import DOSSIER_CONFIG
from ..signature import verifier_catalogue

log = logging.getLogger(__name__)
ANNONCE = "https://rtl-sdr.fr/version-windows.json"
TELECHARGEMENTS = "https://rtl-sdr.fr/telechargements/"
DOSSIER = DOSSIER_CONFIG / "mise-a-jour"
TAILLE_MAX = 400_000_000
ENTETES = {"User-Agent": f"SDR-Modulaire/{__version__} (Windows)"}
HORS_DU_GROUPE = 0x01000000                 # CREATE_BREAKAWAY_FROM_JOB : l'installateur survit à la fermeture


def installe_sous_windows() -> bool:
    """Vrai pour la version posée par l'installateur (SDR-Modulaire.exe à côté du dossier app)."""
    return sys.platform == "win32" and (Path(__file__).resolve().parents[3] / "SDR-Modulaire.exe").is_file()


def numero(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d{1,4}(\.\d{1,4}){2}", version):
        raise ValueError(f"numéro de version illisible : {version!r}")
    return tuple(map(int, version.split(".")))


def lire_annonce(donnees: bytes, signature: bytes, actuelle: str = __version__) -> dict | None:
    """L'annonce si elle est signée et plus récente que la version en marche, sinon None ; ValueError si refusée."""
    verifier_catalogue(donnees, signature)
    a = json.loads(donnees.decode("utf-8"))
    if not isinstance(a, dict) or a.get("type") != "sdr-modulaire-windows":     # la même clé signe le catalogue
        raise ValueError("ce fichier n'annonce pas une version Windows")
    version = str(a.get("version", ""))
    plus_recente = numero(version) > numero(actuelle)
    if (a.get("fichier") != f"SDR-Modulaire-{version}-Setup.exe" or type(a.get("taille")) is not int
            or not 0 < a["taille"] <= TAILLE_MAX or not re.fullmatch(r"[0-9a-f]{64}", str(a.get("sha256", "")))):
        raise ValueError("annonce de version incomplète")
    return a if plus_recente else None


def _ouvrir(url: str):
    return urllib.request.urlopen(urllib.request.Request(url, headers=ENTETES), timeout=20)


def chercher() -> dict | None:
    with _ouvrir(ANNONCE) as r:
        donnees = r.read(100_000)
    with _ouvrir(ANNONCE + ".sig") as r:
        signature = r.read(1000)
    return lire_annonce(donnees, signature)


def telecharger(a: dict, avance, arret: threading.Event, ouvrir=_ouvrir) -> Path | None:
    """Télécharge et contrôle l'installateur ; None si on a annulé."""
    DOSSIER.mkdir(parents=True, exist_ok=True)
    cible = DOSSIER / a["fichier"]
    partiel = cible.with_suffix(".part")
    empreinte, lus = hashlib.sha256(), 0
    try:
        with ouvrir(TELECHARGEMENTS + a["fichier"]) as r, open(partiel, "wb") as f:
            while bloc := r.read(262_144):
                if arret.is_set():
                    return None
                lus += len(bloc)
                if lus > a["taille"]:
                    break
                f.write(bloc)
                empreinte.update(bloc)
                avance(lus)
        if lus != a["taille"] or empreinte.hexdigest() != a["sha256"]:
            raise ValueError("le fichier reçu ne correspond pas à la version annoncée, il est refusé")
        partiel.replace(cible)
        return cible
    finally:
        partiel.unlink(missing_ok=True)


class MiseAJour(QObject):
    """Recherche au démarrage, bouton dans la barre d'état, téléchargement et lancement de l'installateur."""

    _trouve = Signal(object, str, bool)          # annonce ou None, erreur, demandé par l'utilisateur
    _avance = Signal(int)
    _recu = Signal(object, str)

    def __init__(self, fenetre, menu) -> None:
        super().__init__(fenetre)
        self.fenetre, self.annonce = fenetre, None
        self._cherche = False
        self.bouton = QPushButton(fenetre)
        self.bouton.hide()
        self.bouton.clicked.connect(self.proposer)
        fenetre.statusBar().addPermanentWidget(self.bouton)
        menu.addAction("Rechercher une mise à jour…", lambda: self.rechercher(True))
        auto = menu.addAction("Chercher les mises à jour au démarrage")
        auto.setCheckable(True)
        auto.setChecked(fenetre.reglages.maj_auto)
        auto.toggled.connect(lambda oui: setattr(fenetre.reglages, "maj_auto", oui))
        self._trouve.connect(self._reponse)
        self._recu.connect(self._installer)
        shutil.rmtree(DOSSIER, ignore_errors=True)          # installateur de la mise à jour précédente
        if fenetre.reglages.maj_auto:
            QTimer.singleShot(4000, self.rechercher)

    def rechercher(self, demande: bool = False) -> None:
        if self._cherche:
            return
        self._cherche = True

        def travail():
            a, erreur = None, ""
            try:
                a = chercher()
            except Exception as exc:                        # réseau coupé, signature refusée…
                erreur = str(exc) or type(exc).__name__
            self._emettre(self._trouve, a, erreur, demande)
        threading.Thread(target=travail, name="cherche-maj", daemon=True).start()

    @staticmethod
    def _emettre(signal, *valeurs) -> None:
        try:
            signal.emit(*valeurs)
        except RuntimeError:
            pass                                            # fenêtre fermée entre-temps

    def _reponse(self, a, erreur: str, demande: bool) -> None:
        self._cherche = False
        if erreur:
            log.warning("Recherche de mise à jour : %s", erreur)
            if demande:
                QMessageBox.warning(self.fenetre, "Mise à jour", f"Recherche impossible :\n\n{erreur}")
        elif a is None:
            if demande:
                QMessageBox.information(self.fenetre, "Mise à jour", f"Vous avez la dernière version ({__version__}).")
        else:
            self.annonce = a
            self.bouton.setText(f"Version {a['version']} disponible : mettre à jour")
            self.bouton.show()
            if demande:
                self.proposer()

    def proposer(self) -> None:
        a = self.annonce
        boite = QMessageBox(QMessageBox.Question, "Mise à jour", f"Installer SDR Modulaire {a['version']} ?", parent=self.fenetre)
        boite.setTextFormat(Qt.PlainText)
        boite.setInformativeText(f"{a.get('nouveautes', '')}\n\nTéléchargement : {a['taille'] / 1e6:.0f} Mo. L'écoute s'arrête, "
                                 "le programme se ferme puis redémarre. Vos réglages et vos mémoires sont gardés.")
        oui = boite.addButton("Mettre à jour", QMessageBox.AcceptRole)
        boite.addButton("Plus tard", QMessageBox.RejectRole)
        boite.exec()
        if boite.clickedButton() is not oui:
            return
        self.bouton.setEnabled(False)
        arret = threading.Event()
        self.progres = QProgressDialog("Téléchargement de la mise à jour…", "Annuler", 0, 100, self.fenetre)
        self.progres.setWindowTitle("Mise à jour")
        self.progres.setWindowModality(Qt.WindowModal)
        self.progres.setAutoClose(False)
        self.progres.setAutoReset(False)
        self.progres.setMinimumDuration(0)
        self.progres.canceled.connect(arret.set)
        self._avance.connect(self.progres.setValue)
        dernier = [-1]

        def avance(lus):
            pc = lus * 100 // a["taille"]
            if pc != dernier[0]:
                dernier[0] = pc
                self._emettre(self._avance, pc)

        def travail():
            f, erreur = None, ""
            try:
                f = telecharger(a, avance, arret)
            except Exception as exc:
                erreur = str(exc) or type(exc).__name__
            self._emettre(self._recu, f, erreur)
        threading.Thread(target=travail, name="telecharge-maj", daemon=True).start()

    def _installer(self, fichier, erreur: str) -> None:
        self._avance.disconnect(self.progres.setValue)
        annule = self.progres.wasCanceled()
        self.progres.canceled.disconnect()
        self.progres.close()
        self.progres.deleteLater()
        self.bouton.setEnabled(True)
        if fichier is not None and not annule:
            try:
                subprocess.Popen([str(fichier), "/MAJ"], creationflags=HORS_DU_GROUPE, close_fds=True)
            except OSError as exc:
                erreur = str(exc)
            else:
                self.fenetre.close()
                QApplication.quit()
                return
        if erreur:
            log.warning("Mise à jour : %s", erreur)
            QMessageBox.warning(self.fenetre, "Mise à jour", f"Mise à jour impossible, rien n'a été changé :\n\n{erreur}")
