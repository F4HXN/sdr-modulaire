"""Met la bibliothèque compilée (LZMA, base 85) à la fin de voix_dmr.py : python3 embarquer.py libmbe-neo.so"""
import base64
import hashlib
import lzma
import re
import sys
from pathlib import Path

MODULE = Path(__file__).resolve().parents[2] / "modules-a-telecharger" / "voix_dmr.py"
binaire = Path(sys.argv[1]).read_bytes()
texte = base64.b85encode(lzma.compress(binaire, preset=9 | lzma.PRESET_EXTREME)).decode()
lignes = "\n".join(f'    "{texte[i:i + 110]}"' for i in range(0, len(texte), 110))      # base 85 : ni guillemet ni barre oblique inverse
source = re.sub(r"\n\n\n# =+ vocodeur embarqué.*", "", MODULE.read_text(encoding="utf-8"), flags=re.S).rstrip()
MODULE.write_text(source + f'''


# ======================================================================= vocodeur embarqué
# mbelib-neo 2.6.13 pour Linux x86-64, GPL-2.0-or-later (PFFFT : licence de type BSD). Sources complètes et
# recette : https://rtl-sdr.fr/sources/vocodeur-dmr-2.6.13.tar.gz
VOCODEUR_SHA256 = "{hashlib.sha256(binaire).hexdigest()}"
VOCODEUR = (
{lignes}
)
''', encoding="utf-8")
print(len(binaire), "octets embarqués ;", MODULE.stat().st_size, "octets pour le module")
