"""Module Voix DMR sur le flux de relais synthétique de flux_dmr (IQ → voix et journal).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_voix_dmr

Avec un HOME neuf, c'est le vocodeur embarqué dans le module qui sert.
Vérifie : appel de groupe TG 9 (ID 2080001, alias « F4XYZ TEST ») et appel privé pris en cours
trouvés, voix jouée ; avec le TG 91 choisi, l'appel TG 9 est « filtré » et rien n'est joué ;
avec le slot 2 choisi, rien n'est joué non plus (les appels sont sur le slot 1).
"""

import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from scipy import signal

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
spec = importlib.util.spec_from_file_location("voix_dmr", RACINE / "modules-a-telecharger" / "voix_dmr.py")
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)
from tests import flux_dmr as T  # noqa: E402


def essai(slot: int, tg: int) -> tuple[list[dict], float, int]:
    from PySide6.QtWidgets import QApplication
    from sdrmod.bus import Bus
    app = QApplication.instance() or QApplication([])
    centre, taux, vfo = 145_000_000, 960_000, 145_037_500
    dossier = Path(tempfile.mkdtemp())

    class Ctx:
        bus = Bus()
        def frequence(self): return vfo
        def dossier_donnees(self, nom): return dossier

    base = T.moduler(T.flux(), 20, iq_seul=True)
    iq = signal.resample_poly(base, 20, 1)
    iq *= np.exp(2j * np.pi * (vfo - centre) * np.arange(len(iq)) / taux)
    iq = (0.3 * iq + 0.002 * (np.random.default_rng(5).normal(size=len(iq)) + 1j)).astype(np.complex64)
    (dossier / "reglages.json").write_text(f'{{"slot": {slot}, "tg": {tg}, "couper": false}}')
    mod = V.VoixDMR(Ctx())
    mod.demarrer()
    assert mod.vocodeur, "vocodeur introuvable"
    joue = []
    mod._voix = lambda y: joue.append(len(y))
    mod.dmr.on_audio = mod._voix
    w = mod.creer_widget()
    for k in range(0, len(iq), 48_000):
        mod.ctx.bus.publier("iq", iq[k:k + 48_000], centre, taux)
        time.sleep(0.01)
        while not mod.blocs.empty():
            time.sleep(0.01)
        app.processEvents()
    time.sleep(0.3)
    mod._rafraichir()
    lignes = mod.table.rowCount()
    log = list(mod.dmr.log)
    perdus = mod.etat["perdus"]
    mod.arreter()
    w.deleteLater()
    return log, sum(joue) / 48_000, lignes + 1000 * perdus


def main() -> int:
    res = []
    log, s, l = essai(0, 0)
    print(f"--- tous les appels ({V.load_mbe().neo and 'mbelib-neo' or 'mbelib'}) : {s:.2f} s de voix jouée")
    for r in log:
        print(f"    slot {r['slot']} {r['type']} {r['dst']} ← {r['src']} « {r['alias']} » "
              f"{r['dur']:.1f} s écouté={r['ecoute']} chiffré={r['crypt']}")
    g = [r for r in log if r["type"] == "Groupe" and r["dst"] == 9 and r["src"] == 2080001]
    res.append(("OK" if g and g[0]["alias"] == "F4XYZ TEST" and g[0]["ecoute"] else "ÉCHEC")
               + "  appel TG 9 ← 2080001, alias, écouté")
    res.append(("OK" if any(r["type"] == "Privé" and r["dst"] == 2080999 for r in log) else "ÉCHEC")
               + "  appel privé pris en cours (LC intégré)")
    res.append(("OK" if s > 1.0 else "ÉCHEC") + f"  voix jouée ({s:.2f} s)")
    res.append(("OK" if l == len(log) else "ÉCHEC") + "  journal affiché, aucun bloc perdu")
    log, s, _ = essai(0, 91)
    g = [r for r in log if r["type"] == "Groupe" and r["dst"] == 9]
    res.append(("OK" if g and not g[0]["ecoute"] and s == 0 else "ÉCHEC")
               + f"  TG 91 choisi : TG 9 filtré ({s:.2f} s jouées, appel privé compris)")
    log, s, _ = essai(2, 0)
    res.append(("OK" if s == 0 and log else "ÉCHEC") + f"  slot 2 choisi : rien joué ({s:.2f} s)")
    if not any(os.path.exists(c) for c in V.CHEMINS_NEO) and os.uname().machine == "x86_64":
        res.append(("OK" if V.load_mbe().neo and V.FICHIER_EMBARQUE.is_file() else "ÉCHEC") + "  vocodeur embarqué déposé et chargé")
        V.FICHIER_EMBARQUE.unlink()             # chargé en mémoire : ne jamais écrire dessus
        V.FICHIER_EMBARQUE.write_bytes(b"abime")
        res.append(("OK" if V.vocodeur_embarque() and V.FICHIER_EMBARQUE.stat().st_size > 100_000 else "ÉCHEC")
                   + "  fichier abîmé : remis en état")
    print("\n".join(res))
    return 0 if all(r.startswith("OK") for r in res) else 1


if __name__ == "__main__":
    sys.exit(main())
