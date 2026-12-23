"""Modules qui ouvrent leur propre grande fenêtre (carte, « Agrandir ») : ils quittent la colonne de droite,
laissent un bouton « ↩ », et reviennent à leur place.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_grandes_fenetres [capture.png]
"""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-grand-")
CONFIG = Path(os.environ["HOME"]) / ".config/sdr-modulaire"
(CONFIG / "modules").mkdir(parents=True)
SOURCE = Path(__file__).resolve().parent.parent / "modules-a-telecharger"
FICHIERS = ("adsb", "decodeur_ais", "decodeur_aprs")
for n in FICHIERS:
    shutil.copy(SOURCE / f"{n}.py", CONFIG / "modules")
(CONFIG / "fond_carte.txt").write_text("radar\n")       # pas d'accès Internet

from PySide6.QtWidgets import QApplication, QPushButton


def main():
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    from sdrmod.__main__ import appliquer_theme_sombre
    appliquer_theme_sombre(app)
    from sdrmod.ui.fenetre import FenetrePrincipale
    journal = []

    def verifier(cond, msg):
        journal.append(bool(cond))
        print(("OK  " if cond else "ÉCHEC ") + msg)

    def tourner(s=0.6):
        fin = time.monotonic() + s
        while time.monotonic() < fin:
            app.processEvents()
            time.sleep(0.01)

    f = FenetrePrincipale(source="simulation")
    f.resize(1400, 860)
    f.show()
    f.activer_module("S-mètre")
    tourner()
    noms = [n for n, c in f.modules.classes.items() if any(x in str(c) for x in FICHIERS)]
    verifier(len(noms) == len(FICHIERS), f"modules trouvés : {', '.join(noms)}")
    for nom in noms:
        f.activer_module(nom, silencieux=True)
        tourner(0.3)
        dock = f.docks[nom]
        bouton = next((b for b in dock.contenu.findChildren(QPushButton)
                       if any(x in b.text().lower() for x in ("agrandir", "carte", "grand")) and not b.isHidden()), None)
        if bouton is None:
            verifier(False, f"{nom} : bouton d'ouverture introuvable")
            continue
        bouton.click()
        tourner()
        ouvert = f._grandes_fenetres(nom)
        verifier(ouvert and not dock.isVisible() and nom in f.b_agrandis, f"{nom} : ouvert en grand, retiré de la colonne")
        if nom.startswith("ADS-B") and len(sys.argv) > 1:
            f.grab().save(sys.argv[1])
        if nom in f.b_agrandis:
            f.b_agrandis[nom].click()
        tourner()
        verifier(not f._grandes_fenetres(nom) and dock.isVisible() and nom not in f.b_agrandis, f"{nom} : « ↩ » le remet")
        bouton = next((b for b in dock.contenu.findChildren(QPushButton)
                       if any(x in b.text().lower() for x in ("agrandir", "carte", "grand")) and not b.isHidden()), bouton)
        bouton.click()
        tourner()
        for w in f._grandes_fenetres(nom):
            w.close()
        tourner()
        verifier(dock.isVisible() and nom not in f.b_agrandis, f"{nom} : fenêtre fermée, même retour")
        if not nom.startswith("ADS-B"):
            f.desactiver_module(nom)
    # Pas de bouton « Agrandir » : l'icône de la barre de titre suffit, et le contenu remplit la fenêtre
    for n in ("decodeur_ft", "decodeur_wspr", "decodeur_aprs", "sstv", "vumetre", "decodeur_cw"):
        shutil.copy(SOURCE / f"{n}.py", CONFIG / "modules")
    f.modules.decouvrir()
    for nom, zone, gros in (("Décodeur FT8 / FT4 / FT2", "zone", True), ("Décodeur WSPR", "table", True),
                            ("Décodeur APRS", "liste", True), ("Décodeur SSTV", "vue", False),
                            ("Vu-mètre égaliseur", "vue", False), ("Décodeur CW", "zone", False)):
        f.activer_module(nom, silencieux=True)
        tourner()
        dock, m = f.docks[nom], f.modules.actifs[nom]
        z = getattr(m, zone)
        if nom.startswith("Décodeur FT8"):
            z.setPlainText("\n".join(f"18:15:{i:02d}  {-i:+3d}  +0.2  1{i}50 Hz  CQ F4HXN JN33" for i in range(12)))
            lignes = z.viewport().height() / z.fontMetrics().lineSpacing()
            verifier(10 <= lignes < 11, f"FT8 : {lignes:.1f} lignes dans la colonne")
        avant, police = z.height(), z.font().pointSize()
        verifier(not any(x in b.text() for b in dock.contenu.findChildren(QPushButton) for x in ("grandir", "Réduire")),
                 f"{nom} : pas de bouton « Agrandir »")
        dock.setFloating(True)
        tourner()
        verifier(z.height() > 1.25 * avant and z.height() > 0.5 * dock.height() and (z.font().pointSize() > police) == gros,
                 f"{nom} agrandi : {avant} → {z.height()} pixels sur {dock.height()}")
        if len(sys.argv) > 1:
            dock.grab().save(sys.argv[1].replace(".png", f"_{nom[-4:].strip()}.png"))
        f.b_agrandis[nom].click()
        tourner()
        verifier(z.height() == avant and z.font().pointSize() == police and dock.isVisible(),
                 f"{nom} : remis dans la colonne ({z.height()} pixels)")
        f.desactiver_module(nom)
    adsb = next(n for n in noms if n.startswith("ADS-B"))
    f.modules.actifs[adsb]._ouvrir()
    tourner()
    f.close()
    g = FenetrePrincipale(source="simulation")
    g.show()
    tourner()
    verifier(adsb in json.loads((CONFIG / "reglages.json").read_text())["modules_actifs"]
             and g.docks[adsb].isVisible(), "application fermée carte ouverte : module à sa place au redémarrage")
    g.close()
    tourner()                           # destructions différées de Qt
    sys.stdout.flush()
    # deux fenêtres principales dans un même programme (jamais le cas dans l'application) : Qt plante
    # quand Python les détruit à la sortie, une fois tous les contrôles faits
    os._exit(0 if all(journal) else 1)


if __name__ == "__main__":
    sys.exit(main())
