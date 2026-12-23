"""Décodeur PSK sur des émissions simulées : les six modes, le bruit, la réception multicanal, le clic et la charge du PC.

    python3 -m tests.test_decodeur_psk      (depuis la racine du projet ; numpy et scipy, sans Qt)
"""

import importlib.util
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("decodeur_psk", RACINE / "modules-a-telecharger" / "decodeur_psk.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

TEXTE = "CQ CQ de F4XYZ F4XYZ, locator JN33 (test 73) pse k "


def psk(texte: str, mode: str, hz: float, taux: int, inverse: bool = False, amplitude: float = 0.12) -> np.ndarray:
    """Texte → audio PSK : préambule d'inversions, Varicode, transitions en cosinus surélevé."""
    bauds, ordre = M.MODES[mode]
    bits = "0" * int(bauds) + "".join(M.VARICODE[ord(c)] + "00" for c in texte) + "0" * 32
    phase, registre, symboles = 1 + 0j, 0, [1 + 0j]
    for b in map(int, bits):
        registre = (registre << 1 | b) & 31
        saut = (1 if b else -1) if ordre == 2 else 1j ** M.QPSK_PHASES[registre]
        phase *= complex(saut).conjugate() if inverse else saut
        symboles.append(phase)
    s, n = np.asarray(symboles), round(taux / bauds)
    rampe = (1 - np.cos(np.pi * np.arange(n) / n)) / 2
    bande = (s[:-1, None] * (1 - rampe) + s[1:, None] * rampe).ravel()
    return amplitude * np.real(bande * np.exp(2j * np.pi * hz * np.arange(len(bande)) / taux))


def recevoir(x: np.ndarray, taux: int = 48_000, clic: tuple | None = None, **reglages):
    r, pas = M.ReceptionPSK(**reglages), taux // 20                # blocs de 50 ms
    for i in range(0, len(x), pas):
        r.traiter(x[i:i + pas].astype(np.float32), taux)
        if clic and i // pas == int(clic[0] * 20):
            r.choisir(clic[1])
    return r


def essai_mode(cas):
    mode, inverse = cas
    alea, bauds = np.random.default_rng(3), M.MODES[mode][0]
    repete = max(2, round(bauds / 31.25))
    x = np.concatenate((np.zeros(5000), psk(TEXTE * repete, mode, 1437.0, 48_000, inverse)))
    x += alea.normal(0, 0.12, len(x))                              # bruit aussi fort que le signal, sur 24 kHz
    t0 = time.process_time()
    r = recevoir(x, mode=mode, inverse=inverse)
    charge = (time.process_time() - t0) / (len(x) / 48_000)
    texte = r.lire_texte()
    ok = TEXTE * (repete - 1) in texte and abs(r.hz - 1437) < max(2, bauds / 50) and len(r.lignes()) == 1
    bruit = recevoir(alea.normal(0, 0.1, 48_000 * 15), mode=mode, inverse=inverse)
    muet = not bruit.lire_texte() and not bruit.lignes()
    return ok and muet and charge < 0.6, (f"{mode}{' en LSB' if inverse else ''} : trouvé à {r.hz:.0f} Hz, {texte[:24]!r}…, "
                                          f"rien sur le bruit : {'oui' if muet else 'NON'}, {100 * charge:.0f} % d'un cœur")


def essai_multi(_):
    stations = {500: "CQ DE F1AAA ", 1200: "PARIS 599 73 ", 1290: "TNX FER QSO ", 2400: "TEST RADIO "}
    sons = [psk(t * 8, "BPSK31", f, 48_000, amplitude=0.05) for f, t in stations.items()]
    x = np.random.default_rng(4).normal(0, 0.05, max(map(len, sons)))
    for s in sons:
        x[:len(s)] += s
    x += 0.2 * np.cos(2 * np.pi * 1900 * np.arange(len(x)) / 48_000)     # porteuse fixe, plus forte : à ignorer
    t0 = time.process_time()
    r = recevoir(x, clic=(12, 2412))
    charge = (time.process_time() - t0) / (len(x) / 48_000)
    lignes, texte = r.lignes(), r.lire_texte()
    ok = len(lignes) == 4 and all(abs(f - g) < 2 and t * 3 in recu for (f, _a, recu), (g, t) in zip(lignes, stations.items()))
    ok = ok and abs(r.hz - 2400) < 2 and "\n[2400 Hz] " in texte and "TEST RADIO TEST RADIO" in texte and not r.auto
    vide = recevoir(np.concatenate((x[:48_000 * 8], np.zeros(48_000 * 14))))
    return ok and not vide.lignes() and charge < 0.6, (f"quatre émissions et une porteuse fixe : {[(round(f), t[-14:]) for f, _a, t in lignes]}, "
                                                       f"clic suivi, lignes retirées après 12 s, {100 * charge:.0f} % d'un cœur")


def essai_clic(mode):
    """Clic à douze instants : rien de perdu ni de répété au raccord entre la ligne et le décodeur principal."""
    motif = "ABCDEFGHIJ KLMNOPQRST UVWXYZ 0123456789 "
    x = np.random.default_rng(8).normal(0, 0.03, 48_000 * 14)
    for f, t in ((700, "CQ DE F1AAA " * 9), (1800, motif * 4)):
        s = psk(t, mode, f, 48_000)[:len(x)]
        x[:len(s)] += s
    bons = 0
    for k in range(12):
        t = recevoir(x, clic=(6 + 0.35 * k, 1800), mode=mode).lire_texte().split("[1800 Hz] ")[-1]
        t = t[t.find("ABC"):]
        bons += len(t) > 30 and t == (motif * 5)[:len(t)]
    return bons == 12, f"{mode}, clic sur une ligne à 12 instants : {bons} textes sans défaut"


def main() -> int:
    cas = [(m, i) for m in M.MODES for i in ((False, True) if m == "QPSK31" else (False,))]
    with ProcessPoolExecutor(4) as p:
        resultats = [*p.map(essai_mode, cas), *p.map(essai_multi, [0]), *p.map(essai_clic, ("BPSK31", "QPSK31"))]
    for ok, detail in resultats:
        print("OK   " if ok else "ÉCHEC", detail)
    return 0 if all(ok for ok, _d in resultats) else 1


if __name__ == "__main__":
    sys.exit(main())
