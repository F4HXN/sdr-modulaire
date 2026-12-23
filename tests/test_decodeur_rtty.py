"""Décodeur RTTY sur des émissions FSK synthétiques (audio 48 kHz, code Baudot ITA2).

Cas : 45,45 Bd / 170 Hz en USB, la même en LSB (mark grave), 50 Bd / 450 Hz (météo DWD) avec chiffres,
émission inversée retrouvée par « Inverser », et un signal bruité (S/B d'environ 10 dB dans 3 kHz).

    python3 -m tests.test_decodeur_rtty      (depuis la racine du projet ; numpy seul, sans Qt)
"""

import importlib.util
import sys
from pathlib import Path

import numpy as np

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("decodeur_rtty", RACINE / "modules-a-telecharger" / "decodeur_rtty.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

TAUX = 48_000
CODES_L = {c: i for i, c in enumerate(M.LETTRES) if c}
CODES_C = {c: i for i, c in enumerate(M.CHIFFRES) if c}


def coder(texte: str) -> list[int]:
    """Texte → codes Baudot, avec les inversions lettres / chiffres."""
    codes, chiffres = [M.LTRS, M.LTRS], False
    for c in texte:
        if c == " ":
            codes.append(4)
            chiffres = False                  # le récepteur revient aux lettres après une espace
            continue
        if c in CODES_L and (not chiffres or c not in CODES_C):
            if chiffres:
                codes.append(M.LTRS)
                chiffres = False
            codes.append(CODES_L[c])
        else:
            if not chiffres:
                codes.append(M.FIGS)
                chiffres = True
            codes.append(CODES_C[c])
    return codes


def fsk(texte: str, bauds: float, shift: float, mark_haut: bool, centre: float = 1500.0,
        bruit: float = 0.0, graine: int = 1) -> np.ndarray:
    """Bits (repos mark, départ space, 5 bits poids faible d'abord, 1,5 bit d'arrêt) → audio à phase continue."""
    bits = [1.0] * 40
    for code in coder(texte):
        bits += [0.0] + [float((code >> i) & 1) for i in range(5)] + [1.0, 1.0]   # 2 bits d'arrêt
    bits += [1.0] * 40
    n_bit = TAUX / bauds
    instants = np.arange(int(len(bits) * n_bit))
    b = np.asarray(bits)[(instants / n_bit).astype(int)]
    signe = 1 if mark_haut else -1
    f = centre + signe * (b - 0.5) * shift
    x = np.sin(2 * np.pi * np.cumsum(f) / TAUX)
    if bruit:
        x += bruit * np.random.default_rng(graine).standard_normal(len(x))
    return x.astype(np.float32)


def decoder(audio: np.ndarray, **reglages) -> str:
    d = M.DecodeurRTTY(**{k: reglages.pop(k) for k in ("bauds", "shift") if k in reglages})
    d.regler(**reglages)
    for i in range(0, len(audio), 4800):                  # blocs de 100 ms, comme le module
        d.traiter(audio[i:i + 4800], TAUX)
    return d.lire_texte()


def main() -> int:
    msg = "CQ CQ DE F4HXN F4HXN K"
    meteo = "ZCZC 12345 EDDH 101250Z 27010KT 9999 FEW030 08/03 Q1021"
    cas = [
        ("45,45 Bd 170 Hz USB", msg, decoder(fsk(msg, 45.45, 170, True), bauds=45.45, shift=170)),
        ("45,45 Bd 170 Hz LSB (mark grave)", msg,
         decoder(fsk(msg, 45.45, 170, False), bauds=45.45, shift=170, mark_haut=False)),
        ("50 Bd 450 Hz, chiffres", meteo, decoder(fsk(meteo, 50, 450, True), bauds=50.0, shift=450)),
        ("émission inversée + Inverser", msg,
         decoder(fsk(msg, 45.45, 170, False), bauds=45.45, shift=170, inverse=True)),
        ("bruité (~10 dB dans 3 kHz)", msg,
         decoder(fsk(msg, 45.45, 170, True, bruit=0.6), bauds=45.45, shift=170)),
    ]
    echecs = 0
    for nom, attendu, recu in cas:
        ok = attendu in recu.replace("\n", "")
        echecs += not ok
        print(f"{'OK ' if ok else 'ÉCHEC'} {nom} : {recu.strip()!r}")
    d = M.DecodeurRTTY()
    d.traiter(fsk(msg, 45.45, 170, True, centre=2125.0), TAUX)
    f = d.chercher()
    ok = f is not None and abs(f - 2125) < 10
    echecs += not ok
    print(f"{'OK ' if ok else 'ÉCHEC'} « Accorder » retrouve le centre 2125 Hz : {f}")

    # contrôle d'alternance : deux porteuses fixes au bon écart ne donnent aucun texte
    t = np.arange(TAUX * 6) / TAUX
    deux = (np.sin(2 * np.pi * 1585 * t) + np.sin(2 * np.pi * 1415 * t)
            + 0.3 * np.random.default_rng(2).standard_normal(len(t))).astype(np.float32)
    recu = decoder(deux, bauds=45.45, shift=170, seuil_db=0.0)
    ok = recu == ""
    echecs += not ok
    print(f"{'OK ' if ok else 'ÉCHEC'} deux porteuses fixes : aucun texte ({recu!r})")

    # réception multicanal : trois émissions à la fois, des porteuses et du bruit
    msgs = {800.0: "CQ CQ DE F4HXN F4HXN K", 1500.0: "RYRYRY DE EA7TG EA7TG K", 2300.0: "QRZ DE DL1ABC DL1ABC K"}
    n = max(len(fsk(m * 3, 45.45, 170, True, centre=c)) for c, m in msgs.items())
    x = np.zeros(n + TAUX, np.float32)
    for c, m in msgs.items():
        y = fsk(m * 3, 45.45, 170, True, centre=c)
        x[TAUX // 2:TAUX // 2 + len(y)] += 0.5 * y
    t = np.arange(len(x)) / TAUX
    x += (0.4 * (np.sin(2 * np.pi * 1915 * t) + np.sin(2 * np.pi * 2085 * t))
          + 0.3 * np.random.default_rng(4).standard_normal(len(x))).astype(np.float32)
    d = M.DecodeurRTTY()
    multi = M.Multicanal(d)
    for i in range(0, len(x), 4800):
        multi.traiter(d.traiter(x[i:i + 4800], TAUX))
    lignes = multi.lignes()
    for c, m in msgs.items():
        texte = " ".join(t for f, _a, t in lignes if abs(f - c) < 20).replace("\n", " ")
        ok = m in texte
        echecs += not ok
        print(f"{'OK ' if ok else 'ÉCHEC'} multicanal {c:.0f} Hz : {texte[-50:]!r}")
    faux = [(round(f), t[-20:]) for f, _a, t in lignes if abs(f - 2000) < 30 and t.strip()]
    ok = len(lignes) == 3 and not faux
    echecs += not ok
    print(f"{'OK ' if ok else 'ÉCHEC'} multicanal : {len(lignes)} lignes {[round(f) for f, _a, _t in lignes]}, "
          f"rien sur les porteuses de 2000 Hz {faux}")

    # neuf émissions espacées de 270 Hz, départs et niveaux différents
    rng = np.random.default_rng(5)
    x = np.zeros(TAUX * 20, np.float32)
    attendus = {}
    for k, c in enumerate(np.arange(450, 3000, 270)[:9]):
        attendus[float(c)] = f"CQ DE F{k}ABC K"
        y = fsk(f"CQ DE F{k}ABC K " * 8, 45.45, 170, True, centre=float(c))
        o = int(rng.uniform(0, 2) * TAUX)
        y = y[:len(x) - o]
        x[o:o + len(y)] += 0.15 * rng.uniform(.5, 1.5) * y
    x += 0.05 * np.random.default_rng(1).standard_normal(len(x)).astype(np.float32)
    d = M.DecodeurRTTY()
    multi = M.Multicanal(d)
    for i in range(0, len(x), 4800):
        multi.traiter(d.traiter(x[i:i + 4800], TAUX))
    lignes = multi.lignes()
    bons = sum(any(abs(f - c) < 20 and m in t for f, _a, t in lignes) for c, m in attendus.items())
    ok = bons == 9 and len(lignes) == 9
    echecs += not ok
    print(f"{'OK ' if ok else 'ÉCHEC'} multicanal, 9 émissions à 270 Hz : {bons}/9 lues, {len(lignes)} lignes")
    return 1 if echecs else 0


if __name__ == "__main__":
    sys.exit(main())
