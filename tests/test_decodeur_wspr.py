"""Décodeur WSPR : balises synthétiques (symboles de wsprsim) dans du bruit, à 48 kHz.

Le signal passe par le découpage en cycles du module (_recevoir, blocs de 50 ms comme le
moteur, horloge simulée calée sur une minute paire UTC), puis par wsprd (WSJT-X).

    python3 -m tests.test_decodeur_wspr
"""

import importlib.util
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("decodeur_wspr", RACINE / "modules-a-telecharger" / "decodeur_wspr.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

TAUX = 48_000
ACCORD = 14_095_600
ECHECS = []


def verifier(condition: bool, texte: str) -> None:
    print(("OK    " if condition else "ÉCHEC ") + texte)
    if not condition:
        ECHECS.append(texte)


def symboles(message: str) -> list[int]:
    sortie = subprocess.run(["wsprsim", "-c", message], capture_output=True, text=True).stdout   # code 1 même quand il réussit
    lignes = sortie.split("Channel symbols:", 1)[1].split()
    return [int(x) for x in lignes[:162]]


def balise(message: str, audio_hz: float, snr_db: float, n: int) -> np.ndarray:
    """Signal WSPR (4-FSK, phase continue) commençant à la seconde 1, au niveau voulu
    par rapport à un bruit de densité 1 (S/B rapporté à 2 500 Hz, comme WSJT-X)."""
    s = symboles(message)
    duree = 8192 / 12_000
    ecart = 12_000 / 8192
    debut = TAUX
    freq = np.zeros(n)
    actif = np.zeros(n, dtype=bool)
    for k, v in enumerate(s):
        a, b = debut + round(k * duree * TAUX), debut + round((k + 1) * duree * TAUX)
        freq[a:b] = audio_hz + (v - 1.5) * ecart
        actif[a:b] = True
    phase = 2 * np.pi * np.cumsum(freq) / TAUX
    # bruit blanc de variance 1 à 48 kHz : densité 1 / 24 000 par Hz → 2 500 Hz contiennent 2 500 / 24 000
    puissance = 10 ** (snr_db / 10) * 2_500 / 24_000
    return math.sqrt(2 * puissance) * np.sin(phase) * actif


def main() -> int:
    if not (shutil.which("wsprd") and shutil.which("wsprsim")):
        print("wsprd ou wsprsim introuvable (paquet wsjtx) : test sauté")
        return 0

    # fonctions sans Qt
    d = M.lire_ligne("1348  -5 -0.4  18.106125 -1  EB1A IN53 27 ")
    verifier(d == {"heure": "13:48", "snr": -5, "dt": -0.4, "frequence": 18_106_125, "derive": -1,
                   "indicatif": "EB1A", "locator": "IN53", "dbm": 27}, "ligne wsprd lue")
    d = M.lire_ligne("1332  -5  0.24  18.1061637  0  <TA4/G8SCU> KM56VO 37")
    verifier(d and d["indicatif"] == "<TA4/G8SCU>" and d["locator"] == "KM56VO", "indicatif haché et locator à 6")
    d = M.lire_ligne("1200 -20  0.1  14.097100  0  PJ4/K1ABC 33")
    verifier(d and d["indicatif"] == "PJ4/K1ABC" and d["locator"] == "" and d["dbm"] == 33, "indicatif composé sans locator")
    km = M.distance_km("JN33kw", "IN53")
    verifier(km is not None and 1220 < km < 1330, f"distance JN33kw → IN53 : {km} km")
    verifier(M.bande_de(14_095_600) == "20 m" and M.bande_de(14_074_000) is None, "bande d'après le VFO")

    # chaîne complète : bruit + deux balises, cycle complet au rythme des blocs du moteur
    rng = np.random.default_rng(7)
    n = M.CYCLE * TAUX
    son = rng.normal(size=n)
    son += balise("F4XYZ JN33 30", 1_520.0, -12.0, n)
    son += balise("PJ4/K1ABC 37", 1_440.0, -24.0, n)
    son = (son / np.max(np.abs(son)) * 0.3).astype(np.float32)

    with TemporaryDirectory(prefix="test-wspr-") as dossier:
        publies = []                                         # sujet « decodage » du bus (Sortie MQTT)
        ctx = SimpleNamespace(frequence=lambda: ACCORD, mode=lambda: "USB",
                              dossier_donnees=lambda nom: Path(dossier),
                              bus=SimpleNamespace(abonner=lambda *a: None, desabonner=lambda *a: None, publier=lambda *a: publies.append(a)))
        module = M.DecodeurWSPR(ctx)
        module.demarrer()
        try:
            utc0 = (int(time.time()) // 120 - 3) * 120          # une minute paire passée
            bloc = 2_400                                         # 50 ms
            for i in range(0, n, bloc):
                fin = (utc0 * TAUX + i + bloc) * 1_000_000_000 // TAUX
                module._recevoir(son[i:i + bloc], TAUX, fin)
            t = time.monotonic()
            while module.resultats.empty() and time.monotonic() - t < 90:
                time.sleep(0.2)
            verifier(not module.resultats.empty(), "un cycle décodé (114 s envoyées à wsprd)")
            if module.resultats.empty():
                return 1
            _, stations, bilan = module.resultats.get()
            print("      " + bilan)
            for s in stations:
                print(f"      {s['heure']} {s['snr']:+3d} dB  {s['frequence']} Hz  {s['indicatif']} {s['locator']} {s['dbm']} dBm  {s['km']} km")
            forte = next((s for s in stations if s["indicatif"] == "F4XYZ"), None)
            verifier(forte is not None and forte["locator"] == "JN33" and forte["dbm"] == 30, "balise forte (-12 dB) décodée")
            if forte:
                verifier(abs(forte["frequence"] - (ACCORD + 1_520)) <= 2, f"fréquence juste ({forte['frequence']} Hz)")
                verifier(abs(forte["snr"] + 12) <= 3, f"S/B mesuré {forte['snr']} dB pour -12")
                verifier(forte["heure"] == time.strftime("%H:%M", time.gmtime(utc0)), "heure du cycle")
            verifier([(s, nom, d["indicatif"]) for s, nom, d in publies] ==
                     [("decodage", module.nom, s["indicatif"]) for s in stations], "stations publiées sur le bus")
            faible = next((s for s in stations if s["indicatif"] == "PJ4/K1ABC"), None)
            verifier(faible is not None, "balise faible (-24 dB, indicatif composé) décodée")
            journal = list(Path(dossier).glob("wspr-*.csv"))
            verifier(bool(journal) and "F4XYZ" in journal[0].read_text(encoding="utf-8"), "journal CSV écrit")
        finally:
            module.arreter()

    print("\nRÉSULTAT :", "TOUT OK" if not ECHECS else f"{len(ECHECS)} échec(s)")
    return 1 if ECHECS else 0


if __name__ == "__main__":
    sys.exit(main())
