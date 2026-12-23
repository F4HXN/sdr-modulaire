"""Décodeur Olivia sur des émissions simulées : les sept modes, le signal inaudible, le bruit, la réception multicanal, le clic.

    python3 -m tests.test_decodeur_olivia      (depuis la racine du projet ; numpy et scipy, sans Qt)
"""

import importlib.util
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("decodeur_olivia", RACINE / "modules-a-telecharger" / "decodeur_olivia.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

TEXTE = "CQ CQ de F4XYZ F4XYZ, locator JN33 (test 73) pse k "


def coder(texte: str, mode: str) -> np.ndarray:
    """Texte → symboles (0 à tons − 1, avant code de Gray)."""
    b = M.MODES[mode][0].bit_length() - 1
    codes = [ord(c) for c in texte] + [0] * (-len(texte) % b)
    t = np.arange(64)
    symboles = np.zeros((len(codes) // b, 64), int)
    for i, code in enumerate(codes):
        rang = i % b
        mot = M.WALSH[code % 64] * (-1 if code >= 64 else 1) * M.SIGNES[(t + M.DECALAGE * rang) % 64]
        symboles[i // b] |= (mot < 0) << (rang + t) % b
    return symboles.ravel()


def olivia(texte: str, mode: str, hz: float, taux: int, inverse: bool = False, amplitude: float = 0.1) -> np.ndarray:
    """Audio Olivia (valeur efficace amplitude / √2 environ), tonalités en ordre inverse si inverse (LSB)."""
    symboles = coder(texte, mode)
    tons, ecart = symboles ^ symboles >> 1, M.bauds(mode)
    pas, n = round(taux / ecart), M.MODES[mode][0]
    t = np.arange(2 * pas)
    forme = sum(a * np.cos(2 * np.pi * k * t / len(t)) for k, a in enumerate(M.FORME))
    son, alea, phase, avant = np.zeros((len(tons) + 1) * pas), np.random.default_rng(len(texte)), 0.0, None
    for i, ton in enumerate(tons):
        f = hz + (ton - (n - 1) / 2) * ecart * (-1 if inverse else 1)
        if avant is not None:
            phase += np.pi * (avant + f) * pas / taux + alea.choice((-1, 1)) * np.pi / 2
        son[i * pas:(i + 2) * pas] += forme * np.cos(phase + 2 * np.pi * f * (t - pas) / taux)
        avant = f
    return son * amplitude / np.sqrt(2 * np.mean(son ** 2))


def bruit(amplitude: float, rsb: float, taux: int) -> float:
    """Écart-type du bruit pour un rapport signal sur bruit donné (dB, dans 2 500 Hz)."""
    return amplitude / np.sqrt(2) * 10 ** (-rsb / 20) * np.sqrt(taux / 2 / 2500)


def recevoir(x: np.ndarray, taux: int = 48_000, clic: tuple | None = None, **reglages):
    r, pas = M.ReceptionOlivia(**reglages), taux // 20             # blocs de 50 ms
    for i in range(0, len(x), pas):
        r.traiter(x[i:i + pas].astype(np.float32), taux)
        if clic and i // pas == int(clic[0] * 20):
            r.choisir(clic[1])
    return r


def essai_mode(cas):
    mode, inverse = cas
    alea = np.random.default_rng(3)
    x = np.concatenate((np.zeros(50_000), olivia(TEXTE, mode, 1437.0, 48_000, inverse), np.zeros(48_000 * 6)))
    x += alea.normal(0, bruit(0.1, -8, 48_000), len(x))            # −8 dB : à peine audible
    t0 = time.process_time()
    r = recevoir(x, mode=mode, inverse=inverse)
    charge = (time.process_time() - t0) / (len(x) / 48_000)
    texte = r.lire_texte()
    ok = texte.strip() == TEXTE.strip() and abs(r.hz - 1437) < M.bauds(mode) / 4 and len(r.lignes()) == 1
    b = recevoir(alea.normal(0, 0.1, 48_000 * 60), mode=mode, inverse=inverse)
    muet = not b.lire_texte() and not b.lignes()
    return ok and muet and charge < 0.6, (f"{mode}{' en LSB' if inverse else ''}, −8 dB : trouvé à {r.hz:.0f} Hz, {texte!r}, "
                                          f"une minute de bruit muette : {'oui' if muet else 'NON'}, {100 * charge:.0f} % d'un cœur")


def essai_faible(_):
    x = np.concatenate((np.zeros(50_000), olivia(TEXTE, "8/250", 1500, 48_000), np.zeros(48_000 * 6)))
    x += np.random.default_rng(1).normal(0, bruit(0.1, -11, 48_000), len(x))
    texte = recevoir(x).lire_texte()
    return TEXTE.strip() in texte, f"8/250 à −11 dB, inaudible : {texte!r}"


def essai_multi(_):
    stations = {500: "CQ DE F1AAA ", 1200: "PARIS 599 73 ", 1510: "TNX FER QSO ", 2400: "TEST RADIO "}
    sons = [olivia(t * 6, "8/250", f, 48_000, amplitude=0.05) for f, t in stations.items()]
    x = np.random.default_rng(4).normal(0, 0.05, max(map(len, sons)))
    for s in sons:
        x[:len(s)] += s
    x += 0.1 * np.cos(2 * np.pi * 1900 * np.arange(len(x)) / 48_000)     # porteuse fixe, plus forte : à ignorer
    t0 = time.process_time()
    r = recevoir(x, clic=(20, 2412))
    charge = (time.process_time() - t0) / (len(x) / 48_000)
    lignes, texte = r.lignes(), r.lire_texte()
    ok = len(lignes) == 4 and all(abs(f - g) < 8 and t * 4 in recu for (f, _a, recu), (g, t) in zip(lignes, stations.items()))
    ok = ok and abs(r.hz - 2400) < 8 and "TEST RADIO TEST RADIO" in texte and not r.auto
    vide = recevoir(np.concatenate((x[:48_000 * 12], np.zeros(48_000 * 20))))
    return ok and not vide.lignes() and charge < 0.6, (f"quatre émissions et une porteuse fixe : {[(round(f), t[-14:]) for f, _a, t in lignes]}, "
                                                       f"clic suivi, lignes retirées après 12 s, {100 * charge:.0f} % d'un cœur")


def essai_clic(_):
    """Clic à plusieurs instants : rien de perdu ni de répété au raccord entre la ligne et le décodeur principal."""
    motif = "ABCDEFGHIJ KLMNOPQRST UVWXYZ 0123456789 "
    x = np.random.default_rng(8).normal(0, 0.03, 48_000 * 36)
    for f, t in ((700, "CQ DE F1AAA " * 9), (1800, motif * 3)):
        s = olivia(t, "8/500", f, 48_000)[:len(x)]
        x[:len(s)] += s
    bons = 0
    for k in range(8):
        t = recevoir(x, clic=(12 + 0.35 * k, 1800), mode="8/500").lire_texte().split("[1800 Hz] ")[-1]
        t = t[t.find("ABC"):]
        bons += len(t) > 60 and t == (motif * 5)[:len(t)]
    return bons == 8, f"8/500, clic sur une ligne à 8 instants : {bons} textes sans défaut"


def essai_evanouissement(_):
    """L'émission disparaît 9 s puis revient : la ligne et le texte reprennent sans rien répéter."""
    motif = "ABCDEFGHIJ KLMNOPQRST UVWXYZ 0123456789 abcdefghij klmnopqrst uvwxyz "
    x = olivia(motif, "8/250", 1300, 48_000)
    x[48_000 * 16:48_000 * 25] = 0
    x += np.random.default_rng(9).normal(0, 0.05, len(x))
    r = recevoir(np.concatenate((x, np.random.default_rng(10).normal(0, 0.05, 48_000 * 6))))
    recus = r.lire_texte(), *(t for _f, _a, t in r.lignes())
    ok = len(recus) == 2 and all(len(t.split("[")[0]) > 40 and len(set(t.replace(" ", ""))) == len(t.replace(" ", ""))
                                 and t.startswith("ABCDEFGHIJ") and t.rstrip().endswith("uvwxyz") for t in recus)
    return ok, f"évanouissement de 9 s, rien de répété : {recus}"


def main() -> int:
    # symboles de « CQ » en 4/125, relus par le récepteur Olivia de fldigi le 23/12/2026
    code = "".join(map(str, coder("CQ", "4/125"))) == "1131333130332212211301020021320311030131333212302233003332231210"
    print("OK   " if code else "ÉCHEC", "code d'Olivia identique à celui de fldigi")
    cas = [(m, i) for m in M.MODES for i in (False, True)]
    with ProcessPoolExecutor(4) as p:
        resultats = [*p.map(essai_mode, cas), *(f.result() for f in [p.submit(e, 0) for e in (essai_faible, essai_multi, essai_clic, essai_evanouissement)])]
    for ok, detail in resultats:
        print("OK   " if ok else "ÉCHEC", detail)
    return 0 if code and all(ok for ok, _d in resultats) else 1


if __name__ == "__main__":
    sys.exit(main())
