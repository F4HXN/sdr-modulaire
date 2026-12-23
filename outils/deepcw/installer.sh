#!/bin/sh
# Installe DeepCW pour le Décodeur CW : onnxruntime dans l'environnement de SDR Modulaire, moteur et modèle.
set -eu
ici=$(cd "$(dirname "$0")" && pwd)
python=${1:-$HOME/.venv/sdrmod/bin/python}
"$python" -m pip install -q 'onnxruntime>=1.17,<2'
"$python" - "$ici" <<'PY'
import hashlib, shutil, sys
from pathlib import Path
from urllib.request import urlopen
revision = '79104fbe1ea0abd09eb27c6ebf9c6bab364d0d7f'
dest = Path.home() / '.config/sdr-modulaire/lib/deepcw'
dest.mkdir(parents=True, exist_ok=True)
for nom, empreinte in {'model.onnx': 'cd5ee38106348ad86a8f2d40ef1ce7dccea0d7f7fbfd0f2dee0fd1a8a28773ae',
                       'model.onnx.json': '4e7729dcc64c2a208deb28beac4ded55632d11cb70337a9c0ddce523e73bdd9c'}.items():
    bon = lambda d: hashlib.sha256(d).hexdigest() == empreinte
    # déjà installé : pas de téléchargement
    for f in (dest / nom,):
        if f.is_file() and bon(donnees := f.read_bytes()):
            break
    else:
        donnees = urlopen(f'https://raw.githubusercontent.com/e04/deepcw-engine/{revision}/{nom}', timeout=90).read()
        if not bon(donnees):
            raise SystemExit('Empreinte incorrecte : ' + nom)
    tmp = dest / (nom + '.tmp')
    tmp.write_bytes(donnees)
    tmp.replace(dest / nom)
for nom in ('engine.py', 'LICENSE'):
    shutil.copy(Path(sys.argv[1]) / nom, dest / nom)
print('DeepCW installé dans', dest)
PY
