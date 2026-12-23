# SPDX-License-Identifier: MIT
"""Test du module Identification des stations (EiBi) : téléchargement, lecture, recherche et widget."""
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))

spec = importlib.util.spec_from_file_location(
    "identification_eibi", RACINE / "modules-a-telecharger" / "identification_eibi.py")
eibi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eibi)

from PySide6.QtWidgets import QApplication


class FauxBus:
    def abonner(self, sujet, rappel):
        pass

    def desabonner(self, sujet, rappel):
        pass


class FauxContexte:
    def __init__(self, freq_hz, dossier):
        self._f = freq_hz
        self._d = Path(dossier)
        self.bus = FauxBus()

    def frequence(self):
        return self._f

    def mode(self):
        return "AM"

    def dossier_donnees(self, nom):
        d = self._d / nom
        d.mkdir(parents=True, exist_ok=True)
        return d


def test_fonctions(tmp):
    cache = str(Path(tmp) / "eibi.csv")
    chemin = eibi.telecharger(cache)
    assert chemin and os.path.getsize(chemin) > 10000, "téléchargement EiBi échoué"
    index = eibi.charger(chemin)
    total = sum(len(v) for v in index.values())
    assert total > 1000, f"trop peu d'émissions lues : {total}"
    print(f"Téléchargement + lecture OK : {total} émissions, {len(index)} fréquences")
    # une fréquence très fréquentée doit renvoyer quelque chose à une heure quelconque
    trouve = any(eibi.station(index, k, h) for k in (6150, 9420, 7250, 5970, 11780, 15140)
                 for h in (0, 360, 720, 1080))
    assert trouve, "aucune station trouvée sur des fréquences OC courantes"
    # mise en forme
    r = next(eibi.station(index, k, h) for k in (6150, 9420, 7250) for h in range(0, 1440, 30)
             if eibi.station(index, k, h))
    assert eibi.texte_station(r).startswith("\U0001F4FB "), "mise en forme incorrecte"
    print("Recherche + mise en forme OK :", eibi.texte_station(r))
    return index


def test_widget(tmp, index):
    app = QApplication.instance() or QApplication([])
    # fréquence sur un canal OC très actif pour maximiser la chance d'un match
    ctx = FauxContexte(6150_000.0, tmp)
    m = eibi.IdentificationEiBiModule(ctx)
    m.demarrer()
    m.index = index                      # on injecte la base (évite d'attendre le fil)
    w = m.creer_widget()
    m._sur_vfo(6150_000.0, "AM")
    print("Widget : station =", repr(m.l_station.text()), "| statut =", repr(m.l_statut.text()))
    assert "kHz" in m.l_statut.text(), "statut non mis à jour"
    # une fréquence hors radiodiffusion : pas de station mais statut cohérent
    m._sur_vfo(145_500_000.0, "NFM")
    assert m.l_station.text() == "" and "Aucune station" in m.l_statut.text()
    m.arreter()
    print("Widget OK (match OC + rien en VHF)")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        idx = test_fonctions(tmp)
        test_widget(tmp, idx)
    print("Tous les tests Identification EiBi sont passés")
