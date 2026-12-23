# SPDX-License-Identifier: MIT
"""Correction PPM pour SDR Modulaire : mesure l'erreur de fréquence de la clé et la corrige.

Intégrée à l'application depuis le 12/12/2026 (ce n'est plus un module à télécharger) : le panneau
Réglages l'affiche en bas, cadre « Erreur de la clé », dans « Mesurer l'erreur de la clé » ; la mesure ne
tourne (abonnée aux IQ) que pendant que ce volet est ouvert (fenetre.py : _basculer_mesure_ppm).

Deux méthodes :
  - Sur la fréquence écoutée : l'écart d'un émetteur dont la fréquence est connue (relais,
    balise, hotspot bien réglé), mesuré en continu sur le signal reçu (fréquence moyenne du
    canal pendant que le signal dépasse le bruit de 10 dB). « Corriger » applique le réglage.
    C'est le plus juste pour la bande écoutée : avec certains tuners (FC0013), l'erreur
    change avec la fréquence.
  - Test 4G : les antennes-relais 4G (bandes 700 et 800 MHz) sont précises à mieux que
    0,1 ppm. Chaque symbole 4G répète sa fin au début (préfixe cyclique) : la rotation de
    phase entre les deux, séparés de 1/15000 s, donne l'écart. Rien n'est décodé. La clé
    passe une seconde sur chaque canal (1,92 MS/s), puis fréquence, mode, taux et gain sont
    rétablis. L'écart est connu à 15 kHz près : juste si le réglage actuel est à moins
    d'environ 9 ppm du bon pour un relais seul ; avec plusieurs relais, le repli est levé (15 kHz
    ne font pas le même nombre de ppm à 768 et à 816 MHz). Même mesure que le Test PPM
    de SDR Web.
"""

from __future__ import annotations

import queue
import threading
import time

import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QGroupBox, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
                               QWidget)

from .dsp import Decimateur, NCO, plan_decimation
from .modules import Module

# ======================================================================= test 4G
FS = 1_920_000                          # 128 échantillons = 1/15000 s
FREQS = (816e6, 783e6, 796e6, 806e6, 768e6)       # centres des canaux 4G (France)
BLOC = FS // 20                         # 50 ms = 100 créneaux de 0,5 ms
DUREE = 1.0                             # s d'écoute par fréquence
ACCORD = 0.6                            # ppm : écart maxi entre deux mesures retenues


def _masque():
    m, p = np.zeros(960), 0
    for k in range(7):                  # 7 symboles par créneau, préfixe de 10 ou 9 éch.
        n = 10 if k == 0 else 9
        m[p:p + n] = 1
        p += n + 128
    return m


_MASQUE = np.conj(np.fft.fft(_masque()))


def mesure_4g(x: np.ndarray) -> tuple[float, float, float]:
    """(écart en Hz, qualité, constance) du signal 4G ; constance ~1 = 4G bien reçue."""
    if len(x) < BLOC + 128:
        return 0.0, 0.0, 0.0
    x = x - x.mean()
    s, a, c, n = 0j, 0.0, 0.0, 0
    for i in range(0, len(x) - BLOC - 128 + 1, BLOC):
        u, v = x[i:i + BLOC], x[i + 128:i + 128 + BLOC]
        r = (v * np.conj(u)).reshape(-1, 960).sum(axis=0).astype(np.complex128)
        r -= r.mean()                   # une porteuse fixe s'ajoute partout : retirée
        t = np.fft.ifft(np.fft.fft(r) * _MASQUE)
        z = t[int(np.argmax(np.abs(t)))]
        e = float(np.mean(np.abs(u) ** 2)) * 6400 + 1e-12
        s, a, c, n = s + z / e, a + abs(z) / e, c + abs(z) / e, n + 1
    if not n:
        return 0.0, 0.0, 0.0
    return float(np.angle(s) * FS / (2 * np.pi * 128)), c / n, abs(s) / a


def bonne(q: float, k: float) -> bool:
    return q > 0.06 and k > 0.9


def groupe(vals: list[float]) -> list[float]:
    """Plus grand groupe de mesures (ppm) qui s'accordent."""
    best: list[float] = []
    for v in vals:
        g = [w for w in vals if abs(w - v) <= ACCORD / 2]
        if len(g) > len(best):
            best = g
    return best


def resoudre(mesures: dict[float, float], ppm: int) -> list[float]:
    """Erreur de la clé (ppm) d'après les écarts 4G {fréquence : écart en Hz}.

    Le préfixe cyclique donne l'écart à 15 kHz près (±7,5 kHz) : au-delà de ~9 ppm d'erreur,
    l'écart lu est replié. Chaque relais propose donc trois valeurs (écart, ±15 kHz) ; comme
    15 kHz ne fait pas le même nombre de ppm à 768 et à 816 MHz, seule la bonne hypothèse met
    les relais d'accord. Groupe gardé : un relais au plus par fréquence, le plus nombreux, puis
    le plus serré, puis le moins replié."""
    cands = [(f, k, ppm - (d + k * 15_000) / f * 1e6) for f, d in mesures.items() for k in (-1, 0, 1)]
    meilleur, cle = [], None
    for _, _, v in cands:
        par_f: dict[float, tuple[int, float]] = {}
        for f, k, w in cands:
            if abs(w - v) <= ACCORD / 2 and (f not in par_f or abs(w - v) < abs(par_f[f][1] - v)):
                par_f[f] = (k, w)
        vals = [w for _, w in par_f.values()]
        c = (len(vals), -(max(vals) - min(vals)), -sum(abs(k) for k, _ in par_f.values()))
        if cle is None or c > cle:
            meilleur, cle = vals, c
    return meilleur


def fmt(x: float, d: int = 2) -> str:
    return f"{x:+.{d}f}".replace(".", ",")


# ======================================================================= module
TAUX = 48_000


class LibelleHaut(QLabel):
    """Texte sur plusieurs lignes qui réserve toujours toute sa hauteur (Qt la sous-estime dans des
    cadres imbriqués, et la dernière ligne était coupée)."""

    def __init__(self, texte: str = "") -> None:
        super().__init__(texte)
        self.setWordWrap(True)

    def _caler(self) -> None:
        self.setMinimumHeight(max(0, self.heightForWidth(self.width())) if self.text() else 0)

    def setText(self, texte: str) -> None:
        if texte != self.text():
            super().setText(texte)
            self._caler()

    def resizeEvent(self, evenement) -> None:
        super().resizeEvent(evenement)
        self._caler()


class CorrectionPPM(Module):
    nom = "Correction PPM"
    description = ("Mesure l'erreur de fréquence de la clé et la corrige : sur un émetteur à la fréquence "
                   "connue (relais, balise, hotspot) ou par le test 4G (antennes-relais 700/800 MHz).")

    def demarrer(self) -> None:
        self.frequence = self.ctx.frequence()
        self.blocs: queue.Queue = queue.Queue(maxsize=32)
        self.verrou = threading.Lock()
        # mesure sur la fréquence écoutée
        self.m = {"somme": 0j, "poids": 0.0, "duree": 0.0, "t": 0.0, "snr": None, "cle": None}
        self.instant_iq = 0.0
        self.perdus = 0
        # test 4G
        self.test: dict | None = None
        self.capture: dict | None = None
        self.resultat_4g: float | None = None
        self.minuterie: QTimer | None = None
        self._actif = True
        self._fil = threading.Thread(target=self._boucle, name="correction-ppm", daemon=True)
        self._fil.start()
        self.abonner("iq", self._sur_iq)
        self.abonner("vfo", self._sur_vfo)

    def arreter(self) -> None:
        self._actif = False
        if self.minuterie is not None:      # le widget est détruit plus tard : plus rien après l'arrêt
            self.minuterie.stop()
        if self.test is not None:
            self._restaurer()
        try:
            self.blocs.put_nowait(None)
        except queue.Full:
            pass
        self._fil.join(1.0)                 # calcul en cours terminé avant de libérer le module

    # ------------------------------------------------------------- fils
    def _sur_vfo(self, f: float, _mode: str) -> None:
        self.frequence = f

    def _sur_iq(self, iq: np.ndarray, centre: float, taux: int) -> None:
        self.instant_iq = time.monotonic()
        cap = self.capture
        if cap is not None:                 # test 4G : on garde les IQ du canal
            if taux == FS and abs(cap["f"] - centre) + 0.6e6 < taux / 2 and cap["centre"] in (None, centre):
                cap["centre"] = centre
                if cap["saute"] > 0:
                    cap["saute"] -= len(iq)
                elif cap["n"] < DUREE * FS:
                    cap["buf"].append(iq.copy())
                    cap["n"] += len(iq)
            return
        try:
            self.blocs.put_nowait((iq, centre, taux))
        except queue.Full:
            self.perdus += 1

    def _boucle(self) -> None:
        """Écart de la fréquence écoutée : fréquence moyenne du canal (±7 kHz), sur les blocs où le
        signal dépasse de 10 dB le bruit mesuré à côté du canal (25 à 90 kHz du VFO)."""
        bande = None
        while self._actif:
            try:
                tache = self.blocs.get(timeout=0.5)
            except queue.Empty:
                continue
            if tache is None:
                break
            iq, centre, taux = tache
            f = self.frequence
            if abs(f - centre) + 8_000 >= 0.42 * taux:
                bande = None
                continue
            if bande is None or bande[:2] != (centre, taux):
                d1, d2 = plan_decimation(taux, TAUX)
                inter = taux / d1
                nco = NCO(taux)
                dec1, dec2 = Decimateur(d1, taux, 0.42 * inter), Decimateur(d2, inter, 7_000)
                prec = 0j
            cle = (round(f), self.ctx_ppm)
            m = self.m
            with self.verrou:
                if m["cle"] != cle:             # autre fréquence ou autre ppm : on recommence
                    m.update(somme=0j, poids=0.0, duree=0.0, snr=None, cle=cle)
            nco.freq = f - centre
            bande = (centre, taux, f)
            y = dec1.traiter(nco.melanger(iq))
            z = dec2.traiter(y)
            if len(y) < 1024 or not len(z):
                continue
            n = 1024
            k = len(y) // n * n
            psd = np.mean(np.abs(np.fft.fft(y[:k].reshape(-1, n) * np.hanning(n), axis=1)) ** 2, axis=0)
            fr = np.abs(np.fft.fftfreq(n, 1 / inter))
            canal = float(np.mean(psd[fr < 6_000]))
            loin = psd[(fr > 25_000) & (fr < min(90_000, 0.42 * inter))]
            bruit = float(np.median(loin)) if len(loin) else canal
            snr = 10 * np.log10(canal / max(bruit, 1e-30))
            zz = np.concatenate(([prec], z))
            prec = z[-1]
            p = float(np.mean(np.abs(z) ** 2)) + 1e-30
            with self.verrou:
                m["snr"] = snr
                if snr > 10:
                    r = np.sum(zz[1:] * np.conj(zz[:-1])) / p
                    m["somme"] = m["somme"] * 0.97 + r
                    m["poids"] = m["poids"] * 0.97 + len(z)
                    m["duree"] += len(z) / TAUX
                    m["t"] = time.monotonic()

    ctx_ppm = 0                             # copie lue par le fil (mise à jour par l'interface)

    def ecart(self) -> tuple[float, float] | None:
        """(écart en Hz, secondes de signal) de la fréquence écoutée, ou None."""
        with self.verrou:
            m = dict(self.m)
        if m["duree"] < 1.0 or abs(m["somme"]) == 0:
            return None
        return float(np.angle(m["somme"]) * TAUX / (2 * np.pi)), m["duree"]

    # ------------------------------------------------------------- interface
    def creer_widget(self) -> QWidget:
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        self.l_ppm = QLabel()
        self.l_ppm.setStyleSheet("font-weight: bold")
        lay.addWidget(self.l_ppm)

        g1 = QGroupBox("Sur la fréquence écoutée")
        l1 = QVBoxLayout(g1)
        aide = LibelleHaut("Accordez sur un émetteur dont la fréquence est connue (relais, balise, hotspot "
                           "bien réglé) : l'écart se mesure pendant qu'il émet.")
        aide.setStyleSheet("color: gray")
        l1.addWidget(aide)
        h1 = QHBoxLayout()
        self.l_ecart = LibelleHaut("—")
        h1.addWidget(self.l_ecart, 1)
        self.b_corr = QPushButton("Corriger")
        self.b_corr.clicked.connect(self._corriger)
        h1.addWidget(self.b_corr)
        l1.addLayout(h1)
        lay.addWidget(g1)

        g2 = QGroupBox("Test 4G (antennes-relais 700 / 800 MHz)")
        l2 = QVBoxLayout(g2)
        h2 = QHBoxLayout()
        self.b_test = QPushButton("Lancer le test")
        self.b_test.setToolTip("La clé passe ~1 s sur chaque canal 4G (1,92 MS/s), puis fréquence, mode, "
                               "taux et gain sont rétablis")
        self.b_test.clicked.connect(self._lancer_ou_arreter)
        h2.addWidget(self.b_test)
        self.b_app = QPushButton("Appliquer")
        self.b_app.setEnabled(False)
        self.b_app.clicked.connect(self._appliquer_4g)
        h2.addWidget(self.b_app)
        h2.addStretch(1)
        l2.addLayout(h2)
        self.l_test = LibelleHaut()
        l2.addWidget(self.l_test)
        lay.addWidget(g2)

        self.minuterie = QTimer(w)
        self.minuterie.timeout.connect(self._tic)
        self.minuterie.start(200)
        self._tic()
        return w

    def _ppm(self) -> int:
        try:
            return int(self.ctx.ppm())
        except AttributeError:              # application plus ancienne
            return int(self.ctx._fenetre.reglages.ppm)

    def _regler_ppm(self, v: int) -> None:
        try:
            self.ctx.regler_ppm(v)
        except AttributeError:
            self.ctx._fenetre.panneau.ppm.setValue(int(v))

    def _conseil(self) -> tuple[float, float, int] | None:
        e = self.ecart()
        if e is None or self.frequence <= 0:
            return None
        hz, duree = e
        return hz, duree, int(round(self._ppm() - hz / self.frequence * 1e6))

    def _tic(self) -> None:
        ppm = self._ppm()
        self.ctx_ppm = ppm
        self.l_ppm.setText(f"Correction actuelle de la clé : {ppm:+d} ppm")
        if self.test is not None:
            self._etape_test()
            self.l_ecart.setText("— (test 4G en cours)")
            self.b_corr.setEnabled(False)
            return
        if time.monotonic() - self.instant_iq > 1.5:
            self.l_ecart.setText("Pas d'échantillons : récepteur arrêté, ou source sans IQ (son du PC, son réseau).")
            self.b_corr.setEnabled(False)
            self.b_corr.setText("Corriger")
            return
        c = self._conseil()
        if c is None:
            self.l_ecart.setText("En attente d'un signal (10 dB au-dessus du bruit, 1 s au moins)…")
            self.b_corr.setEnabled(False)
            self.b_corr.setText("Corriger")
            return
        hz, duree, cible = c
        age = time.monotonic() - self.m["t"]
        quand = "" if age < 3 else f", il y a {age:.0f} s"
        self.l_ecart.setText(f"Écart : {hz:+.0f} Hz ({fmt(hz / self.frequence * 1e6)} ppm), "
                             f"sur {duree:.0f} s de signal{quand}")
        ok = cible == ppm
        self.b_corr.setEnabled(not ok)
        self.b_corr.setText("PPM bon" if ok else f"Corriger : {cible:+d}")

    def _corriger(self) -> None:
        c = self._conseil()
        if c is not None:
            self._regler_ppm(c[2])

    # ------------------------------------------------------------- test 4G
    def _lancer_ou_arreter(self) -> None:
        if self.test is not None:
            self._restaurer("Test arrêté.")
            return
        if time.monotonic() - self.instant_iq > 1.5:
            self.l_test.setText("Démarrez d'abord le récepteur sur une clé SDR.")
            return
        c = self.ctx
        gain = c.gain() if hasattr(c, "gain") else c._fenetre.reglages.gain    # application plus ancienne
        self.test = {"f": c.frequence(), "mode": c.mode(), "taux": c.taux(), "gain": gain,
                     "ppm": self._ppm(), "res": {}, "lignes": [],
                     "passe": 0, "i": -1, "debut": 0.0, "calcul": None}
        self.resultat_4g = None
        self.b_app.setEnabled(False)
        self.b_test.setText("Arrêter le test")
        if c.taux() != FS:
            c.regler_taux(FS)
        self._suivante()

    def _suivante(self) -> None:
        t = self.test
        while True:
            t["i"] += 1
            if t["i"] >= len(FREQS):
                if len(resoudre(t["res"], t["ppm"])) >= 3 or t["passe"] >= 1:
                    self._finir()
                    return
                t["passe"], t["i"] = 1, -1
                t["lignes"].append("Nouvel essai en gain automatique…")
                self.ctx.regler_gain(None)
                continue
            if FREQS[t["i"]] not in t["res"]:
                break
        f = FREQS[t["i"]]
        self.capture = {"f": f, "centre": None, "saute": int(0.3 * FS), "buf": [], "n": 0}
        t["debut"] = time.monotonic()
        self.ctx.regler_frequence(f)
        self._afficher_test(f"{f / 1e6:.0f} MHz : écoute…")

    def _etape_test(self) -> None:
        t, cap = self.test, self.capture
        if t["calcul"] is not None:         # mesure en cours dans un fil
            if t["calcul"].is_alive():
                return
            t["calcul"] = None
            self._suivante()
            return
        if cap is None:
            return
        f = cap["f"]
        if cap["n"] >= DUREE * FS:
            x = np.concatenate(cap["buf"])
            self.capture = None
            off = f - cap["centre"]
            th = threading.Thread(target=self._mesurer, args=(x, off, f, t["ppm"]), daemon=True)
            t["calcul"] = th
            th.start()
        elif time.monotonic() - t["debut"] > (12 if t["i"] == 0 and t["passe"] == 0 else 6):
            self.capture = None
            t["lignes"].append(f"{f / 1e6:.0f} MHz : pas d'échantillons à 1,92 MS/s (clé hors de la bande ?)")
            self._suivante()

    def _mesurer(self, x: np.ndarray, off: float, f: float, ppm: int) -> None:
        n = np.arange(len(x))
        x = x * np.exp(-2j * np.pi * off / FS * n).astype(np.complex64)
        d, q, k = mesure_4g(x)
        t = self.test
        if t is None:
            return
        if bonne(q, k):
            t["res"][f] = d
            t["lignes"].append(f"{f / 1e6:.0f} MHz : 4G reçue, écart {d:+.0f} Hz")
        else:
            t["lignes"].append(f"{f / 1e6:.0f} MHz : pas de 4G assez forte")

    def _afficher_test(self, en_cours: str = "") -> None:
        t = self.test
        lignes = list(t["lignes"]) if t else []
        self.l_test.setText("\n".join(lignes[-6:] + ([en_cours] if en_cours else [])))
        self._montrer_test()

    def _montrer_test(self) -> None:
        """Fait défiler le panneau jusqu'à la dernière ligne du test, une fois la place refaite."""
        w = self.l_test

        def defiler():
            p = w.parentWidget()
            while p is not None and not isinstance(p, QScrollArea):
                p = p.parentWidget()
            if p is not None and w.isVisible():
                p.ensureVisible(0, w.mapTo(p.widget(), w.rect().bottomLeft()).y(), 0, 40)
        QTimer.singleShot(80, w, defiler)

    def _finir(self) -> None:
        t = self.test
        g = resoudre(t["res"], t["ppm"])
        lignes = list(t["lignes"])
        if len(g) >= 2:
            v = float(np.median(g))
            self.resultat_4g = v
            lignes.append(f"Erreur de la clé : {fmt(v)} ppm ({len(g)} relais d'accord sur "
                          f"{len(t['res'])} reçus) ; réglage conseillé : {round(v):+d}")
            self.b_app.setEnabled(round(v) != t["ppm"])
            self.b_app.setText(f"Appliquer {round(v):+d}" if round(v) != t["ppm"] else "PPM bon")
        elif t["res"]:
            lignes.append("Mesures en désaccord : test à refaire (antenne, gain).")
        else:
            lignes.append("Aucune 4G reçue assez fort : antenne, gain, ou clé qui ne couvre pas 700–800 MHz.")
        self._restaurer()
        self.l_test.setText("\n".join(lignes[-8:]))
        self._montrer_test()

    def _restaurer(self, message: str = "") -> None:
        t, self.test, self.capture = self.test, None, None
        if t is None:
            return
        c = self.ctx
        if c.taux() != t["taux"]:
            c.regler_taux(t["taux"])
        c.regler_gain(t["gain"])
        c.regler_mode(t["mode"])
        c.regler_frequence(t["f"])
        if self._actif:
            self.b_test.setText("Lancer le test")
            if message:
                self.l_test.setText(message)

    def _appliquer_4g(self) -> None:
        if self.resultat_4g is not None:
            self._regler_ppm(round(self.resultat_4g))
            self.b_app.setEnabled(False)
            self.b_app.setText("PPM bon")
