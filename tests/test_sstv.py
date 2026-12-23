"""Vérifie le décodeur SSTV (modules-a-telecharger/sstv.py) sur des signaux synthétiques.

Chaque mode est généré avec son en-tête VIS et un écart d'horloge de 80 ppm (comme une clé
non corrigée), à deux niveaux de bruit : à 30 dB l'image doit être fidèle (couleurs, calage),
à 10 dB encore lisible. Écart moyen par pixel, sur 255.

Lancer : python3 -m tests.test_sstv  (depuis la racine du projet)
         python3 -m tests.test_sstv "Martin M1" PD120   (seulement ces modes)
         python3 -m tests.test_sstv decalage en_route bruit filtre   (cas particuliers)
"""

import importlib.util
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

CHEMIN = Path(__file__).resolve().parent.parent / "modules-a-telecharger" / "sstv.py"
spec = importlib.util.spec_from_file_location("sstv", CHEMIN)
sstv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sstv)

TAUX = 48_000


# Modes décrits à part de ceux du décodeur : une erreur de table se verrait
@dataclass
class Mode:
    nom: str
    vis: int
    largeur: int
    hauteur: int
    ligne: float                  # durée d'une ligne transmise (ms)
    synchro: float                # durée du top de synchro (ms)
    pos_synchro: float            # début du top dans la ligne (ms)
    couleur: str                  # "RVB", "R36", "R72" ou "PD"
    balayages: list = field(default_factory=list)   # (canal, début ms, durée ms, pixels)
    debut: float = 0.0            # avance de la première ligne après le VIS (ms)
    palier: float = 1.5           # palier à 1 500 Hz juste après le top (ms)

    @property
    def lignes(self) -> int:      # lignes transmises (une ligne PD porte deux lignes d'image)
        return self.hauteur // 2 if self.couleur == "PD" else self.hauteur


def _martin(nom, vis, b):
    s, p = 4.862, 0.572
    g = s + p
    return Mode(nom, vis, 320, 256, g + 3 * (b + p), s, 0.0, "RVB",
                [("V", g, b, 320), ("B", g + b + p, b, 320), ("R", g + 2 * (b + p), b, 320)], palier=p)


def _scottie(nom, vis, b):
    p, s = 1.5, 9.0
    return Mode(nom, vis, 320, 256, 3 * b + 3 * p + s, s, p + 2 * b + p, "RVB",
                [("V", p, b, 320), ("B", 2 * p + b, b, 320), ("R", 3 * p + 2 * b + s, b, 320)], debut=s)


def _pd(nom, vis, largeur, hauteur, pixel):
    b, d = largeur * pixel, 20.0 + 2.08
    return Mode(nom, vis, largeur, hauteur, d + 4 * b, 20.0, 0.0, "PD",
                [("Y1", d, b, largeur), ("Cr", d + b, b, largeur), ("Cb", d + 2 * b, b, largeur),
                 ("Y2", d + 3 * b, b, largeur)], palier=2.08)


MODES = {m.vis: m for m in [
    _martin("Martin M1", 44, 146.432),
    _martin("Martin M2", 40, 73.216),
    _scottie("Scottie S1", 60, 138.24),
    _scottie("Scottie S2", 56, 88.064),
    _scottie("Scottie DX", 76, 345.6),
    Mode("Robot 36", 8, 320, 240, 150.0, 9.0, 0.0, "R36",
         [("Y", 12.0, 88.0, 320), ("sep", 100.0, 4.5, 1), ("C", 106.0, 44.0, 160)], palier=3.0),
    Mode("Robot 72", 12, 320, 240, 300.0, 9.0, 0.0, "R72",
         [("Y", 12.0, 138.0, 320), ("Cr", 156.0, 69.0, 160), ("Cb", 231.0, 69.0, 160)], palier=3.0),
    _pd("PD50", 93, 320, 256, 0.286),
    _pd("PD90", 99, 320, 256, 0.532),
    _pd("PD120", 95, 640, 496, 0.19),
    _pd("PD160", 98, 512, 400, 0.382),
    _pd("PD180", 96, 640, 496, 0.286),
    _pd("PD240", 97, 640, 496, 0.382),
    _pd("PD290", 94, 800, 616, 0.286),
]}
EMIS = {m.nom: m for m in MODES.values()}

RAPIDES = ["Martin M1", "Martin M2", "Scottie S1", "Scottie S2", "Robot 36", "Robot 72", "PD50", "PD90", "PD120"]


def image_essai(l, h):
    """Barres de couleur en haut, dégradés en bas : les erreurs de couleur et de calage se voient."""
    img = np.zeros((h, l, 3), np.uint8)
    barres = [(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0), (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0)]
    for i, c in enumerate(barres):
        img[: h // 2, i * l // 8:(i + 1) * l // 8] = c
    x = np.linspace(0, 255, l)
    img[h // 2:, :, 0] = x
    img[h // 2:, :, 1] = np.linspace(0, 255, h - h // 2)[:, None]
    img[h // 2:, :, 2] = 255 - x
    return img


def ycbcr(rgb):
    r, g, b = (rgb[..., i].astype(float) for i in range(3))
    y = 0.299 * r + 0.587 * g + 0.114 * b
    return y, 128 + (b - y) / 1.772, 128 + (r - y) / 1.402


def vers_hz(v):
    return 1500 + np.asarray(v, float) / 255 * 800


def sous_ech(c, n):
    return np.interp(np.linspace(0, len(c) - 1, n), np.arange(len(c)), c)


def segments(mode, img):
    """Liste (fréquence, durée ms) du signal complet : silence, VIS, lignes."""
    seg = [(0, 400), (1900, 300), (1200, 10), (1900, 300), (1200, 30)]
    bits = [(mode.vis >> k) & 1 for k in range(7)]
    bits.append(sum(bits) % 2)
    seg += [(1100 if b else 1300, 30) for b in bits] + [(1200, 30)]
    if mode.debut:
        seg.append((1200, mode.debut))
    y, cb, cr = ycbcr(img)
    for l in range(mode.lignes):
        evts = [(mode.pos_synchro, [(1200, mode.synchro)])]
        for nom, d, duree, px in mode.balayages:
            if nom == "sep":
                evts.append((d, [(2300 if l % 2 else 1500, duree)]))
                continue
            if mode.couleur == "RVB":
                v = img[l, :, {"R": 0, "V": 1, "B": 2}[nom]]
            elif mode.couleur == "PD":
                v = {"Y1": y[2 * l], "Y2": y[2 * l + 1], "Cb": (cb[2 * l] + cb[2 * l + 1]) / 2,
                     "Cr": (cr[2 * l] + cr[2 * l + 1]) / 2}[nom]
            elif nom == "Y":
                v = y[l]
            else:                                    # Robot : chrominance sur 160 px
                c = {"Cb": cb, "Cr": cr, "C": cb if l % 2 else cr}[nom][l]
                v = sous_ech(c, px)
            evts.append((d, [(f, duree / px) for f in vers_hz(v)]))
        t = 0.0
        for d, s in sorted(evts, key=lambda e: e[0]):
            if d > t + 1e-9:
                seg.append((1500, d - t))            # palier (noir)
            seg += s
            t = d + sum(x[1] for x in s)
        if mode.ligne > t + 1e-9:
            seg.append((1500, mode.ligne - t))
    seg.append((0, 500))
    return seg


def synthese(mode, img, ppm=80.0, snr_db=10.0, graine=1):
    f = np.array([s[0] for s in segments(mode, img)], float)
    d = np.array([s[1] for s in segments(mode, img)], float) / 1000
    bornes = np.concatenate([[0], np.cumsum(d)])
    taux = TAUX * (1 + ppm * 1e-6)                  # horloge de l'émetteur décalée
    t = np.arange(int(bornes[-1] * taux)) / taux
    fi = f[np.searchsorted(bornes, t, side="right") - 1]
    x = 0.5 * np.sin(np.cumsum(2 * np.pi * fi / taux)) * (fi > 0)
    rng = np.random.default_rng(graine)
    x += rng.normal(0, 0.5 / np.sqrt(2) / 10 ** (snr_db / 20), len(x))
    return x.astype(np.float32)


def essayer(nom, snr_db, seuil):
    mode = EMIS[nom]
    img = image_essai(mode.largeur, mode.hauteur)
    audio = synthese(mode, img, snr_db=snr_db)
    d = sstv.DecodeurSSTV(TAUX)
    t0 = time.perf_counter()
    for i in range(0, len(audio), 2400):            # blocs de 50 ms, comme le moteur
        d.traiter(audio[i:i + 2400])
    duree = time.perf_counter() - t0
    if not d.finished:
        return False, f"aucune image ({d.status()})"
    m, recue = d.finished[-1]
    mode_recu, partielle = m.name, len(recue) < mode.hauteur
    if partielle:
        return False, f"image incomplète ({len(recue)} lignes)"
    marge = 2                                         # bords : transitions de couleur
    ecart = np.abs(recue.astype(int) - img.astype(int))[marge:-marge, marge:-marge].mean()
    ok = mode_recu == nom and not partielle and ecart < seuil
    vitesse = len(audio) / TAUX / duree
    return ok, f"{snr_db:2.0f} dB : écart {ecart:5.1f} (< {seuil}), {vitesse:3.0f}× le temps réel"


def recevoir(audio, avant=None):
    d = sstv.DecodeurSSTV(TAUX)
    if avant:
        avant(d)
    for i in range(0, len(audio), 2400):
        d.traiter(audio[i:i + 2400])
    return d


def decaler(audio, hz):
    """Récepteur BLU mal réglé : tout le son glisse de `hz`."""
    from scipy.signal import hilbert
    return np.real(hilbert(audio) * np.exp(2j * np.pi * hz * np.arange(len(audio)) / TAUX)).astype(np.float32)


def cas_decalage():
    mode = EMIS["Martin M2"]
    img = image_essai(mode.largeur, mode.hauteur)
    for hz in (-300, 300):
        d = recevoir(decaler(synthese(mode, img, snr_db=20), hz))
        bon = bool(d.finished) and d.finished[-1][1].shape == img.shape
        ecart = np.abs(d.finished[-1][1].astype(int) - img).mean() if bon else 999
        yield bon and ecart < 10, f"accord faux de {hz:+d} Hz : écart {ecart:.1f}"


def cas_en_route():
    """Écoute commencée au milieu de l'image : reprise toute seule, puis à la main."""
    for nom in ("Scottie S2", "PD90"):
        mode = EMIS[nom]
        img = image_essai(mode.largeur, mode.hauteur)
        audio = synthese(mode, img, snr_db=20)
        audio = np.concatenate([audio[int(0.4 * len(audio)):],    # puis le bruit de fond, l'émetteur s'est tu
                                np.random.default_rng(3).normal(0, 0.05, 14 * TAUX).astype(np.float32)])
        for main in (False, True):
            d = recevoir(audio, (lambda d: d.demarrer(sstv.PAR_NOM[nom])) if main else None)
            m, recue = d.finished[-1] if d.finished else (None, img[:0])
            n = len(recue)
            # les dernières lignes reçues sont celles du bas de l'image (à une ligne transmise près)
            ecart = min((np.abs(recue[:n - 8 - k].astype(int) - img[mode.hauteur - n:][k:n - 8]).mean()
                         for k in range(4)), default=999) if n > 40 else 999
            ecart = min([ecart] + [np.abs(recue[k:n - 8].astype(int) - img[mode.hauteur - n:][:n - 8 - k]).mean()
                                   for k in range(20) if n > 40])
            yield m is not None and m.name == nom and n > 0.5 * mode.hauteur and ecart < 14, \
                f"{nom} prise en route {'à la main' if main else 'toute seule'} : {n} lignes, écart {ecart:.1f}"


def cas_bruit():
    """Bruit seul (blanc, puis aigu comme en FM sans signal) : aucune image inventée."""
    rng = np.random.default_rng(5)
    for nom in ("blanc", "FM"):
        x = rng.normal(0, 0.2, TAUX * 150).astype(np.float32)
        d = recevoir(np.diff(x, prepend=0).astype(np.float32) if nom == "FM" else x)
        yield not d.finished and d.mode is None, f"bruit {nom} 150 s : {len(d.finished)} image"


def cas_filtre():
    mode = EMIS["Martin M2"]
    img = image_essai(mode.largeur, mode.hauteur)
    audio = synthese(mode, img, snr_db=6)
    ecarts = [np.abs(recevoir(audio, lambda d: d.regler_filtre(f)).finished[-1][1].astype(int) - img).mean() for f in (False, True)]
    yield ecarts[1] < 0.8 * ecarts[0], f"filtre de bruit à 6 dB : écart {ecarts[0]:.1f} sans, {ecarts[1]:.1f} avec"


CAS = {"decalage": cas_decalage, "en_route": cas_en_route, "bruit": cas_bruit, "filtre": cas_filtre}


def main() -> int:
    noms = sys.argv[1:] or RAPIDES + list(CAS)
    ok = True
    for nom in noms:
        if nom in CAS:
            for bon, detail in CAS[nom]():
                print(f"{nom:12} {'OK   ' if bon else 'ÉCHEC'} {detail}")
                ok &= bool(bon)
            continue
        for snr_db, seuil in ((30, 6), (10, 18)):
            bon, detail = essayer(nom, snr_db, seuil)
            print(f"{nom:12} {'OK   ' if bon else 'ÉCHEC'} {detail}")
            ok &= bon
    print("\nRÉSULTAT :", "TOUT OK" if ok else "ÉCHECS")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
