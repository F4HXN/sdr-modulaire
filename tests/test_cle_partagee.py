"""Clé partagée entre le récepteur et le module Capteurs 433 MHz, et fin du programme. Sans clé : un faux
rtl_433 (script qui attend) et une fausse source « rtlsdr » qui refuse de s'ouvrir s'il tourne encore.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_cle_partagee
"""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
RACINE = Path(__file__).resolve().parent.parent


def attendre(condition, delai=4.0):
    fin = time.monotonic() + delai
    while time.monotonic() < fin and not condition():
        time.sleep(0.05)
    return condition()


def vivant(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def preparer():
    """HOME jetable avec le faux rtl_433, qui note son numéro de processus."""
    maison = Path(tempfile.mkdtemp(prefix="sdrmod-cle-"))
    (maison / "bin").mkdir()
    faux = maison / "bin" / "rtl_433"
    faux.write_text(f"#!/bin/sh\necho $$ > {maison}/pid\nexec sleep 60\n")
    faux.chmod(0o755)
    os.environ["HOME"] = str(maison)
    os.environ["PATH"] = f"{maison / 'bin'}:{os.environ['PATH']}"
    return maison


def fenetre(maison):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv[:1])
    from sdrmod.sources import SOURCES
    from sdrmod.sources.simulation import SourceSimulation

    class Cle(SourceSimulation):
        def __init__(self, index=0, serie=""):
            super().__init__()

        def ouvrir(self, taux, frequence):
            if vivant(int((maison / "pid").read_text())):
                raise RuntimeError("LIBUSB_ERROR_BUSY")
            super().ouvrir(taux, frequence)
    SOURCES["rtlsdr"] = Cle
    from sdrmod.ui.fenetre import FenetrePrincipale
    f = FenetrePrincipale(source="rtlsdr")
    f.show()
    f.activer_module("Capteurs 433 MHz")
    fin = time.monotonic() + 4
    while time.monotonic() < fin and not ((maison / "pid").exists() and (maison / "pid").read_text().strip()):
        app.processEvents()
        time.sleep(0.02)
    return app, f


def main():
    maison = preparer()
    if "--enfant" in sys.argv:              # instance que l'essai tue brutalement
        app, f = fenetre(maison)
        app.exec()
        return 0
    journal = []

    def verifier(cond, msg):
        journal.append(bool(cond))
        print(("OK  " if cond else "ÉCHEC ") + msg)

    from PySide6.QtWidgets import QMessageBox
    messages = []
    QMessageBox.warning = staticmethod(lambda *a: messages.append(a[2]))
    app, f = fenetre(maison)
    pid = int((maison / "pid").read_text())
    verifier(vivant(pid), "réception arrêtée : rtl_433 écoute la clé")
    f.demarrer()
    verifier(f.moteur.actif and not messages, "Démarrer : rtl_433 rend la clé, le récepteur s'ouvre")
    verifier(not vivant(pid), "rtl_433 arrêté")
    f.moteur.arreter()
    module = f.modules.actifs["Capteurs 433 MHz"]
    module.essai_direct = 0.0
    (maison / "pid").unlink()
    fin = time.monotonic() + 4
    while time.monotonic() < fin and not (maison / "pid").exists():
        app.processEvents()
        time.sleep(0.02)
    time.sleep(0.1)
    pid = int((maison / "pid").read_text())
    finie = []
    f.fermee.connect(lambda: finie.append(True))
    f.close()
    verifier(finie and attendre(lambda: not vivant(pid)), "fermeture : rtl_433 arrêté, fin du programme demandée")

    if sys.platform == "linux":
        (maison / "pid").unlink()
        p = subprocess.Popen([sys.executable, "-m", "tests.test_cle_partagee", "--enfant"], cwd=RACINE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # l'enfant refait son propre dossier ; son faux rtl_433 y note son numéro
        def pids():
            r = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
            return [int(x) for x in r]
        attendre(lambda: bool(pids()), 12)
        time.sleep(0.5)
        enfants = pids()
        p.send_signal(signal.SIGKILL)
        p.wait()
        verifier(enfants and attendre(lambda: not any(vivant(x) for x in enfants)),
                 "application tuée d'un coup : rtl_433 s'arrête aussi")
    return 0 if all(journal) else 1


if __name__ == "__main__":
    sys.exit(main())
