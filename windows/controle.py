"""Contrôle de l'installation Windows : bibliothèques, modules et outils chargés pour de vrai, sans ouvrir de clé."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import scipy.signal, sounddevice
from PySide6.QtCore import qVersion
from PySide6.QtWidgets import QApplication
from rtlsdr.librtlsdr import librtlsdr
from sdrmod.modules import DOSSIERS_MODULES, GestionnaireModules
from sdrmod.sources import SOURCES, lister_entrees

app = QApplication([])
g = GestionnaireModules(None, [DOSSIERS_MODULES[0]])
g.decouvrir()
assert not g.erreurs, g.erreurs
print(len(g.classes), 'modules :', ', '.join(sorted(g.classes)))
print('sources :', ', '.join(SOURCES))
print('pilote', librtlsdr._name, '; clés vues :', librtlsdr.rtlsdr_get_device_count())
print('PortAudio', sounddevice.get_portaudio_version()[1], '; entrées :', len(lister_entrees()))
v = subprocess.run(['rtl_433', '-V'], capture_output=True, text=True)
print((v.stdout + v.stderr).strip().splitlines()[0], ';', shutil.which('rtl_433'))
# rtl_433 : une salve fabriquée (OOK, 250 kHz) passée comme le fait le module, sur l'entrée standard
taux, bits = 250_000, [1, 0, 1, 1, 0, 0, 1, 0] * 4 + [0, 0, 0, 0]
def trame():
    x = []
    for b in bits: x += [1.0] * 125 + [0.0] * (1000 if b else 500)
    return x + [1.0] * 125 + [0.0] * 2200
y = np.array([0.0] * 25_000 + trame() * 6 + [0.0] * 50_000)
iq = (0.7 * y * np.exp(2j * np.pi * 0.05 * np.arange(len(y))) + 0.003 * np.random.default_rng(1).normal(size=len(y))).astype(np.complex64)
r = subprocess.run(['rtl_433', '-c', os.devnull, '-r', 'cf32:-', '-s', str(taux), '-f', '433920000', '-F', 'json', '-R', '0',
                    '-X', 'n=essai,m=OOK_PPM,s=2000,l=4000,r=8000,g=6000'], input=iq.tobytes(), capture_output=True, timeout=60)
lus = [json.loads(l) for l in r.stdout.splitlines() if l.startswith(b'{')]
assert lus and lus[0]['model'] == 'essai', (r.stdout[-500:], r.stderr[-1500:])
print('rtl_433 décode sur son entrée :', lus[0]['codes'][0] if 'codes' in lus[0] else lus[0])
for n in ('jt9', 'wsprd'):
    v = subprocess.run([n], capture_output=True, text=True, timeout=60, cwd=tempfile.gettempdir())
    assert v.stdout or v.stderr, (n, v.returncode)
    print(n, 'se lance')
print('OK : Python', sys.version.split()[0], '; Qt', qVersion())
import onnxruntime                                  # en dernier : ne se charge pas sous Wine
onnxruntime.InferenceSession(str(Path(__file__).parent / 'deepcw/model.onnx'), providers=['CPUExecutionProvider'])
print('DeepCW chargé')
