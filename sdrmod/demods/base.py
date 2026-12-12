"""Classe de base des démodulateurs.

Pour ajouter un mode : créer un fichier dans ce dossier avec une sous-classe
de Demodulateur ayant un attribut `nom`. Il apparaît tout seul dans la liste.
"""

from __future__ import annotations

import numpy as np

from ..dsp import puissance_dbfs

# ------------------------------------------------------------ mesure de la modulation (comme SDR Web)
# Chaque démodulateur renseigne self.modulation = {type, valeur, nominal, max, unite, presence} :
#   FM : excursion crête en kHz (avant désaccentuation) ; nominal ±2,5 / ±5 kHz en NFM, ±75 kHz en WFM
#   AM : taux de modulation crête en % (100 % = nominal, au-delà : surmodulation)
#   BLU, CW : niveau au-dessus du plancher de bruit en dB (pas de porteuse à mesurer)
# Crêtes prises au 99e centile pour ne pas suivre les craquements isolés. Bruit seul : le discriminateur
# FM et l'enveloppe AM donnent une fausse « modulation » énorme ; on estime la présence d'un vrai signal
# (0 = bruit, 1 = signal net) et, sans signal, la valeur est plafonnée à 40 % de l'échelle.
PLAFOND_BRUIT = 0.4


def excursion_hz(d: np.ndarray, fs: float, pas: int = 1) -> float:
    """Excursion crête (Hz) d'une sortie de discriminateur (radians par échantillon)."""
    d = d[::pas]
    if not len(d):
        return 0.0
    m = float(np.mean(d))                        # désaccord : décalage moyen retiré
    a, b = np.percentile(d, (1, 99))
    return max(b - m, m - a) * fs / (2 * np.pi)


def presence_fm(y: np.ndarray, pas: int = 1) -> float:
    """FM : enveloppe constante pour un vrai signal ; pour du bruit (Rayleigh), écart-type/moyenne ≈ 0,52."""
    e = np.abs(y[::pas])
    if not len(e):
        return 0.0
    m = float(np.mean(e))
    cv = float(np.std(e)) / (m or 1.0)
    return max(0.0, min(1.0, (0.42 - cv) / 0.3))


def presence_am(y: np.ndarray, fs: float, largeur: float, n: int = 2048):
    """AM : raie de porteuse au centre du canal, comparée au plancher (médiane) du canal ; None si trop court."""
    if len(y) < n:
        return None
    x = y[-n:] * np.hanning(n)
    db = 20 * np.log10(np.abs(np.fft.fftshift(np.fft.fft(x))) + 1e-12)
    c, bin_hz = n // 2, fs / n
    demi = max(12, min(c - 1, round(largeur / 2 / bin_hz)))
    zone = db[c - demi:c + demi + 1]
    k = np.arange(-demi, demi + 1)
    porteuse = float(np.max(zone[np.abs(k) <= 8]))
    reste = float(np.median(zone[np.abs(k) > 8]))
    return max(0.0, min(1.0, (porteuse - reste - 12) / 12))


def plafonner(mesure: dict, q: float) -> dict:
    if q < 1:
        mesure["valeur"] = min(mesure["valeur"], mesure["max"] * (PLAFOND_BRUIT + (1 - PLAFOND_BRUIT) * q))
    mesure["presence"] = q
    return mesure


def lisser(a, b):
    return b if a is None else 0.7 * a + 0.3 * b


class Demodulateur:
    nom = ""
    ordre = 100                  # position dans la liste des modes
    abstrait = False

    # "audio" : reçoit l'IQ déjà ramené à 48 kHz
    # "intermediaire" : reçoit l'IQ à ~240 kHz et décime lui-même jusqu'à l'audio (WFM)
    domaine = "audio"

    largeur_defaut = 10_000.0
    largeur_min = 1_000.0
    largeur_max = 20_000.0
    pas_largeur = 100.0

    decalage_nco = 0.0           # décalage ajouté à l'oscillateur local (CW : BFO)
    gain_manuel = 1.0            # gain appliqué quand l'AGC est coupée

    def __init__(self) -> None:
        self.largeur = self.largeur_defaut
        self.niveau_dbfs = -150.0
        self.modulation: dict | None = None     # mesure de la modulation (S-mètre, vue Modulation)
        self.presence = None
        self.fs = 0.0
        self.taux_audio = 0
        self.decim_sortie = 1

    def preparer(self, fs_entree: float, taux_audio: int, decim_sortie: int) -> None:
        """fs_entree : taux de ce que recevra traiter() ; decim_sortie : facteur
        restant jusqu'à l'audio (utile seulement pour le domaine intermédiaire)."""
        self.fs = fs_entree
        self.taux_audio = taux_audio
        self.decim_sortie = decim_sortie
        self.construire()

    def regler_largeur(self, largeur: float) -> None:
        self.largeur = float(min(max(largeur, self.largeur_min), self.largeur_max))
        if self.fs:
            self.construire()

    def construire(self) -> None:
        """(Re)calcule les filtres. Appelé après preparer() et à chaque changement de largeur."""

    def bande(self) -> tuple[float, float]:
        """Bande passante affichée, relative à la fréquence du VFO (Hz)."""
        return (-self.largeur / 2, self.largeur / 2)

    def traiter(self, x: np.ndarray) -> np.ndarray:
        raise NotImplementedError

    def _mesurer(self, y: np.ndarray) -> None:
        self.niveau_dbfs = puissance_dbfs(y)
