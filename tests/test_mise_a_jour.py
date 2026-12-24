"""Mise à jour Windows : annonce signée, refus, téléchargement contrôlé, fenêtre (sans réseau)."""
import hashlib
import io
import json
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QMainWindow, QMenu, QMessageBox

from sdrmod.config import Reglages
from sdrmod.ui import mise_a_jour as m

DONNEES = b"installateur" * 50_000
BONNE = {"type": "sdr-modulaire-windows", "version": "0.2.0", "fichier": "SDR-Modulaire-0.2.0-Setup.exe",
         "taille": len(DONNEES), "sha256": hashlib.sha256(DONNEES).hexdigest(), "nouveautes": "Essai"}


def refuse(f, *a):
    try:
        f(*a)
    except ValueError:
        return True
    return False


def main():
    vraie = m.verifier_catalogue
    octets = json.dumps(BONNE).encode()
    assert refuse(vraie, octets, b"A" * 86 + b"=="), "fausse signature acceptée"
    assert refuse(m.lire_annonce, octets, b"A" * 86 + b"=="), "annonce mal signée acceptée"
    m.verifier_catalogue = lambda *a: None
    lire = lambda actuelle="0.1.1", **k: m.lire_annonce(json.dumps({**BONNE, **k}).encode(), b"", actuelle)
    assert lire()["version"] == "0.2.0"
    assert lire("0.2.0") is None and lire("0.10.0") is None, "retour en arrière proposé"
    for k in ({"type": "autre"}, {"fichier": "../x.exe"}, {"fichier": "https://ailleurs/x.exe"}, {"taille": 10**10},
              {"taille": "12"}, {"taille": True, "sha256": ""}, {"sha256": "abc"}, {"version": "2"}, {"version": "0.2.0-x"}):
        assert refuse(lambda: lire(**k)), k
    assert refuse(m.lire_annonce, b'{"modules": []}', b""), "catalogue pris pour une annonce"
    print("OK  annonce : signature, version, champs")

    m.DOSSIER = m.DOSSIER / "essai"
    libre, vus = threading.Event(), []
    f = m.telecharger(BONNE, vus.append, libre, lambda u: vus.append(u) or io.BytesIO(DONNEES))
    assert f.read_bytes() == DONNEES and vus[0] == "https://rtl-sdr.fr/telechargements/SDR-Modulaire-0.2.0-Setup.exe" and vus[-1] == len(DONNEES)
    f.unlink()
    for faux in (DONNEES[:-1], DONNEES + b"x", b"X" + DONNEES[1:]):
        assert refuse(m.telecharger, BONNE, vus.append, libre, lambda u: io.BytesIO(faux)), len(faux)
    stop = threading.Event(); stop.set()
    assert m.telecharger(BONNE, vus.append, stop, lambda u: io.BytesIO(DONNEES)) is None
    assert not list(m.DOSSIER.iterdir()), "fichier refusé ou annulé laissé sur le disque"
    print("OK  téléchargement : bon fichier gardé, tronqué, trop long, modifié ou annulé retiré")

    app = QApplication.instance() or QApplication([])
    lances, fermees = [], []

    class F(QMainWindow):
        reglages = Reglages(maj_auto=False)

        def closeEvent(self, ev):
            fermees.append(1)
    fen, menu = F(), QMenu()
    fen.show()
    maj = m.MiseAJour(fen, menu)

    def attendre(cond):
        fin = time.monotonic() + 10
        while not cond() and time.monotonic() < fin:
            app.processEvents(); time.sleep(.01)
        assert cond()
    m.chercher = lambda: None
    maj.rechercher(); attendre(lambda: not maj._cherche); assert maj.bouton.isHidden()
    def panne(): raise OSError("réseau coupé")
    m.chercher = panne
    maj.rechercher(); attendre(lambda: not maj._cherche); assert maj.bouton.isHidden()
    m.chercher = lambda: BONNE
    maj.rechercher(); attendre(lambda: not maj.bouton.isHidden()); assert "0.2.0" in maj.bouton.text()
    m.telecharger = lambda a, avance, arret: (avance(a["taille"] // 2), avance(a["taille"]), m.DOSSIER / a["fichier"])[-1]
    m.subprocess = type("S", (), {"Popen": staticmethod(lambda c, **k: lances.append((c, k)))})
    QMessageBox.exec = lambda self: None
    # le bouton « Plus tard » ne lance rien
    QMessageBox.clickedButton = lambda self: next(b for b in self.buttons() if b.text() == "Plus tard")
    maj.bouton.click(); app.processEvents(); assert not lances and maj.bouton.isEnabled()
    QMessageBox.clickedButton = lambda self: next(b for b in self.buttons() if b.text() == "Mettre à jour")
    maj.bouton.click(); attendre(lambda: fermees)
    assert lances[0][0][1] == "/MAJ" and lances[0][1]["creationflags"] == m.HORS_DU_GROUPE
    print("OK  fenêtre : silence sans nouveauté ou sans réseau, bouton, « Plus tard », installateur lancé puis fermeture")
    print("\nRÉSULTAT : TOUT OK")


if __name__ == "__main__":
    main()
