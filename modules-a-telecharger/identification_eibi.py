# SPDX-License-Identifier: MIT
"""Identification des stations OC/PO pour SDR Modulaire, d'après la base EiBi.

EiBi (http://www.eibispace.de) recense les horaires mondiaux des émissions en ondes courtes et
moyennes : pour une fréquence et une heure UTC, on retrouve le nom de la station, sa langue et sa
zone cible. Ce module lit le VFO (fréquence + mode) et affiche la station émettant à cet instant.

Le fichier « courant.csv » est pris sur le miroir du VPS (rtl-sdr.fr/eibi, toujours à jour), mis en
cache dans le dossier du module et rafraîchi tous les 10 jours : il fonctionne ensuite hors ligne.
Utile surtout en ondes courtes/moyennes (échantillonnage direct ou convertisseur) ; rien n'est émis.
"""
from __future__ import annotations

import os
import time
import urllib.request

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from sdrmod.modules import Module

# miroir VPS en premier (toujours à jour, rafraîchi 1×/sem), repli sur la source officielle EiBi
SOURCES = ("https://rtl-sdr.fr/eibi/courant.csv", "http://www.eibispace.de/dx/")
MAX_AGE = 10 * 86400

# quelques codes de langue EiBi vers un libellé lisible (les autres restent tels quels)
LANGUES = {"E": "anglais", "F": "français", "G": "allemand", "S": "espagnol", "A": "arabe",
           "C": "chinois", "R": "russe", "I": "italien", "P": "portugais", "D": "néerlandais",
           "TU": "turc", "V": "vietnamien", "Q": "persan", "HI": "hindi", "J": "japonais",
           "K": "coréen", "U": "ourdou", "PO": "polonais", "SW": "swahili", "GR": "grec"}


def _saison(t=None):
    """Nom du fichier EiBi de la saison (pour le repli eibispace.de, sans nom stable)."""
    t = t or time.gmtime()
    m = t.tm_mon
    if 4 <= m <= 9:
        return f"sked-a{t.tm_year % 100:02d}.csv"
    an = t.tm_year if m >= 10 else t.tm_year - 1
    return f"sked-b{an % 100:02d}.csv"


def telecharger(cache: str) -> str | None:
    """Télécharge le fichier s'il manque ou date de plus de 10 jours. Renvoie le chemin ou None."""
    try:
        frais = os.path.getsize(cache) > 10000 and time.time() - os.path.getmtime(cache) < MAX_AGE
    except OSError:
        frais = False
    if frais:
        return cache
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    for base in SOURCES:
        url = base if base.endswith(".csv") else base + _saison()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "sdr-modulaire"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
            if len(data) > 10000:
                with open(cache, "wb") as f:
                    f.write(data)
                return cache
        except Exception:
            continue
    return cache if os.path.exists(cache) else None


def _min(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[2:])


def charger(cache: str | None) -> dict:
    """Lit le CSV EiBi -> {kHz entier: [(début_min, fin_min, nom, langue, cible), ...]}."""
    index: dict[int, list] = {}
    if not cache or not os.path.exists(cache):
        return index
    try:
        with open(cache, encoding="latin-1") as fichier:
            fichier.readline()                      # ligne d'en-tête (largeurs de colonnes)
            for ligne in fichier:
                c = ligne.rstrip("\n").split(";")
                if len(c) < 7 or not c[0] or not c[4].strip():
                    continue
                try:
                    k = int(round(float(c[0])))
                except ValueError:
                    continue
                plage = c[1].strip()
                try:
                    deb, fin = _min(plage[:4]), _min(plage[5:9])
                except (ValueError, IndexError):
                    deb, fin = 0, 1440
                index.setdefault(k, []).append((deb, fin, c[4].strip(), c[5].strip(), c[6].strip()))
    except OSError:
        return {}
    return index


def station(index: dict, khz: float, minutes_utc: int):
    """Station(s) émettant sur kHz à l'heure UTC : (nom, langue, cible, nb_autres) ou None."""
    if not index:
        return None
    k = int(round(khz))
    for ecart in (0, 1, 2):                          # exact d'abord, puis +/-1, +/-2 kHz
        trouves, vus = [], set()
        for dk in ((0,) if ecart == 0 else (ecart, -ecart)):
            for deb, fin, nom, lng, cible in index.get(k + dk, ()):
                actif = (deb <= minutes_utc < fin) if deb <= fin else (minutes_utc >= deb or minutes_utc < fin)
                if actif and nom not in vus:
                    vus.add(nom)
                    trouves.append((nom, lng, cible))
        if trouves:
            nom, lng, cible = trouves[0]
            return nom, lng, cible, len(trouves) - 1
    return None


def minutes_utc() -> int:
    g = time.gmtime()
    return g.tm_hour * 60 + g.tm_min


def texte_station(r) -> str:
    """Met en forme le résultat de station() : « 📻 Nom · langue, cible (+N) »."""
    if not r:
        return ""
    nom, lng, cible, autres = r
    bouts = []
    if lng:
        bouts.append(LANGUES.get(lng, lng))
    if cible:
        bouts.append(cible)
    txt = "\U0001F4FB " + nom
    if bouts:
        txt += "  ·  " + ", ".join(bouts)
    if autres:
        txt += f"   (+{autres})"
    return txt


class _ChargeurEiBi(QThread):
    """Télécharge (si besoin) et lit la base EiBi dans un fil à part."""
    prete = Signal(object)        # object (pas dict) : PySide6 ne marshalle pas un dict entre threads

    def __init__(self, cache: str, parent=None) -> None:
        super().__init__(parent)
        self._cache = cache

    def run(self) -> None:
        self.prete.emit(charger(telecharger(self._cache)))


class IdentificationEiBiModule(Module):
    nom = "Identification des stations (EiBi)"
    description = ("Nom de la station de radiodiffusion OC/PO émettant sur la fréquence du VFO, "
                   "d'après la base EiBi (horaires mondiaux). Langue et zone cible. N'émet rien.")

    def demarrer(self) -> None:
        self.index: dict = {}
        self.freq = float(self.ctx.frequence())       # Hz
        self.abonner("vfo", self._sur_vfo)
        cache = str(self.ctx.dossier_donnees("identification_eibi") / "eibi.csv")
        self._chargeur = _ChargeurEiBi(cache)
        self._chargeur.prete.connect(self._eibi_prete)
        self._chargeur.start()

    def creer_widget(self) -> QWidget:
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)
        self.l_station = QLabel("")
        self.l_station.setWordWrap(True)
        self.l_station.setStyleSheet("color: #5bd68a; font: bold 13pt 'DejaVu Sans';")
        self.l_station.setMinimumHeight(2 * self.l_station.fontMetrics().lineSpacing())
        lay.addWidget(self.l_station)
        self.l_statut = QLabel("Chargement de la base EiBi…")
        self.l_statut.setWordWrap(True)
        self.l_statut.setStyleSheet("color: gray")
        lay.addWidget(self.l_statut)
        self.minuterie = QTimer(w, interval=1000, timeout=self._maj)   # suit les changements d'horaire
        self.minuterie.start()
        self._maj()
        return w

    def _sur_vfo(self, f: float, mode: str) -> None:
        self.freq = float(f)
        self._maj()

    def _eibi_prete(self, index: dict) -> None:
        self.index = index
        self._maj()

    def _maj(self) -> None:
        if not hasattr(self, "l_station"):
            return
        if not self.index:
            self.l_station.setText("")
            self.l_statut.setText("Chargement de la base EiBi…")
            return
        total = sum(len(v) for v in self.index.values())
        r = station(self.index, self.freq / 1000, minutes_utc())
        self.l_station.setText(texte_station(r))
        khz = self.freq / 1000
        if r:
            self.l_statut.setText(f"{total} émissions connues · {khz:.0f} kHz".replace(".", ","))
        else:
            self.l_statut.setText(
                f"Aucune station connue sur {khz:.0f} kHz à cette heure (UTC) · {total} émissions".replace(".", ","))

    def arreter(self) -> None:
        if hasattr(self, "minuterie"):
            self.minuterie.stop()
        if hasattr(self, "_chargeur"):
            self._chargeur.quit()
            self._chargeur.wait(2000)
