"""Module Sortie MQTT contre un vrai serveur Mosquitto (Docker, image eclipse-mosquitto:2), dans l'application.

Vérifie : rien d'envoyé avant « Connecter », mot de passe refusé puis accepté, sujets et JSON reçus par
mosquitto_sub, accents, valeurs numpy et NaN, texte CW regroupé, messages gardés pendant une coupure du serveur,
« hors ligne » au retrait et en cas de coupure brutale, fichier de réglages privé.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_sortie_mqtt [capture.png]
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DOSSIER = tempfile.mkdtemp(prefix="sdrmod-mqtt-")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = DOSSIER

import numpy as np                                                                    # noqa: E402
from PySide6.QtCore import QCoreApplication                                           # noqa: E402
from PySide6.QtWidgets import QApplication                                            # noqa: E402

RACINE = Path(__file__).resolve().parent.parent
NOM = f"sdrmod-essai-mqtt-{os.getpid()}"
PORT = 18883
echecs = 0


def verifier(ok, texte):
    global echecs
    echecs += not ok
    print("  ok " if ok else "  ÉCHEC ", texte)


def docker(*a, **k):
    return subprocess.run(["docker", *a], capture_output=True, text=True, **k)


def attendre(condition, delai=8.0):
    fin = time.monotonic() + delai
    while time.monotonic() < fin:
        QCoreApplication.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    return False


def main():
    conf = Path(DOSSIER) / "conf"
    conf.mkdir()
    conf.chmod(0o755)
    (conf / "mosquitto.conf").write_text("listener 1883\npassword_file /tmp/passe\nallow_anonymous false\n")
    depart = "mosquitto_passwd -b -c /tmp/passe radio 'clé à molette' && chown mosquitto /tmp/passe; exec mosquitto -c /conf/mosquitto.conf"
    r = docker("run", "-d", "--rm", "--name", NOM, "-p", f"127.0.0.1:{PORT}:1883", "-v", f"{conf}:/conf:ro",
               "eclipse-mosquitto:2", "sh", "-c", depart)
    if r.returncode:
        sys.exit("Docker : " + r.stderr)
    abonne = None
    try:
        time.sleep(1.5)
        recu = open(Path(DOSSIER) / "recu.txt", "w+")
        abonne = subprocess.Popen(["docker", "exec", NOM, "mosquitto_sub", "-u", "radio", "-P", "clé à molette", "-t", "#", "-v"],
                                  stdout=recu)
        time.sleep(1)

        def messages():
            return [tuple(l.split(" ", 1)) for l in (Path(DOSSIER) / "recu.txt").read_text().splitlines()]

        def dernier(sujet):
            return next((c for s, c in reversed(messages()) if s == sujet), None)

        app = QApplication.instance() or QApplication(sys.argv[:1])
        app.setStyle("Fusion")
        from sdrmod.__main__ import appliquer_theme_sombre
        appliquer_theme_sombre(app)
        from sdrmod.ui.fenetre import FenetrePrincipale
        f = FenetrePrincipale(source="simulation")
        f.modules.dossiers = [RACINE / "modules", RACINE / "modules-a-telecharger"]
        f.modules.decouvrir()
        f.activer_module("Sortie MQTT", silencieux=True)
        m = f.modules.actifs["Sortie MQTT"]
        bus = m.ctx.bus
        bus.publier("decodage", "Décodeur APRS", {"trame": "perdu"})
        attendre(lambda: False, 0.7)
        verifier(m.client is None and not messages(), f"rien n'est envoyé avant « Connecter » ({m.statut.text()})")

        m.e_hote.setText("127.0.0.1")
        m.e_port.setValue(PORT)
        m.e_utilisateur.setText("radio")
        m.e_passe.setText("faux")
        m.e_periode.setValue(1)
        m.bouton.click()
        attendre(lambda: "refusé" in m.statut.text())
        verifier("mot de passe" in m.statut.text(), m.statut.text())
        m.bouton.click()
        m.e_passe.setText("clé à molette")
        m.bouton.click()
        verifier(attendre(lambda: m.client.connecte and dernier("sdr/recepteur")), "connexion avec le bon mot de passe")
        verifier(dernier("sdr/etat") == "en ligne", "sdr/etat = en ligne")
        verifier(oct(m.fichier.stat().st_mode & 0o777) == "0o600", "réglages lisibles par l'utilisateur seul")

        f.regler_frequence(144_800_000)
        verifier(attendre(lambda: json.loads(dernier("sdr/recepteur"))["frequence"] == 144_800_000), "fréquence suivie")
        m.debut, m.nombre, m.somme, m.maxi = time.monotonic(), 0, 0.0, float("-inf")
        for v in (-60.0, -40.0, float("-inf")):
            bus.publier("niveau", np.float32(v))
        attendre(lambda: False, 1.1)
        bus.publier("niveau", -50.0)
        attendre(lambda: dernier("sdr/niveau"))
        n = json.loads(dernier("sdr/niveau") or "{}")
        verifier(n.get("maximum_dbfs") == -40 and n.get("niveau_dbfs") == -50, f"niveau moyen et maximal {n}")

        bus.publier("decodage", "Décodeur APRS", {"source": "F4XYZ", "commentaire": "été à Nîmes", "lat": np.float64(43.8),
                                                   "vide": float("nan"), "octets": b"\x01"})
        attendre(lambda: dernier("sdr/decodage/aprs"))
        d = json.loads(dernier("sdr/decodage/aprs") or "{}")
        verifier(d.get("commentaire") == "été à Nîmes" and d.get("lat") == 43.8 and d.get("vide") is None
                 and d.get("horodatage", "").endswith("Z"), f"décodage {d}")
        bus.publier("decodage", "Mon décodeur à moi", {"x": 1})
        verifier(attendre(lambda: dernier("sdr/decodage/mon_decodeur_a_moi")), "module inconnu : sujet tiré de son nom")
        for c in "CQ CQ DE F4XYZ K":
            bus.publier("decodage", "Décodeur CW", {"morceau": c})
        attendre(lambda: dernier("sdr/decodage/cw"), 7)
        cw = [c for s, c in messages() if s == "sdr/decodage/cw"]
        verifier(len(cw) == 1 and json.loads(cw[0])["texte"] == "CQ CQ DE F4XYZ K", "texte CW regroupé en un message")
        long = "é" * 30000
        bus.publier("decodage", "Décodeur APRS", {"trame": long})
        verifier(attendre(lambda: json.loads(dernier("sdr/decodage/aprs")).get("trame") == long), "long message (60 ko)")
        if len(sys.argv) > 1:
            m._rafraichir()
            f.resize(1400, 900)
            f.show()
            attendre(lambda: False, 0.5)
            m.statut.window().grab().save(sys.argv[1])

        docker("pause", NOM)                                    # serveur muet : la coupure se voit au battement
        t0 = time.monotonic()
        bus.publier("decodage", "Décodeur POCSAG", {"ric": 1})
        attendre(lambda: not m.client.connecte, 30)
        verifier(not m.client.connecte, f"serveur muet repéré en {time.monotonic() - t0:.0f} s : {m.client.erreur}")
        bus.publier("decodage", "Décodeur POCSAG", {"ric": 2})
        t0 = time.monotonic()
        for _ in range(1200):
            bus.publier("decodage", "Décodeur AIS (navires)", {"mmsi": _})
        verifier(time.monotonic() - t0 < 1 and len(m.client.attente) == 1000, "publier ne bloque pas ; 1000 messages gardés")
        docker("unpause", NOM)
        verifier(attendre(lambda: m.client.connecte and not m.client.attente, 25), "reconnexion seule")
        ok = attendre(lambda: sum(s == "sdr/decodage/ais" for s, _ in messages()) >= 990)
        ais = [json.loads(c)["mmsi"] for s, c in messages() if s == "sdr/decodage/ais"]
        verifier(ok and ais[-1] == 1199 and ais == sorted(ais), f"messages en attente envoyés dans l'ordre ({len(ais)})")

        client = m.client
        f.desactiver_module("Sortie MQTT")
        verifier(attendre(lambda: dernier("sdr/etat") == "hors ligne") and not client.fil.is_alive(), "hors ligne au retrait, fil arrêté")
        f.activer_module("Sortie MQTT", silencieux=True)
        m = f.modules.actifs["Sortie MQTT"]
        verifier(attendre(lambda: m.client is not None and m.client.connecte), "réactivé : reconnecté tout seul")
        f.desactiver_module("Sortie MQTT")
        f.close()
    finally:
        if abonne:
            abonne.kill()
        docker("rm", "-f", NOM)
    print("ÉCHECS :" if echecs else "Tout est bon.", echecs or "")
    sys.exit(bool(echecs))


if __name__ == "__main__":
    main()
