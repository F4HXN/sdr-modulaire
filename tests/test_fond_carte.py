"""Fond des cartes (sdrmod/fond_carte.py) dans les cartes ADS-B, APRS et AIS, hors écran.

Vérifie : projection (un point revient à sa place, le fond radar et les tuiles se recouvrent), liste des
fonds sur chaque carte, choix partagé et retenu, tuiles téléchargées puis reprises du cache disque,
fond sombre (couleurs inversées), mentions des sources. Demande Internet pour les tuiles.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_fond_carte [dossier_captures]
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-carte-")       # réglages et cache jetables
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

app = QApplication(sys.argv)
from sdrmod import fond_carte as F       # noqa: E402  (après HOME)


def charger(nom):
    spec = importlib.util.spec_from_file_location(nom, RACINE / "modules-a-telecharger" / f"{nom}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def attendre(ms):
    boucle = QEventLoop()
    QTimer.singleShot(ms, boucle.quit)
    boucle.exec()


def main():
    sortie = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    journal = []

    def verifier(cond, msg):
        journal.append(("OK  " if cond else "ÉCHEC ") + msg)

    adsb, aprs, ais = charger("adsb"), charger("decodeur_aprs"), charger("decodeur_ais")
    maintenant = time.time()
    cartes = {"adsb": adsb.CarteRadar(), "aprs": aprs.CarteStations(), "ais": ais.CarteNavires()}
    c = cartes["adsb"]
    c.avions = [{"icao": "39ABCD", "indicatif": "AFR123", "lat": 43.75, "lon": 7.40, "altitude": 12000, "cap": 45,
                 "trace": [(43.65, 7.25, maintenant), (43.70, 7.32, maintenant)], "tpos": maintenant}]
    cartes["aprs"].stations = [{"id": "F4XYZ-9", "lat": 43.66, "lon": 7.15, "symbole": "/>", "vu": maintenant,
                                "trace": []}]
    cartes["ais"].navires = [{"mmsi": 227000001, "nom": "LIBERTE", "lat": 43.62, "lon": 7.35, "route_deg": 200,
                              "vitesse_nd": 12.0, "vu": maintenant, "trace": [], "type_navire": 60}]
    for nom, k in cartes.items():
        k.resize(900, 700)
        k.station = (43.70, 7.27)
        k.lat0, k.lon0 = 43.70, 7.27
        k.km_px = 0.12
        k.show()
    attendre(100)

    # projection : aller-retour et échelle
    lat, lon = c.vers_geo(*(lambda q: (q.x(), q.y()))(c.vers_ecran(43.9, 7.6)))
    verifier(abs(lat - 43.9) < 1e-9 and abs(lon - 7.6) < 1e-9, "projection : vers_geo(vers_ecran(p)) = p")
    q0, q1 = c.vers_ecran(43.70, 7.27), c.vers_ecran(43.70 + 1 / 111.2, 7.27)       # 1 km au nord
    verifier(abs((q0.y() - q1.y()) * c.km_px - 1) < 0.01, f"échelle : 1 km = {q0.y() - q1.y():.2f} px à km_px = {c.km_px}")

    verifier(all(k.fond is not None and k.fond.choix.count() == len(F.FONDS) for k in cartes.values()),
             f"liste des {len(F.FONDS)} fonds sur les trois cartes")
    verifier(all(k.fond.fond["id"] == "osmfr" for k in cartes.values()), "OpenStreetMap France par défaut")
    k = cartes["adsb"]                       # radar pour la première capture et l'essai de projection
    k.fond.choix.setCurrentIndex(0)
    k.fond.choix.activated.emit(0)
    if sortie:
        sortie.mkdir(parents=True, exist_ok=True)
        cartes["adsb"].grab().save(str(sortie / "modulaire-radar.png"))

    for ident in ("osm", "topo", "sombre"):
        k = cartes["adsb"]
        k.fond.choix.setCurrentIndex(k.fond.choix.findData(ident))
        k.fond.choix.activated.emit(k.fond.choix.currentIndex())
        verifier(all(x.fond.fond["id"] == ident for x in cartes.values()), f"{ident} : choix repris par les trois cartes")
        for x in cartes.values():
            x.update()
        for _ in range(60):                      # tuiles en arrivée
            attendre(250)
            if not F._cache().en_cours and F._cache().images:
                break
        attendre(300)
        n = sum(1 for cle in F._cache().images if cle.startswith(ident + "/"))
        verifier(n >= 4, f"{ident} : {n} tuiles reçues")
        verifier("OpenStreetMap" in k.fond.mentions.text() and k.fond.mentions.isVisible(), f"{ident} : mentions affichées")
        if sortie:
            for nom, x in cartes.items():
                x.grab().save(str(sortie / f"modulaire-{ident}-{nom}.png"))
    verifier(F.FICHIER_CHOIX.read_text().strip() == "sombre", "choix retenu (fond_carte.txt)")
    img = next(v for kk, v in F._cache().images.items() if kk.startswith("sombre/"))
    p = img.pixelColor(img.width() // 2, img.height() // 2)
    verifier(p.lightness() < 140, f"sombre : couleurs inversées (luminosité {p.lightness()})")

    # cache disque : sans réseau, les tuiles reviennent
    F._cache().images.clear()
    fichiers = list(F.DOSSIER_CACHE.rglob("*.png"))
    verifier(len(fichiers) >= 4, f"cache disque : {len(fichiers)} tuiles")
    vrai_urlopen = F.urllib.request.urlopen
    F.urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(OSError("hors ligne"))
    cartes["adsb"].update()
    for _ in range(20):
        attendre(150)
        if not F._cache().en_cours:
            break
    F.urllib.request.urlopen = vrai_urlopen
    verifier(len(F._cache().images) >= 4, f"hors ligne : {len(F._cache().images)} tuiles reprises du cache disque")

    k = cartes["adsb"]
    k.fond.choix.setCurrentIndex(0)
    k.fond.choix.activated.emit(0)
    verifier(not k.fond.mentions.isVisible() and k.fond.fond["id"] == "radar", "retour au radar : plus de mentions")
    print("\n".join(journal))
    shutil.rmtree(os.environ["HOME"], ignore_errors=True)
    return 0 if all(j.startswith("OK") for j in journal) else 1


if __name__ == "__main__":
    sys.exit(main())
