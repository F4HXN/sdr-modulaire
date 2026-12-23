# DeepCW pour le Décodeur CW

`engine.py` : copie sans modification de `examples/python/decode_morse.py` de
https://github.com/e04/deepcw-engine (commit `79104fbe1ea0abd09eb27c6ebf9c6bab364d0d7f`), licence MIT
(voir LICENSE). Le modèle (15 Mo) n'est pas dans Git : `installer.sh` le télécharge, version figée et
empreinte SHA-256 vérifiée, dans `~/.config/sdr-modulaire/lib/deepcw/`.

    outils/deepcw/installer.sh [python de SDR Modulaire]     # par défaut ~/.venv/sdrmod/bin/python

Le module Décodeur CW propose alors « DeepCW » à côté de « Intégré ». Sans cette installation, il
fonctionne comme avant.
