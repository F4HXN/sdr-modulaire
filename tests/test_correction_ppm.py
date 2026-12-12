"""Module Correction PPM sur signaux synthétiques.

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_correction_ppm

1. Fréquence écoutée : émetteur NFM (voix simulée) décalé de +2 340 Hz, bruit autour ; le module doit
   mesurer l'écart et conseiller le bon réglage.
2. Test 4G complet, piloté comme dans l'application (taux passé à 1,92 MS/s, cinq canaux, puis
   fréquence, mode, taux et gain rétablis) : OFDM 4G simulé (préfixe cyclique, 15 kHz) avec une clé à
   -10,3 ppm, réglage actuel -5 (écart direct) puis 0 (écart replié au-delà de ±7,5 kHz).
"""

import importlib.util
import os
import sys
import time
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
spec = importlib.util.spec_from_file_location("correction_ppm", RACINE / "modules-a-telecharger" / "correction_ppm.py")
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)

alea = np.random.default_rng(1)


class Ctx:
    """Récepteur simulé : VFO, taux, gain, ppm ; la clé est recentrée 10 % du taux sous le VFO."""

    def __init__(self, f, taux):
        from sdrmod.bus import Bus
        self.bus = Bus()
        self.f, self.t, self.g, self.p, self.m = f, taux, 20.0, -5, "NFM"
        self.journal = []

    def frequence(self): return self.f
    def mode(self): return self.m
    def taux(self): return self.t
    def gain(self): return self.g
    def ppm(self): return self.p
    def regler_ppm(self, v): self.p = int(v)
    def regler_gain(self, g): self.g = g
    def regler_mode(self, m): self.m = m
    def regler_taux(self, t): self.t = t; self.journal.append(("taux", t))
    def regler_frequence(self, f): self.f = f; self.journal.append(("f", f))
    def centre(self): return self.f - self.t * 0.1


def ofdm(n, decalage):
    """Signal 4G simulé à 1,92 MS/s : symboles de 128 + préfixe (10 puis 6 × 9), 72 sous-porteuses."""
    out = []
    while sum(len(o) for o in out) < n:
        for k in range(7):
            X = np.zeros(128, complex)
            idx = np.r_[1:37, 128 - 36:128]
            X[idx] = (alea.choice([-1, 1], 72) + 1j * alea.choice([-1, 1], 72)) / np.sqrt(2)
            s = np.fft.ifft(X) * 128 / np.sqrt(72)
            cp = 10 if k == 0 else 9
            out.append(np.concatenate((s[-cp:], s)))
    x = np.concatenate(out)[:n]
    return x * np.exp(2j * np.pi * decalage * np.arange(n) / C.FS)


def essai_ecart():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    vfo, taux = 439_150_000, 960_000
    ctx = Ctx(vfo, taux)
    mod = C.CorrectionPPM(ctx)
    mod.demarrer()
    w = mod.creer_widget()
    centre = ctx.centre()
    t0 = 0
    for _ in range(80):                      # 4 s par blocs de 50 ms
        n = taux // 20
        t = (t0 + np.arange(n)) / taux
        t0 += n
        phase = 2 * np.pi * (vfo + 2_340 - centre) * t + 2.5 * np.sin(2 * np.pi * 700 * t)
        x = 0.3 * np.exp(1j * phase) + 0.01 * (alea.normal(size=n) + 1j * alea.normal(size=n))
        ctx.bus.publier("iq", x.astype(np.complex64), centre, taux)
        time.sleep(0.005)
    while not mod.blocs.empty():
        time.sleep(0.02)
    time.sleep(0.1)
    mod._tic()
    hz, duree = mod.ecart()
    texte, bouton = mod.l_ecart.text(), mod.b_corr.text()
    mod._corriger()
    mod.arreter()
    w.deleteLater()
    app.processEvents()
    print(f"--- écart : {texte} | {bouton} | ppm après Corriger : {ctx.p}")
    attendu = round(-5 - 2_340 / vfo * 1e6)
    return [("OK" if abs(hz - 2_340) < 30 else "ÉCHEC") + f"  écart mesuré {hz:+.0f} Hz (attendu +2 340)",
            ("OK" if ctx.p == attendu else "ÉCHEC") + f"  Corriger : {ctx.p:+d} ppm (attendu {attendu:+d})"]


def essai_4g(ppm_regle, erreur=-10.3):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    ctx = Ctx(439_150_000, 960_000)
    ctx.p = ppm_regle
    mod = C.CorrectionPPM(ctx)
    mod.demarrer()
    w = mod.creer_widget()
    for _ in range(3):                       # récepteur en marche
        ctx.bus.publier("iq", (0.005 * alea.normal(size=48_000)).astype(np.complex64), ctx.centre(), ctx.t)
    mod._tic()
    mod._lancer_ou_arreter()
    debut = time.monotonic()
    while mod.test is not None and time.monotonic() - debut < 120:
        f, taux = ctx.f, ctx.t
        n = taux // 20
        centre = ctx.centre()
        if f in C.FREQS and taux == C.FS:
            d = (ppm_regle - erreur) * f * 1e-6          # écart vu par la clé
            x = ofdm(n, f - centre + d) * 0.2
        else:
            x = np.zeros(n, complex)
        x = x + 0.005 * (alea.normal(size=n) + 1j * alea.normal(size=n))
        ctx.bus.publier("iq", x.astype(np.complex64), centre, taux)
        mod._tic()
        app.processEvents()
    texte = mod.l_test.text()
    v = mod.resultat_4g
    mod._appliquer_4g()
    retabli = (ctx.f, ctx.t, ctx.g, ctx.m) == (439_150_000, 960_000, 20.0, "NFM")
    mod.arreter()
    w.deleteLater()
    print(f"--- test 4G, réglage {ppm_regle:+d} :\n    " + texte.replace("\n", "\n    "))
    return [("OK" if v is not None and abs(v - erreur) < 0.3 else "ÉCHEC")
            + f"  test 4G depuis {ppm_regle:+d} ppm : {v if v is None else round(v, 2)} (attendu {erreur})",
            ("OK" if retabli else "ÉCHEC") + "  fréquence, taux, gain et mode rétablis",
            ("OK" if ctx.p == round(erreur) else "ÉCHEC") + f"  Appliquer : {ctx.p:+d} ppm"]


def main() -> int:
    res = essai_ecart() + essai_4g(-5) + essai_4g(0)
    print("\n".join(res))
    return 0 if all(r.startswith("OK") for r in res) else 1


if __name__ == "__main__":
    sys.exit(main())
