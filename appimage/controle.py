"""Contrôle de l'AppImage : bibliothèques, modules et outils chargés pour de vrai, sans ouvrir de clé."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import numpy, onnxruntime, pyqtgraph, scipy, sounddevice
from PySide6.QtCore import qVersion
from PySide6.QtWidgets import QApplication
from rtlsdr.librtlsdr import librtlsdr
from sdrmod.modules import DOSSIERS_MODULES, GestionnaireModules

app = QApplication([])
g = GestionnaireModules(None, [DOSSIERS_MODULES[0]])
g.decouvrir()
assert not g.erreurs, g.erreurs
print(len(g.classes), 'modules :', ', '.join(sorted(g.classes)))
print('pilote', librtlsdr._name.rsplit('/usr/')[-1], '; clés vues :', librtlsdr.rtlsdr_get_device_count())
print('PortAudio', sounddevice.get_portaudio_version()[1])
dossier = Path(__file__).parent / 'deepcw'
onnxruntime.InferenceSession(str(dossier / 'model.onnx'), providers=['CPUExecutionProvider'])
v = subprocess.run(['rtl_433', '-V'], capture_output=True, text=True)
print((v.stdout + v.stderr).strip().splitlines()[0], ';', shutil.which('rtl_433').rsplit('/usr/')[-1])
subprocess.run(['pactl', '--version'], check=True, stdout=subprocess.DEVNULL)
if 'Voix DMR' in g.classes:
    import ctypes, tempfile
    m = sys.modules['sdrmod_module_voix_dmr']
    with tempfile.TemporaryDirectory() as d:
        m.FICHIER_EMBARQUE = Path(d) / 'libmbe.so'
        m.CHEMINS_NEO = []
        m.load_mbe()
    print('vocodeur DMR chargé')
print('OK : Python', sys.version.split()[0], '; Qt', qVersion())
