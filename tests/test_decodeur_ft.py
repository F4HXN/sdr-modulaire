"""Décodeur FT8 / FT4 / FT2 : tables de bandes, choix du jt9 pour le FT2, lecture des lignes de jt9,
découpage en créneaux UTC (FT2 : 3,75 s) et décodage FT8 de bout en bout (ft8sim + jt9 de WSJT-X).

Le FT2 de bout en bout demande le jt9 de WSJT-X Improved 3.1 : il est essayé seulement si
$SDRMOD_JT9_FT2 le désigne (aucun simulateur FT2 n'existe : on vérifie qu'il tourne sans erreur).

    python3 -m tests.test_decodeur_ft
"""

import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import wave
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory

import numpy as np
from scipy.signal import resample_poly

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("decodeur_ft", RACINE / "modules-a-telecharger" / "decodeur_ft.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

TAUX = 48_000
ECHECS = []


def verifier(condition: bool, texte: str) -> None:
    print(("OK    " if condition else "ÉCHEC ") + texte)
    if not condition:
        ECHECS.append(texte)


def tables() -> None:
    verifier(M.frequence_bande("20 m", "FT2") == 14_084_000, "FT2 sur 20 m : 14,084 MHz")
    verifier(M.frequence_bande("80 m", "FT2") is None, "pas de FT2 sur 80 m en Région 1")
    verifier(M.frequence_bande("40 m", "FT4") == 7_047_500, "FT4 sur 40 m inchangé : 7,0475 MHz")
    verifier(M.mode_de(14_084_100) == "FT2", "VFO sur 14,0841 MHz : mode FT2")
    verifier(M.mode_de(14_080_000) == "FT4", "VFO sur 14,080 MHz : mode FT4")
    verifier(M.mode_de(5_357_000) == "FT8", "60 m, fréquence commune aux trois modes : FT8 d'abord")
    verifier(M.mode_de(7_100_000) == "FT8", "hors fréquence d'appel : FT8")
    verifier(M.MODES["FT2"] == (3.75, "-2"), "FT2 : créneaux de 3,75 s, option -2 de jt9")


def choix_jt9(dossier: Path) -> None:
    avec = dossier / "jt9-avec"
    sans = dossier / "jt9-sans"
    avec.write_bytes(b"\x7fELF ... decft2 ...")
    sans.write_bytes(b"\x7fELF ... decft4 ...")
    for f in (avec, sans):
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    verifier(M.gere_ft2(str(avec)) and not M.gere_ft2(str(sans)), "FT2 reconnu dans le fichier jt9, sans l'exécuter")
    ancien = os.environ.get("SDRMOD_JT9_FT2")
    os.environ["SDRMOD_JT9_FT2"] = str(avec)
    verifier(M.jt9_ft2() == str(avec), "jt9 du FT2 pris dans $SDRMOD_JT9_FT2")
    if ancien is None:
        del os.environ["SDRMOD_JT9_FT2"]
    else:
        os.environ["SDRMOD_JT9_FT2"] = ancien


def lecture_lignes(dossier: Path) -> None:
    """Un faux jt9 répond comme le vrai, avec la marque de chaque mode ; il note ses arguments."""
    faux = dossier / "faux-jt9"
    faux.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "open(sys.argv[0] + '.args', 'w').write(' '.join(sys.argv[1:]))\n"
        "marque = {'-8': '~', '-5': '+', '-2': '*'}[sys.argv[1]]\n"
        "print('143015 -12  0.3 1234 ' + marque + '  CQ F4HXN JN33                         ')\n"
        "print('<DecodeFinished>   0   1        0')\n")
    faux.chmod(faux.stat().st_mode | stat.S_IXUSR)
    silence = np.zeros(int(TAUX * 3.75), dtype=np.float32)
    for mode in M.MODES:
        lignes = M.decoder(str(faux), dossier, silence, TAUX, 1_765_377_015.0, mode)
        verifier(len(lignes) == 1 and lignes[0].endswith("CQ F4HXN JN33") and "1234 Hz" in lignes[0],
                 f"{mode} : ligne de jt9 lue ({lignes[0] if lignes else 'rien'})")
    arguments = Path(str(faux) + ".args").read_text().split()
    verifier(arguments[:2] == ["-2", "-d"] and arguments[arguments.index("-p") + 1] == "3.75",
             "FT2 : jt9 appelé avec -2 et -p 3.75")


def creneaux() -> None:
    """Blocs de 50 ms à 48 kHz : un créneau FT2 complet tous les 3,75 s, calé sur l'UTC."""
    d = M.DecodeurFT.__new__(M.DecodeurFT)
    d.reglage = ("FT2", 14_084_000, "USB", 0)
    d.tampon = d.fin_audio = d.flux = None
    d.dernier_audio = 0
    d.travaux = Queue()
    bloc = TAUX // 20
    debut = 1_765_377_000 * 10**9 + 10**9         # une seconde après une minute ronde
    for i in range(20 * 9):                       # 9 s
        maintenant = debut + (i + 1) * 50_000_000
        d._recevoir(np.zeros(bloc, dtype=np.float32), TAUX, maintenant)
    recus = []
    while not d.travaux.empty():
        recus.append(d.travaux.get())
        d.travaux.task_done()
    verifier(len(recus) == 1, f"un créneau FT2 complet en 9 s à partir de la seconde 1 (3,75–7,5 s) : {len(recus)}")
    if recus:
        _, signal, taux, utc = recus[0]
        verifier(len(signal) == int(TAUX * 3.75), "créneau FT2 de 3,75 s (180 000 échantillons à 48 kHz)")
        verifier(abs(utc / 3.75 - round(utc / 3.75)) < 1e-9, f"créneau calé sur l'UTC ({utc % 60:.2f} s dans la minute)")


def ft8_bout_en_bout(dossier: Path) -> None:
    jt9, ft8sim = shutil.which("jt9"), shutil.which("ft8sim")
    if not (jt9 and ft8sim):
        print("--    ft8sim ou jt9 absent : décodage FT8 de bout en bout non essayé")
        return
    sim = dossier / "sim"
    sim.mkdir()
    subprocess.run([ft8sim, "CQ F4HXN JN33", "1500", "0", "0", "0", "1", "-12"],
                   cwd=sim, capture_output=True, check=True)
    fichier = next(sim.glob("*.wav"))
    with wave.open(str(fichier)) as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
    signal = resample_poly(audio, 4, 1)[: TAUX * 15].astype(np.float32)
    lignes = M.decoder(jt9, dossier, signal, TAUX, 1_765_377_015.0, "FT8")
    verifier(any("CQ F4HXN JN33" in l for l in lignes), f"FT8 à -12 dB décodé ({lignes[0] if lignes else 'rien'})")


def ft2_reel(dossier: Path) -> None:
    jt9 = os.environ.get("SDRMOD_JT9_FT2")
    if not jt9:
        print("--    $SDRMOD_JT9_FT2 non défini : jt9 de WSJT-X Improved non essayé")
        return
    bruit = (np.random.default_rng(1).standard_normal(int(TAUX * 3.75)) * 0.05).astype(np.float32)
    lignes = M.decoder(jt9, dossier, bruit, TAUX, 1_765_377_015.0, "FT2")
    verifier(lignes == [], "jt9 de WSJT-X Improved : créneau FT2 de bruit traité sans erreur ni faux décodage")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="test-ft-") as d:
        dossier = Path(d)
        tables()
        choix_jt9(dossier)
        lecture_lignes(dossier)
        creneaux()
        ft8_bout_en_bout(dossier)
        ft2_reel(dossier)
    print(f"\n{len(ECHECS)} échec(s)")
    sys.exit(1 if ECHECS else 0)
