"""Démarrage à froid en WFM et transitions entre son démodulé et IQ."""
import unittest
from unittest.mock import patch

import numpy as np

from sdrmod.bus import Bus
from sdrmod.demods import decouvrir
from sdrmod.moteur import Moteur
from sdrmod.sources.simulation import SourceSimulation


class TestMoteurAudio(unittest.TestCase):
    def setUp(self):
        self.m = Moteur(Bus(), decouvrir())
        self.addCleanup(self.m.arreter)

    def test_audio_et_retour_iq(self):
        m = self.m
        m.source_audio = True
        m._construire_chaine("AM", 6000)
        m.regler_mode("WFM", 180000)
        m.regler_largeur(180000)
        x = np.full(m.n_bloc, 0.25, dtype=np.float32)
        np.testing.assert_array_equal(m.traiter_bloc(x), x)
        self.assertIsNone(m.demod)
        m.source_audio = False
        m._construire_chaine("NFM", 12500)
        m.traiter_bloc(np.zeros(m.n_bloc, dtype=np.complex64))
        self.assertEqual(m.demod.nom, "NFM")

    def test_fermeture_apres_echec(self):
        source = SourceSimulation()
        with patch.object(source, "fermer", wraps=source.fermer) as fermer:
            with self.assertRaisesRegex(RuntimeError, "initialisation"):
                self.m.demarrer(source, "WFM", 180000, lambda _: self.fail_init())
            fermer.assert_called_once()
            self.assertFalse(self.m.actif)

    def fail_init(self):
        raise RuntimeError("initialisation")
