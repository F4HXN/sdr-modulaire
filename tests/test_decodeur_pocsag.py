"""Décodeur POCSAG sur des émissions synthétiques (FSK 512/1200/2400 bauds).

Vérifie : le code BCH(31,21) (correction de 1 et 2 erreurs), l'aller-retour codage → décodage
des messages texte et numériques, la chaîne complète IQ → FM → bits (trois débits, deux polarités,
décalage de fréquence et erreur d'horloge) et, si multimon-ng est présent, que le signal produit est
bien du POCSAG standard (décodé à l'identique par multimon-ng).

    QT_QPA_PLATFORM=offscreen python3 -m tests.test_decodeur_pocsag
"""

import importlib.util
import random
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("decodeur_pocsag", RACINE / "modules-a-telecharger" / "decodeur_pocsag.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


def fabriquer_iq(msgs, bauds, taux=240_000, shift=4500.0, snr_db=25, inverse=False, ppm=0.0):
    bits = M.coder_flux(msgs, bauds=bauds, preambule=576)
    sps = taux / bauds * (1 + ppm / 1e6)
    n = int(len(bits) * sps)
    idx = np.clip((np.arange(n) / sps).astype(int), 0, len(bits) - 1)
    nrz = np.where(bits[idx] == 0, 1.0, -1.0)
    if inverse:
        nrz = -nrz
    k = int(sps / 4) | 1
    nrz = np.convolve(nrz, np.ones(k) / k, mode="same")       # fronts adoucis
    phase = 2 * np.pi * np.cumsum(nrz * shift) / taux
    iq = np.exp(1j * phase).astype(np.complex64)
    p = np.mean(np.abs(iq) ** 2)
    bruit = 10 ** (-snr_db / 10) * p
    iq += (np.random.randn(n) + 1j * np.random.randn(n)).astype(np.complex64) * np.sqrt(bruit / 2)
    return iq


def decoder(iq, bauds, centre=466_000_000, vfo=466_000_000, taux=240_000):
    m = M.MoteurPOCSAG(vfo, centre, taux, bauds)
    out = []
    for i in range(0, len(iq), 12_000):
        out += m.traiter(iq[i:i + 12_000])
    return {(d["ric"], d["message"]) for d in out}


def test_bch():
    random.seed(1)
    for _ in range(5000):
        mot = M.coder_adresse(random.randrange(1, 1 << 21), random.randrange(4))
        assert M.corriger(mot) == mot
        assert M.corriger(mot ^ (1 << random.randrange(32))) == mot          # 1 erreur
        i, j = random.sample(range(32), 2)
        assert M.corriger(mot ^ (1 << i) ^ (1 << j)) == mot                  # 2 erreurs
    assert M._syndrome(M.SYNC) == 0 and M._parite_paire(M.SYNC)
    assert M._syndrome(M.IDLE) == 0 and M._parite_paire(M.IDLE)
    print("BCH : correction 1 et 2 erreurs OK")


def test_aller_retour():
    msgs = [(1234568, 3, "TEST pocsag"), (987651, 0, "0123456789"), (42, 3, "Hello world")]
    bits = M.coder_flux(msgs)
    tr = M.Trameur()
    for b in bits.tolist():
        tr.bit(int(b))
    tr.fin()
    vus = {(m["ric"], m["message"]) for m in tr.messages}
    for ric, _f, txt in msgs:
        assert (ric, txt) in vus, (ric, txt, vus)
    print("Aller-retour codage/décodage OK")


def test_chaine_complete():
    msgs = [(1234568, 3, "Intervention secteur 4"), (98765, 0, "0123456789"), (555, 3, "Bonjour")]
    attendu = {(r, t) for r, _f, t in msgs}
    for bauds in M.DEBITS:
        for inverse in (False, True):
            got = decoder(fabriquer_iq(msgs, bauds, inverse=inverse), bauds)
            assert attendu <= got, (bauds, inverse, got)
    # auto (trois débits), décalage de fréquence et erreur d'horloge
    got = decoder(fabriquer_iq(msgs, 1200, ppm=80), None, vfo=466_001_500)
    assert attendu <= got, got
    print("Chaîne IQ→messages OK (3 débits, 2 polarités, +1,5 kHz, +80 ppm)")


def test_contre_multimon():
    exe = shutil.which("multimon-ng")
    if not exe:
        print("multimon-ng absent : vérification indépendante sautée")
        return
    fs = 22_050
    for bauds in M.DEBITS:
        bits = M.coder_flux([(1234568, 3, "CECI EST UN TEST"), (98765, 0, "0123456789")], bauds=bauds, preambule=600)
        sps = fs / bauds
        n = int(len(bits) * sps)
        idx = np.clip((np.arange(n) / sps).astype(int), 0, len(bits) - 1)
        audio = np.where(bits[idx] == 0, 1.0, -1.0)
        k = int(sps / 5) | 1
        audio = np.convolve(audio, np.ones(k) / k, mode="same")
        pcm = (audio * 20000).astype("<i2").tobytes()
        r = subprocess.run([exe, "-a", f"POCSAG{bauds}", "-t", "raw", "-"], input=pcm,
                           capture_output=True, timeout=30)
        sortie = r.stdout.decode("latin-1", "replace")
        assert "1234568" in sortie and "CECI EST UN TEST" in sortie, (bauds, sortie)
        assert "98765" in sortie and "0123456789" in sortie, (bauds, sortie)
    print("multimon-ng décode le même signal à l'identique (512/1200/2400) OK")


if __name__ == "__main__":
    test_bch()
    test_aller_retour()
    test_chaine_complete()
    test_contre_multimon()
    print("Tous les tests POCSAG sont passés.")
