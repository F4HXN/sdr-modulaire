"""Module Mémoires : gestion (ajout, modification, suppression, groupes, recherche, rappel)
et fichiers (CSV compatible CHIRP, JSON).

Le CSV est contrôlé par CHIRP lui-même quand il est installé (bibliothèque « chirp » du système) :
CHIRP relit notre export, et un fichier écrit par CHIRP est importé par le module.

    HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen python3 -m tests.test_memoires
"""

import json
import os
import subprocess
import sys
import time
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication  # noqa: E402

RACINE = Path(__file__).resolve().parent.parent
journal = []


def verifier(cond, msg):
    journal.append(("OK  " if cond else "ÉCHEC ") + msg)


# CHIRP tourne avec le Python du système (il n'est pas dans le venv).
CHIRP_LIRE = r"""
import sys
from chirp.drivers import generic_csv
r = generic_csv.CSVRadio(sys.argv[1])
for m in r.get_memories():
    if not m.empty:
        print(f"{m.freq}|{m.name}|{m.mode}|{m.comment}")
"""
CHIRP_ECRIRE = r"""
import sys
from chirp import chirp_common
from chirp.drivers import generic_csv
r = generic_csv.CSVRadio(None)
for i, (f, nom, mode) in enumerate([(145_600_000, "F1ZXX R2", "FM"), (118_700_000, "Tour LFMN", "AM"),
                                    (14_074_000, "FT8 20m", "USB"), (145_500_000, "Appel", "FM")]):
    m = chirp_common.Memory()
    m.number, m.freq, m.name, m.mode, m.comment = i, f, nom, mode, "Club"
    r.set_memory(m)
r.save(sys.argv[1])
"""


def chirp(script, chemin):
    try:
        return subprocess.run(["/usr/bin/python3", "-c", script, str(chemin)], capture_output=True,
                              text=True, timeout=60, env={"PATH": "/usr/bin:/bin", "HOME": tempfile.mkdtemp()})
    except (OSError, subprocess.TimeoutExpired):
        return None


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    from sdrmod.ui.fenetre import FenetrePrincipale
    f = FenetrePrincipale(source="simulation")
    verifier(f.activer_module("Mémoires"), "module Mémoires ajouté")
    mod = f.modules.actifs["Mémoires"]
    M = sys.modules[type(mod).__module__]
    app.processEvents()
    # DMR : une fréquence à quelques centaines de Hz du canal est recalée sur la grille de 6,25 kHz
    nm = lambda f, mode: M.normaliser({"nom": "x", "frequence": f, "mode": mode}, mod.modes())["frequence"]
    verifier(nm(439149900, "DMR") == 439150000 and nm(439462500, "DMR") == 439462500
             and nm(439149900, "NFM") == 439149900 and nm(439153000, "DMR") == 439153000,
             "DMR : 439,1499 recalé sur 439,1500 ; 439,4625 gardé ; NFM et écart > 1 kHz inchangés")
    verifier(mod.table.rowCount() == 3 and mod.table.item(0, 1).text() == "145.5000",
             f"liste par défaut triée par nom : {[mod.table.item(r, 3).text() for r in range(mod.table.rowCount())]}")

    # Ajout / modification par la boîte de dialogue (réponses simulées)
    reponses = []
    mod._dialogue = lambda titre, m: reponses.pop(0)
    f.regler_mode("NFM")
    f.regler_frequence(145_600_000)
    reponses.append({"nom": "Relais R2", "frequence": round(f.reglages.frequence), "mode": "NFM", "groupe": "Relais"})
    mod._ajouter()
    verifier(any(m["nom"] == "Relais R2" and m["frequence"] == 145_600_000 for m in mod.memoires),
             "Ajouter : fréquence actuelle mémorisée")
    sel = [mod.visibles[ix.row()] for ix in mod.table.selectionModel().selectedRows()]
    verifier(len(sel) == 1 and mod.memoires[sel[0]]["nom"] == "Relais R2", "la nouvelle mémoire est sélectionnée")
    reponses.append({"nom": "Relais R2 Nice", "frequence": 145_612_500, "mode": "NFM", "groupe": "Relais"})
    mod._modifier()
    verifier([m["frequence"] for m in mod.memoires if m["nom"] == "Relais R2 Nice"] == [145_612_500],
             "Modifier : nom et fréquence changés")
    disque = json.loads(mod.fichier.read_text(encoding="utf-8"))
    verifier(any(m["nom"] == "Relais R2 Nice" for m in disque), "enregistré automatiquement dans memoires.json")

    # Groupes, recherche, rappel
    mod.c_groupe.setCurrentText("Relais")
    verifier(mod.table.rowCount() == 1 and mod.table.item(0, 0).text() == "4",
             f"filtre de groupe « Relais » : {mod.table.rowCount()} ligne, CH {mod.table.item(0, 0).text()}")
    mod.c_groupe.setCurrentText(M.TOUS)
    mod.recherche.setText("433,5")
    verifier(mod.table.rowCount() == 1 and mod.table.item(0, 3).text() == "Appel FM 70 cm", "recherche « 433,5 »")
    mod.recherche.setText("")
    f.regler_frequence(100_000_000)
    mod._rappeler(2)
    verifier(f.reglages.frequence == 144_800_000 and f.reglages.mode == "NFM", "double-clic : fréquence rappelée")

    # Suppression
    mod.table.selectRow(2)
    mod._supprimer()
    verifier(len(mod.memoires) == 3 and all(m["nom"] != "APRS" for m in mod.memoires), "Supprimer")

    # Fichiers
    d = Path(tempfile.mkdtemp())
    mod.memoires.append({"nom": "Tour, « LFMN »", "frequence": 118_700_000, "mode": "AM", "groupe": "Aviation"})
    mod._enregistrer()
    mod.exporter_vers(d / "m.json")
    mod.exporter_vers(d / "m.csv")
    avant = [dict(m) for m in mod.memoires]
    mod.memoires.clear()
    n, _, _ = mod.importer_texte((d / "m.json").read_text(encoding="utf-8"))
    verifier(mod.memoires == avant and n == 4, f"JSON : export puis import à l'identique ({n} mémoires)")
    n, majs, dbl = mod.importer_texte((d / "m.csv").read_text(encoding="utf-8"))
    verifier(n == 0 and majs == 0 and dbl == 4, f"CSV réimporté : aucun doublon ajouté ({dbl} inchangées)")
    mod.memoires.clear()
    mod.importer_texte((d / "m.csv").read_text(encoding="utf-8"))
    verifier(mod.memoires == avant, "CSV : export puis import à l'identique (nom avec virgule et guillemets)")
    francais = "Nom;Fréquence;Mode;Groupe\nBalise;144,4;usb;Balises\nmauvais;abc;FM;\n"
    n, _, _ = mod.importer_texte(francais)
    verifier(n == 1 and any(m["frequence"] == 144_400_000 and m["mode"] == "USB" for m in mod.memoires),
             "CSV en français (point-virgule, virgule décimale) ; ligne illisible ignorée")
    verifier(mod.importer_texte("rien d'utile") == (None, 0, 0), "fichier sans mémoire : refusé")

    # Comme SDR Web : plusieurs TG sur une même fréquence, CSV avec Slot et TG, ordre naturel des noms
    tgs = [("France", 208), ("Europe", 92), ("WW DMR", 91), ("Relais 10", 2080), ("Relais 2", 2084)]
    dmr = [{"nom": n, "frequence": 439_150_000, "mode": "DMR", "groupe": "Hotspot", "slot": 0, "tg": t} for n, t in tgs]
    sauve = list(mod.memoires)
    n, majs, _ = mod.importer_texte(json.dumps(dmr))
    verifier(n == 5 and majs == 0, f"5 TG sur 439,150 MHz : tous importés ({n})")
    mod.exporter_vers(d / "dmr.csv")
    texte = (d / "dmr.csv").read_text(encoding="utf-8")
    verifier(texte.splitlines()[0].endswith(",Slot,TG") and ",DMR," in texte and texte.count(",0,2080") == 1,
             "CSV : colonnes Slot et TG des mémoires DMR")
    mod.memoires.clear()
    mod.importer_texte(texte)
    lus = sorted((m["nom"], m["tg"]) for m in mod.memoires if m["mode"] == "DMR")
    verifier(lus == sorted(tgs), f"CSV relu : les 5 TG gardés avec leur numéro {lus}")
    noms = [m["nom"] for m in mod.memoires if m["mode"] == "DMR"]
    verifier(noms.index("Relais 2") < noms.index("Relais 10"), f"ordre naturel : Relais 2 avant Relais 10 {noms}")
    n, majs, pareilles = mod.importer_texte(json.dumps([dict(dmr[0], nom="France 208")]))
    verifier(n == 0 and majs == 1 and any(m["nom"] == "France 208" for m in mod.memoires),
             "réimport d'une mémoire renommée : mise à jour, pas de doublon")
    verifier(M.nom_export("csv").startswith("memoires_") and M.nom_export("csv").endswith(".csv")
             and len(M.nom_export("csv")) == len("memoires_2026-12-11_14h05.csv"), f"nom d'export daté {M.nom_export('csv')}")
    mod.memoires[:] = sauve
    mod._enregistrer()

    # Scans dans le module Mémoires (comme SDR Web)
    import time as _t
    sauve = list(mod.memoires)
    mod.memoires[:] = [
        {"nom": "Relais A", "frequence": 145_600_000, "mode": "NFM", "groupe": "Scan"},
        {"nom": "Relais B", "frequence": 145_650_000, "mode": "NFM", "groupe": "Scan"},
        {"nom": "Relais C", "frequence": 145_700_000, "mode": "NFM", "groupe": "Scan"},
        {"nom": "France", "frequence": 439_150_000, "mode": "DMR", "groupe": "Scan", "slot": 0, "tg": 208},
        {"nom": "Europe", "frequence": 439_150_000, "mode": "DMR", "groupe": "Scan", "slot": 0, "tg": 92},
        {"nom": "Autre relais", "frequence": 430_500_000, "mode": "DMR", "groupe": "Scan", "slot": 2, "tg": 9}]
    mod._enregistrer()
    mod.c_groupe.setCurrentText("Scan")
    rang = next(r for r, i in enumerate(mod.visibles) if mod.memoires[i]["nom"] == "Relais C")
    mod.table.item(rang, 0).setCheckState(Qt.Unchecked)
    verifier(next(m for m in mod.memoires if m["nom"] == "Relais C").get("scan") is False, "case décochée : mémoire hors scan")
    verifier(not mod.b_scan_c.isHidden() and not mod.b_scan_tg.isHidden(), "groupe mélangé : les deux boutons de scan")
    mod.basculer_scan("canaux")
    s = mod.scan
    verifier(s and [m["nom"] for m in s["cochees"]] == ["Relais A", "Relais B"], "Scan canaux : mémoires cochées hors DMR")
    verifier(f.reglages.frequence == 145_600_000, "Scan canaux : accord sur la 1re mémoire")
    # bruit à -80 dBFS sur quelques tours, puis signal à -50 sur Relais B
    for _ in range(4):
        s["t_accord"] -= 1
        mod.niveaux.append((_t.monotonic(), -80.0))
        mod._pas_canaux()
    while s["m"]["nom"] != "Relais B":
        s["t_accord"] -= 1
        mod.niveaux.append((_t.monotonic(), -80.0))
        mod._pas_canaux()
    s["t_accord"] -= 1
    mod.niveaux.append((_t.monotonic(), -50.0))
    mod._pas_canaux()
    verifier(s["etat"] == "signal" and s["entendue"]["nom"] == "Relais B", f"Scan canaux : arrêt sur le signal ({mod.l_scan.text()})")
    f.regler_frequence(100_000_000)
    mod._pas_canaux()
    verifier(mod.scan is None and "à la main" in mod.l_scan.text(), "Scan canaux : arrêté par un accord à la main")

    class VoixFactice:
        nom = "Voix DMR"
        def __init__(self): self.paires, self.appel = None, None
        def regler_scan(self, p): self.paires = p
        def regler_canal(self, *a): pass
        def appel_entendu(self): return self.appel
        def signal_present(self): return self.appel is not None
    voix = VoixFactice()
    ctx = mod.ctx
    vrai_activer, vrai_module = ctx.activer_module, ctx.module
    ctx.activer_module = lambda nom: voix if nom == "Voix DMR" else vrai_activer(nom)
    ctx.module = lambda nom: voix if nom == "Voix DMR" else vrai_module(nom)
    mod.basculer_scan("tg")
    s = mod.scan
    verifier(s and s["frequences"] == [430_500_000, 439_150_000] and f.reglages.mode == "DMR",
             f"Scan TG : 2 fréquences, mode DMR ({s and s['frequences']})")
    verifier(voix.paires == [(2, 9)], f"Scan TG : TG de la 1re fréquence donnés à Voix DMR {voix.paires}")
    s["jusque"] = 0
    mod._pas_tg()
    verifier(f.reglages.frequence == 439_150_000 and sorted(voix.paires) == [(0, 92), (0, 208)],
             f"Scan TG : fréquence suivante, ses deux TG écoutés à la fois {voix.paires}")
    vus = [mod.choisie["nom"]]
    for _ in range(2):                         # en attente d'un appel : les canaux défilent à côté de la fréquence
        s["jusque"], s["t_defile"] = time.monotonic() + 60, 0
        mod._pas_tg()
        vus.append(mod.choisie["nom"])
    verifier(sorted(vus[:2]) == sorted(set(vus[:2])) and len(set(vus)) == 2 and vus[0] == vus[2]
             and f.reglages.frequence == 439_150_000,
             f"Scan TG : les canaux de la fréquence défilent à côté de la fréquence {vus}")
    voix.appel = (1, 92)
    s["jusque"] = 0
    mod._pas_tg()
    verifier(s["entendue"]["nom"] == "Europe" and f.reglages.frequence == 439_150_000,
             f"Scan TG : appel TG 92 entendu, le scan reste ({mod.l_scan.text()})")
    voix.appel = None
    s["tenue"] = s["jusque"] = 0
    mod._pas_tg()
    verifier(f.reglages.frequence == 430_500_000, "Scan TG : fin de l'appel, reprise")
    mod.basculer_scan("tg")
    verifier(mod.scan is None and voix.paires is None, "Scan TG arrêté : Voix DMR revient à son réglage")
    ctx.activer_module, ctx.module = vrai_activer, vrai_module
    mod.c_groupe.setCurrentText(M.TOUS)
    mod.memoires[:] = sauve
    mod._enregistrer()

    # CHIRP, vérification indépendante
    r = chirp(CHIRP_LIRE, d / "m.csv")
    if r is None or r.returncode:
        journal.append("INFO  CHIRP absent : CSV non contrôlé par CHIRP" + (f" ({r.stderr.strip()[-200:]})" if r else ""))
    else:
        lu = [l.split("|") for l in r.stdout.strip().splitlines()]
        attendu = [[str(m["frequence"]), m["nom"], M.VERS_CHIRP[m["mode"]], m["groupe"]] for m in avant]
        verifier(lu == attendu, f"CHIRP relit notre CSV : {len(lu)} mémoires identiques")
        r = chirp(CHIRP_ECRIRE, d / "chirp.csv")
        mod.memoires.clear()
        n, _, _ = mod.importer_texte((d / "chirp.csv").read_text(encoding="utf-8-sig"))
        vu = [(m["frequence"], m["nom"], m["mode"], m["groupe"]) for m in mod.memoires]
        verifier(sorted(vu) == [(14_074_000, "FT8 20m", "USB", "Club"), (118_700_000, "Tour LFMN", "AM", "Club"),
                        (145_500_000, "Appel", "NFM", "Club"), (145_600_000, "F1ZXX R2", "NFM", "Club")],
                 f"fichier écrit par CHIRP importé : {n} mémoires, modes et groupes justes")

    # Mode DMR : slot et TG, rappel en NFM avec le module Voix DMR
    import shutil
    from sdrmod.config import DOSSIER_CONFIG
    reponses.append({"nom": "Hotspot", "frequence": 439_150_000, "mode": "DMR", "groupe": "", "slot": 2, "tg": 91})
    mod._ajouter()
    hs = next((m for m in mod.memoires if m["nom"] == "Hotspot"), None)
    verifier(hs is not None and hs["mode"] == "DMR" and hs["slot"] == 2 and hs["tg"] == 91, "mémoire DMR : slot 2, TG 91")
    rang = next(r for r in range(mod.table.rowCount()) if mod.table.item(r, 3).text() == "Hotspot")
    verifier(mod.table.item(rang, 2).text() == "DMR 91" and "TS2 · TG 91" in mod.table.item(rang, 2).toolTip(),
             f"tableau : « {mod.table.item(rang, 2).text()} », {mod.table.item(rang, 2).toolTip()}")
    lu = json.loads(mod.fichier.read_text(encoding="utf-8"))
    verifier(any(m.get("mode") == "DMR" and m.get("slot") == 2 and m.get("tg") == 91 for m in lu),
             "mémoire DMR enregistrée avec slot et TG")
    f.regler_mode("AM")
    mod._rappeler(rang)
    app.processEvents()
    verifier(f.reglages.frequence == 439_150_000 and f.reglages.mode == "DMR" and "absent" in mod.etat.text(),
             f"rappel DMR sans le module Voix DMR : mode DMR, {mod.etat.text()[:60]}…")
    f.regler_mode("NFM")
    (DOSSIER_CONFIG / "modules").mkdir(parents=True, exist_ok=True)
    shutil.copy(RACINE / "modules-a-telecharger" / "voix_dmr.py", DOSSIER_CONFIG / "modules")
    mod._rappeler(rang)
    voix = f.modules.actifs.get("Voix DMR")
    verifier(voix is not None and voix.dmr.slot_sel == 2 and voix.dmr.tg_sel == 91
             and voix.c_slot.currentText() == "Slot 2" and voix.c_tg.currentText() == "91",
             "rappel DMR : module Voix DMR activé sur le slot 2, TG 91")
    vu = []
    mod._dialogue = lambda titre, m: vu.append(dict(m))
    mod._ajouter()
    verifier(vu and vu[0]["mode"] == "DMR" and vu[0]["slot"] == 2 and vu[0]["tg"] == 91,
             "Ajouter pendant l'écoute DMR : mode DMR, slot et TG repris")
    n, _, _ = mod.importer_texte(json.dumps([{"nom": "Relais", "frequence": 430_500_000, "mode": "dmr",
                                           "slot": "Slot 1", "tg": "TG 208"}]))
    r = next((m for m in mod.memoires if m["nom"] == "Relais" and m["frequence"] == 430_500_000), None)
    verifier(n == 1 and r and r["mode"] == "DMR" and r["slot"] == 1 and r["tg"] == 208,
             "import JSON d'une mémoire DMR (« Slot 1 », « TG 208 »)")
    app.processEvents()
    verifier(len([d for d in f.docks if d == "Voix DMR"]) == 1, "un seul panneau Voix DMR")
    f.regler_mode("NFM")
    app.processEvents()
    verifier("Voix DMR" not in f.modules.actifs and f.reglages.mode == "NFM",
             "mode NFM : Voix DMR retiré (activé par la mémoire DMR)")
    f.regler_mode("DMR")
    app.processEvents()
    verifier("Voix DMR" in f.modules.actifs and f.c_mode.currentText() == "DMR",
             "mode DMR choisi en haut : Voix DMR activé")
    f.regler_mode("NFM")
    app.processEvents()
    f.activer_module("Voix DMR")
    f.regler_mode("DMR")
    app.processEvents()
    f.regler_mode("AM")
    app.processEvents()
    verifier("Voix DMR" in f.modules.actifs, "Voix DMR activé à la main : gardé en quittant le mode DMR")
    f.desactiver_module("Voix DMR")

    # Gestion des groupes
    mod.memoires = [M.normaliser(x, mod.modes()) for x in (
        {"nom": "A", "frequence": 145_600_000, "mode": "NFM", "groupe": "Relais"},
        {"nom": "B", "frequence": 145_650_000, "mode": "NFM", "groupe": "Relais"},
        {"nom": "C", "frequence": 118_700_000, "mode": "AM", "groupe": "Aviation"},
        {"nom": "D", "frequence": 433_500_000, "mode": "NFM", "groupe": ""})]
    mod.ordre_groupes = []
    mod._enregistrer()
    verifier(mod.groupes() == ["Aviation", "Relais"], f"groupes : {mod.groupes()}")
    mod.creer_groupe("Balises")
    verifier(mod.groupes() == ["Aviation", "Relais", "Balises"] and mod.c_groupe.findText("Balises") >= 0,
             "groupe vide créé, proposé dans le filtre")
    mod.deplacer_groupe("Balises", -1)
    mod.deplacer_groupe("Balises", -1)
    verifier(mod.groupes()[0] == "Balises", f"groupe monté en tête : {mod.groupes()}")
    mod.c_groupe.setCurrentText("Relais")
    mod.renommer_groupe("Relais", "Relais VHF")
    verifier(all(m["groupe"] == "Relais VHF" for m in mod.memoires if m["nom"] in "AB")
             and mod.c_groupe.currentText() == "Relais VHF" and mod.table.rowCount() == 2,
             "groupe renommé : mémoires et filtre suivent")
    mod.c_groupe.setCurrentText(M.SANS)
    verifier(mod.table.rowCount() == 1 and mod.table.item(0, 3).text() == "D", "filtre « Sans groupe »")
    mod.c_groupe.setCurrentText(M.TOUS)
    d = next(i for i, m in enumerate(mod.memoires) if m["nom"] == "D")
    c = next(i for i, m in enumerate(mod.memoires) if m["nom"] == "C")
    mod.ranger([d, c], "Balises")
    verifier(sorted(m["nom"] for m in mod.memoires if m["groupe"] == "Balises") == ["C", "D"],
             "sélection rangée dans un groupe")
    mod.renommer_groupe("Balises", "Relais VHF")
    verifier(len([m for m in mod.memoires if m["groupe"] == "Relais VHF"]) == 4 and "Balises" not in mod.groupes(),
             "renommer vers un nom existant : groupes réunis")
    mod.supprimer_groupe("Relais VHF")
    verifier(len(mod.memoires) == 4 and all(not m["groupe"] for m in mod.memoires) and "Relais VHF" not in mod.groupes(),
             "groupe supprimé : mémoires gardées, sans groupe")
    mod.creer_groupe("Vide")
    f.desactiver_module("Mémoires")
    f.activer_module("Mémoires")
    mod = f.modules.actifs["Mémoires"]
    verifier("Vide" in mod.groupes(), "groupe vide retrouvé au redémarrage du module (groupes.json)")
    dlg = M.DialogueGroupes(mod)
    verifier([dlg.liste.item(i).text() for i in range(dlg.liste.count())] == ["Aviation  (0)", "Vide  (0)", "— sans groupe (4)"], f"fenêtre Groupes : {[dlg.liste.item(i).text() for i in range(dlg.liste.count())]}")
    dlg.deleteLater()

    f.desactiver_module("Mémoires")
    print("\n".join(journal))
    tout = all(not l.startswith("ÉCHEC") for l in journal)
    print("\nRÉSULTAT :", "TOUT OK" if tout else "ÉCHECS")
    return 0 if tout else 1


if __name__ == "__main__":
    raise SystemExit(main())
