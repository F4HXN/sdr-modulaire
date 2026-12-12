import numpy as np
from scipy import signal

from ..dsp import FIR, IIR, passe_bas
from .base import Demodulateur, lisser, plafonner, presence_am


class AM(Demodulateur):
    nom = "AM"
    ordre = 10
    largeur_defaut = 8_000.0
    largeur_min = 2_000.0
    largeur_max = 20_000.0
    gain_manuel = 10.0

    def construire(self) -> None:
        self.filtre = FIR(passe_bas(self.fs, self.largeur / 2, 255))
        self.anti_continu = IIR(signal.butter(1, 40, "highpass", fs=self.fs, output="sos"))

    def traiter(self, x: np.ndarray) -> np.ndarray:
        y = self.filtre.traiter(x)
        self._mesurer(y)
        e = np.abs(y)
        porteuse = float(np.mean(e)) if len(e) else 0.0
        if porteuse > 0:
            a, b = np.percentile(e, (1, 99))
            taux = 100 * max(b - porteuse, porteuse - a) / porteuse
        else:
            taux = 0.0
        q = presence_am(y, self.fs, self.largeur)
        if q is not None:
            self.presence = lisser(self.presence, q)
        self.modulation = plafonner({"type": "AM", "valeur": float(taux), "nominal": 100.0, "max": 125.0, "unite": "%"},
                                    self.presence or 0.0)
        return self.anti_continu.traiter(e).astype(np.float32)
