"""Sources audio : le son déjà démodulé par un récepteur, au lieu d'IQ.

- « Son du PC » : une entrée son de ce PC (PipeWire / PulseAudio), choisie dans
  le menu Source (carte son, codec USB d'un transceiver…).

Le moteur passe alors en mode audio : pas de démodulation, spectre 0–24 kHz du
son, et les modules (décodeurs CW, SSTV, FT8, fax…) reçoivent ce son sur le
sujet « audio » du bus. Lecture par parec (paquet pulseaudio-utils).
"""

from __future__ import annotations

import os
import shutil
import subprocess

import numpy as np

from .base import Source

TAUX = 48_000
PORT_PULSE = 4713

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

