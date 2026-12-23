import numpy as np
from scipy import signal

from ..dsp import FIR, IIR, passe_bas
from .base import Demodulateur, excursion_hz, lisser, plafonner, presence_fm


def _discriminateur(y: np.ndarray, precedent: complex) -> tuple[np.ndarray, complex]:
    z = np.concatenate(([precedent], y))
    return np.angle(z[1:] * np.conj(z[:-1])), y[-1]


class NFM(Demodulateur):
    nom = "NFM"
    ordre = 20
    largeur_defaut = 12_500.0
    largeur_min = 5_000.0
    largeur_max = 25_000.0
    excursion = 5_000.0

    def construire(self) -> None:
        self.filtre = FIR(passe_bas(self.fs, self.largeur / 2, 255))
        self.passe_bas_audio = IIR(signal.butter(4, 3_500, fs=self.fs, output="sos"))
        self._prec = 0j

    def traiter(self, x: np.ndarray) -> np.ndarray:
        y = self.filtre.traiter(x)
        self._mesurer(y)
        d, self._prec = _discriminateur(y, self._prec)
        nominal = 5.0 if self.largeur >= 20_000 else 2.5
        self.presence = lisser(self.presence, presence_fm(y))
        self.modulation = plafonner({"type": "FM", "valeur": excursion_hz(d, self.fs) / 1000, "nominal": nominal,
                                     "max": nominal * 1.6, "unite": "kHz"}, self.presence)
        audio = d * (self.fs / (2 * np.pi * self.excursion))
        return (self.passe_bas_audio.traiter(audio) * 0.5).astype(np.float32)


class DMR(NFM):
    """Canal DMR de 12,5 kHz : niveau mesuré, haut-parleurs muets (pas de souffle de la FM).
    La voix est décodée et jouée par le module « Voix DMR », activé avec ce mode."""

    nom = "DMR"
    ordre = 25
    largeur_defaut = largeur_min = largeur_max = 12_500.0

    def traiter(self, x: np.ndarray) -> np.ndarray:
        self._mesurer(self.filtre.traiter(x))
        self.modulation = None                   # signal numérique : pas de modulation à mesurer
        return np.zeros(len(x), np.float32)


class WFM(Demodulateur):
    """FM large bande mono (radiodiffusion), désaccentuation 50 µs (Europe)."""

    nom = "WFM"
    ordre = 30
    domaine = "intermediaire"
    largeur_defaut = 180_000.0
    largeur_min = 180_000.0
    largeur_max = 180_000.0
    excursion = 75_000.0
    tau = 50e-6

    def construire(self) -> None:
        # le filtre de canal est assuré par l'étage de décimation 1 (~0,42 × fs)
        a = np.exp(-1.0 / (self.fs * self.tau))
        self._desaccent_b = np.array([1 - a])
        self._desaccent_a = np.array([1, -a])
        self._desaccent_zi = np.zeros(1)
        self.passe_bas_audio = IIR(signal.butter(6, 15_000, fs=self.fs, output="sos"))
        self._prec = 0j

    def traiter(self, x: np.ndarray) -> np.ndarray:
        self._mesurer(x)
        d, self._prec = _discriminateur(x, self._prec)
        self.presence = lisser(self.presence, presence_fm(x, 4))
        self.modulation = plafonner({"type": "FM", "valeur": excursion_hz(d, self.fs, 4) / 1000, "nominal": 75.0,
                                     "max": 100.0, "unite": "kHz"}, self.presence)
        audio = d * (self.fs / (2 * np.pi * self.excursion))
        audio, self._desaccent_zi = signal.lfilter(self._desaccent_b, self._desaccent_a, audio,
                                                   zi=self._desaccent_zi)
        audio = self.passe_bas_audio.traiter(audio)[:: self.decim_sortie]
        return (audio * 0.7).astype(np.float32)
