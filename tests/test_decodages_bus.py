"""Sujet « decodage » du bus : chaque décodeur y publie ses messages, dans l'application, prêts pour le JSON.

On dépose un message dans la file de sortie de chaque décodeur (après le calcul, avant l'affichage) et on regarde
ce que reçoit un abonné ; c'est ce que transmet le module Sortie MQTT (tests/test_sortie_mqtt.py).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_decodages_bus
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-decodages-")

import numpy as np                                                                    # noqa: E402
from PySide6.QtWidgets import QApplication                                            # noqa: E402

RACINE = Path(__file__).resolve().parent.parent
echecs = 0


def main():
    app = QApplication(sys.argv[:1])
    from sdrmod.ui.fenetre import FenetrePrincipale
    f = FenetrePrincipale(source="simulation")
    f.modules.dossiers = [RACINE / "modules", RACINE / "modules-a-telecharger"]
    f.modules.decouvrir()
    recus = []
    f.bus.abonner("decodage", lambda nom, d: recus.append((nom, dict(d))))
    propre = sys.modules["sdrmod_module_sortie_mqtt"].propre

    def essai(nom, agir, attendu, delai=1.5):
        global echecs
        recus.clear()
        assert f.activer_module(nom, silencieux=True), nom
        m = f.modules.actifs[nom]
        M = sys.modules[type(m).__module__]
        agir(m, M)
        fin = time.monotonic() + delai
        while time.monotonic() < fin and not recus:
            app.processEvents()
            time.sleep(0.01)
        fin = time.monotonic() + 0.6                      # rien en double
        while time.monotonic() < fin:
            app.processEvents()
            time.sleep(0.01)
        d = recus[0][1] if recus else {}
        try:
            json.dumps(propre(d))
            ok = len(recus) == 1 and recus[0][0] == nom and all(d.get(c) == v for c, v in attendu.items())
        except (TypeError, ValueError):
            ok = False
        echecs += not ok
        print("  ok " if ok else f"  ÉCHEC ({len(recus)}) ", nom, str(d)[:230])
        f.desactiver_module(nom)

    essai("Décodeur APRS", lambda m, M: m.trames.put("F4XYZ-9>APRS,WIDE1-1:!4350.00N/00421.00E>essai"),
          {"source": "F4XYZ-9", "frequence": 144_800_000, "commentaire": "essai"})
    bits = "".join(format(v, f"0{n}b") for v, n in ((1, 6), (0, 2), (227006760, 30), (0, 4), (128, 8), (123, 10), (0, 1),
                   (int(4.35 * 600000), 28), (int(43.5 * 600000), 27), (900, 12), (90, 9), (0, 6), (0, 25)))
    essai("Décodeur AIS (navires)", lambda m, M: m.recus.put(("A", M.decoder_message(
          [int(b) for b in bits]))),
          {"mmsi": 227006760, "vitesse_nd": 12.3, "route_deg": 90.0, "canal": "A"})
    essai("Décodeur ACARS", lambda m, M: m.evenements.put(dict(M.champs(
          b"2.F-ABCD\x15H1" + b"1\x02M01AAF1234BONJOUR\x03", 0), frequence=131_725_000)),
          {"immat": "F-ABCD", "vol": "AF1234", "texte": "BONJOUR", "mode": "AM", "frequence": 131_725_000})
    essai("Décodeur POCSAG", lambda m, M: m.evenements.put({"ric": 1234, "fonction": 3, "type": "x", "texte": "salut",
          "numerique": "", "message": "salut"}), {"ric": 1234, "message": "salut"})
    essai("Décodeur FT8 / FT4 / FT2", lambda m, M: m.resultats.put((m.reglage, ["12:00:15  -12  +0.3  1234 Hz  CQ F4XYZ JN33"], "")),
          {"snr_db": -12, "dt_s": 0.3, "audio_hz": 1234, "message": "CQ F4XYZ JN33"})
    essai("Décodeur CW", lambda m, M: m.texte.append("CQ"), {"morceau": "CQ"})

    def rtty(m, M):
        m.decodeur.lire_texte, lots = (lambda: lots.pop() if lots else ""), ["RYRY"]
    essai("Décodeur RTTY", rtty, {"morceau": "RYRY"})
    essai("Décodeur PSK", lambda m, M: m.reception._ajouter("CQ DE F4XYZ"), {"morceau": "CQ DE F4XYZ"})
    essai("Décodeur Olivia", lambda m, M: m.reception._ajouter("CQ DE F4XYZ"), {"morceau": "CQ DE F4XYZ"})
    essai("Tonalités CTCSS et DTMF", lambda m, M: (m._evenement({"type": "ctcss", "ref": 88.5, "norme": 88.5, "f": 88.51, "deviation": 500.0}),
          m._evenement({"type": "ctcss_fin", "ref": 88.5, "norme": 88.5, "f": 88.51, "deviation": 500.0, "duree": 3.0})),
          {"type": "ctcss", "tonalite_hz": 88.5, "duree": 3.0})

    def sstv(m, M):
        d, une = m.decodeur, [(M.PAR_NOM["PD120"], np.zeros((496, 640, 3), np.uint8))]
        vrai = d.instantane
        d.instantane = lambda v: (*vrai(v)[:4], [une.pop()] if une else [])
        m.auto.setChecked(False)
    essai("Décodeur SSTV", sstv, {"type": "PD120", "largeur": 640, "lignes": 496})

    def adsb(m, M):
        with m.verrou:
            m.trafic.avions["39ABCD"] = {"icao": "39ABCD", "messages": 3, "trace": [], "vu": time.time(), "altitude": 30000}
        m._t_publie = -10.0
    essai("ADS-B (avions)", adsb, {"icao": "39ABCD", "altitude": 30000, "frequence": 1_090_000_000})
    essai("Voix DMR", lambda m, M: m.dmr.log.append({"n": 1, "t": time.time() - 2, "freq": 439_500_000, "slot": 1, "cc": 1,
          "type": "Groupe", "dst": 208, "src": 2080001, "alias": "", "dur": 2.04, "crypt": False}),
          {"slot": 1, "destination": 208, "duree": 2.0, "chiffre": False}, 5)

    def rds(m, M):
        m.erreur = ""
        m.etat = (m.accord, time.monotonic(), True, 0xF201, "INTER", "Le journal", time.monotonic())
    essai("Stéréo et RDS en FM", rds, {"pi": "F201", "station": "INTER", "texte": "Le journal"})

    def capteur(m, M):
        class Sortie:
            lignes = [b'{"model":"Nexus-TH","id":5,"temperature_C":21.5}\n'] * 2      # salve répétée : un seul message
            canReadLine = lambda s: bool(s.lignes)
            readLine = lambda s: s.lignes.pop()
        vrai, m.decodeur = m.decodeur, Sortie()
        m._lire_trames()
        m.decodeur = vrai
        Sortie.lignes[:] = []
    essai("Capteurs 433 MHz", capteur, {"model": "Nexus-TH", "temperature_C": 21.5, "frequence": 433_920_000})
    f.close()
    print("ÉCHECS :" if echecs else "Tout est bon.", echecs or "", flush=True)
    os._exit(bool(echecs))


if __name__ == "__main__":
    main()
