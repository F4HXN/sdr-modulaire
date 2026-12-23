# SPDX-License-Identifier: MIT
"""Capteurs à 433,92 MHz pour SDR Modulaire (application Python/Qt).

Dépendance externe : rtl_433 doit être installé et accessible dans le PATH.
Deux façons d'écouter, choisies seules :
- le récepteur est accordé sur 433,92 MHz : rtl_433 reçoit ses échantillons IQ
  sur son entrée standard ;
- sinon (récepteur arrêté, sur une autre fréquence ou sur une autre source,
  une radio par exemple) : rtl_433 écoute lui-même la clé RTL-SDR, exactement
  comme en ligne de commande, si elle est libre.
"""

import json
import os
import shutil
import time
from collections import deque

from PySide6.QtCore import QProcess, QTimer, Qt
from PySide6.QtWidgets import QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget

from sdrmod.modules import Module

FREQUENCE = 433_920_000
RELANCE_DIRECTE_S = 10      # clé occupée : nouvel essai d'écoute directe


class Capteurs433(Module):
    nom = "Capteurs 433 MHz"
    description = "Affiche les sondes et télécommandes reconnues par rtl_433 à 433,92 MHz."

    def demarrer(self):
        self.blocs = deque(maxlen=8)
        self.dernier_iq = 0
        self.bande = None
        self.erreur = ""
        self.mode = None            # "iq" (échantillons du récepteur) ou "direct" (clé lue par rtl_433)
        self.essai_direct = 0.0
        self.abonner("iq", self._sur_iq)

    def _sur_iq(self, iq, centre, taux):
        # Le moteur produit un nouveau tableau par bloc. Le thread DSP ne fait aucune E/S.
        self.blocs.append((iq, round(centre), int(taux)))

    def creer_widget(self):
        panneau = QWidget()
        disposition = QVBoxLayout(panneau)
        accord = QPushButton("Accorder sur 433,92 MHz")
        accord.clicked.connect(self._accorder)
        disposition.addWidget(accord)
        self.statut = QLabel()
        self.statut.setWordWrap(True)
        self.statut.setTextFormat(Qt.TextFormat.PlainText)
        disposition.addWidget(self.statut)
        self.liste = QListWidget()
        self.liste.setWordWrap(True)
        disposition.addWidget(self.liste)

        self.executable = shutil.which("rtl_433")
        self.decodeur = QProcess(panneau)
        self.decodeur.readyReadStandardOutput.connect(self._lire_trames)
        self.decodeur.readyReadStandardError.connect(self._lire_erreurs)
        self.decodeur.errorOccurred.connect(self._erreur_decodeur)
        self.decodeur.finished.connect(self._fin_decodeur)
        self.decodeur.started.connect(self._decodeur_lance)
        self.derniere = None        # (texte, instant, nombre) : répétitions d'une même salve regroupées
        self.journal = deque(maxlen=20)
        self.minuterie = QTimer(panneau, interval=50, timeout=self._alimenter)
        self.minuterie.start()
        self._alimenter()
        return panneau

    # --- convertisseur HF ---------------------------------------------------

    def _convertisseur(self):
        """Décalage du convertisseur HF des réglages (0 si inconnu)."""
        fenetre = getattr(self.ctx, "_fenetre", None)
        return getattr(getattr(fenetre, "reglages", None), "convertisseur", 0.0) or 0.0

    def _accorder(self):
        # Un convertisseur HF (Ham It Up) ne sert que sous 30 MHz : à 433,92 MHz, un décalage
        # resté dans les réglages accorde la clé à côté des sondes. On le remet à 0.
        fenetre = getattr(self.ctx, "_fenetre", None)
        if self._convertisseur() and hasattr(fenetre, "_changer_convertisseur"):
            fenetre._changer_convertisseur(0.0)
            champ = getattr(getattr(fenetre, "panneau", None), "convertisseur", None)
            if champ is not None:
                champ.blockSignals(True)
                champ.setValue(0.0)
                champ.blockSignals(False)
        self.ctx.regler_frequence(FREQUENCE)

    # --- choix de la façon d'écouter ---------------------------------------

    def _alimenter(self):
        if not self.executable:
            self.statut.setText("Installez rtl_433 et ajoutez-le au PATH.")
            return

        couvrant = []
        while self.blocs:
            iq, centre, taux = self.blocs.popleft()
            if abs(FREQUENCE - centre) < 0.45 * taux:
                self.dernier_iq = time.monotonic()
                couvrant.append((iq, centre, taux))

        if couvrant:
            for iq, centre, taux in couvrant:
                self._ecoute_iq(iq, centre, taux)
            return
        if self.mode == "iq" and time.monotonic() - self.dernier_iq < 1:
            return                  # entre deux blocs du récepteur
        self._ecoute_directe()

    def _ecoute_iq(self, iq, centre, taux):
        bande = (centre, taux)
        if self.mode != "iq" or bande != self.bande:
            self._couper_decodeur()
            self.mode, self.bande, self.erreur = "iq", bande, ""
            self._lancer([
                "-c", os.devnull, "-r", "cf32:-", "-s", str(taux),
                "-f", str(centre), "-C", "si", "-F", "json",
            ])
        if self.erreur:
            self.statut.setText(self.erreur)
            return
        decalage = self._convertisseur()
        if decalage:
            self.statut.setText(
                f"Convertisseur réglé à {decalage / 1e6:+.3f} MHz : la clé écoute en réalité vers "
                f"{(centre + decalage) / 1e6:.3f} MHz, pas sur les sondes. Cliquez sur « Accorder sur "
                "433,92 MHz » (remet le convertisseur à 0).")
            return
        if self.decodeur.state() != QProcess.ProcessState.NotRunning:
            self.statut.setText("Écoute par rtl_433 avec les échantillons du récepteur (433,92 MHz).")
            # Limite la mémoire si le décodeur ne suit pas le débit du récepteur.
            if self.decodeur.bytesToWrite() < 2 * iq.nbytes:
                self.decodeur.write(iq.astype("<c8", copy=False).tobytes())

    def _ecoute_directe(self):
        if self.mode == "iq":
            self._couper_decodeur()
            self.mode = None
        if self.mode == "direct" and self.decodeur.state() != QProcess.ProcessState.NotRunning:
            return
        if time.monotonic() - self.essai_direct < RELANCE_DIRECTE_S:
            return
        self.essai_direct = time.monotonic()
        self.mode, self.bande, self.erreur = "direct", None, ""
        self.journal.clear()
        self.statut.setText("Ouverture de la clé RTL-SDR par rtl_433…")
        self._lancer(["-c", os.devnull, "-f", str(FREQUENCE), "-F", "json"])

    def _lancer(self, arguments):
        """setpriv (util-linux) : si l'application disparaît d'un coup, rtl_433 s'arrête aussi et rend la clé."""
        setpriv = shutil.which("setpriv")
        if setpriv:
            self.decodeur.start(setpriv, ["--pdeathsig", "KILL", self.executable, *arguments])
        else:
            self.decodeur.start(self.executable, arguments)

    def liberer_cle(self):
        """Appelé par l'application juste avant d'ouvrir la clé : rtl_433 la rend s'il l'écoutait."""
        self.essai_direct = time.monotonic()        # pas de nouvelle écoute directe avant 10 s
        if self.mode == "direct":
            self._couper_decodeur()
            self.mode = None

    # --- sorties de rtl_433 ------------------------------------------------

    def _lire_trames(self):
        while self.decodeur.canReadLine():
            try:
                trame = json.loads(bytes(self.decodeur.readLine()))
            except (ValueError, UnicodeError):
                continue
            if not isinstance(trame, dict) or "model" not in trame:
                continue
            valeurs = " · ".join(
                f"{cle} : {valeur}" for cle, valeur in trame.items()
                if cle not in {"time", "model"}
            )
            texte = f"{trame['model']}\n{valeurs}"
            maintenant = time.monotonic()
            if self.derniere and self.derniere[0] == texte and maintenant - self.derniere[1] < 3 and self.liste.count():
                # même trame répétée dans la salve (l'Auriol l'envoie une dizaine de fois)
                n = self.derniere[2] + 1
                self.derniere = (texte, maintenant, n)
                heure, _, reste = self.liste.item(0).text().partition(" · ")
                self.liste.item(0).setText(f"{heure.split(' ×')[0]} ×{n} · {reste}")
                continue
            self.derniere = (texte, maintenant, 1)
            self.ctx.bus.publier("decodage", self.nom, {**trame, "frequence": 433_920_000})
            entree = QListWidgetItem(f"{time.strftime('%H:%M:%S')} · {texte}")
            self.liste.insertItem(0, entree)
            if self.liste.count() > 100:
                self.liste.takeItem(100)

    def _decodeur_lance(self):
        if self.mode == "direct":
            self.statut.setText("Écoute directe : rtl_433 lit la clé RTL-SDR sur 433,92 MHz.")

    def _lire_erreurs(self):
        texte = bytes(self.decodeur.readAllStandardError()).decode("utf-8", "replace")
        for ligne in texte.splitlines():
            if ligne.strip():
                self.journal.append(ligne.strip())
        if self.mode == "direct" and any("Tuned to" in l or "Sample rate set" in l for l in self.journal):
            self.statut.setText("Écoute directe : rtl_433 lit la clé RTL-SDR sur 433,92 MHz.")

    def _erreur_decodeur(self, _erreur):
        self.erreur = f"Erreur de rtl_433 : {self.decodeur.errorString()}."
        self.statut.setText(self.erreur)

    def _fin_decodeur(self, code, _statut):
        if self.mode == "direct":
            occupee = any("usb_claim_interface" in l or "busy" in l.lower() for l in self.journal)
            absente = any("No supported devices" in l for l in self.journal)
            if occupee:
                texte = ("Clé RTL-SDR occupée (par le récepteur ?). Accordez le récepteur sur 433,92 MHz, "
                         "ou arrêtez-le ou passez-le sur une autre source : rtl_433 prendra alors la clé.")
            elif absente:
                texte = "Aucune clé RTL-SDR branchée pour l'écoute directe."
            else:
                texte = f"rtl_433 s'est arrêté (code {code}) : {self.journal[-1] if self.journal else 'sans message'}"
            self.statut.setText(f"{texte} Nouvel essai dans {RELANCE_DIRECTE_S} s.")
            self.mode = None
            return
        if self.mode == "iq":
            self.erreur = f"rtl_433 s'est arrêté (code {code}). Réactivez le module."
            self.statut.setText(self.erreur)

    def _couper_decodeur(self):
        if self.decodeur.state() != QProcess.ProcessState.NotRunning:
            mode, self.mode = self.mode, None   # arrêt voulu : pas de message d'erreur
            self.decodeur.kill()
            self.decodeur.waitForFinished(1500)
            self.mode = mode

    def arreter(self):
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
            self.mode = None
            self._couper_decodeur()
        self.blocs.clear()
