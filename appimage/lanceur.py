"""Entrée de l'AppImage de SDR Modulaire."""
import ctypes.util
import os
from pathlib import Path
import runpy
import shutil
import ssl
import subprocess
import sys
import tempfile
import warnings

racine = Path(__file__).resolve().parent
usr = racine.parents[1]
sys.path.insert(0, str(racine))
sys.dont_write_bytecode = True
warnings.filterwarnings('ignore', message='pkg_resources is deprecated')
args = sys.argv[1:]


def regles_usb():
    """Autorise l'accès aux clés RTL-SDR sans être administrateur (une fois par PC)."""
    nom = '60-sdr-modulaire-rtlsdr.rules'
    with tempfile.TemporaryDirectory() as d:        # root ne peut pas lire une AppImage montée par l'utilisateur
        shutil.copy(racine / nom, d)
        os.chmod(d, 0o755)
        commande = f'install -m 644 {d}/{nom} /etc/udev/rules.d/ && udevadm control --reload && udevadm trigger --subsystem-match=usb'
        code = subprocess.call((['sudo'] if os.geteuid() else []) + ['sh', '-c', commande])
    print('Fait. Débranche puis rebranche la clé.' if code == 0 else 'Les règles USB ne sont pas installées.')
    return code


if '--installer-regles-usb' in args:
    raise SystemExit(regles_usb())

# rtl_433, pactl, parec : ceux de l'AppImage, même version partout.
os.environ['PATH'] = str(usr / 'outils/bin') + os.pathsep + os.environ.get('PATH', '/usr/bin:/bin')
# PortAudio et le pilote RTL-SDR Blog (il gère aussi la clé V4) de l'AppImage.
_chercher = ctypes.util.find_library
ctypes.util.find_library = lambda nom: str(usr / 'outils/lib/libportaudio.so.2') if nom == 'portaudio' else _chercher(nom)
_ancien = os.environ.get('LD_LIBRARY_PATH')         # pyrtlsdr y cherche librtlsdr.so ; remis ensuite
os.environ['LD_LIBRARY_PATH'] = str(usr / 'outils/pilote')
try:
    import rtlsdr.librtlsdr  # noqa: F401
finally:
    if _ancien is None:
        del os.environ['LD_LIBRARY_PATH']
    else:
        os.environ['LD_LIBRARY_PATH'] = _ancien
# Certificats du système, dont l'emplacement dépend de la distribution, sinon ceux de l'AppImage.
if 'SSL_CERT_FILE' not in os.environ and not ssl.get_default_verify_paths().cafile:
    bon = next((p for p in ('/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt',
                            '/etc/ssl/ca-bundle.pem', '/etc/ssl/cert.pem') if os.path.isfile(p)), None)
    if bon is None:
        import certifi
        bon = certifi.where()
    os.environ['SSL_CERT_FILE'] = bon


def poser_deepcw():
    """Le Décodeur CW cherche DeepCW dans le dossier de réglages : on l'y met s'il n'y est pas."""
    dest = Path.home() / '.config/sdr-modulaire/lib/deepcw'
    for f in (p for p in (racine / "deepcw").iterdir() if p.is_file()):
        if not (dest / f.name).exists():
            dest.mkdir(parents=True, exist_ok=True)
            tmp = dest / (f.name + '.tmp')
            shutil.copyfile(f, tmp)
            tmp.replace(dest / f.name)


if '--version' in args:
    from sdrmod import __version__
    print('SDR Modulaire', __version__, '(AppImage)')
elif '--auto-controle' in args:
    runpy.run_path(str(racine / 'controle.py'), run_name='__main__')
else:
    try:
        poser_deepcw()
    except OSError as e:
        print('DeepCW non installé :', e, file=sys.stderr)
    runpy.run_module('sdrmod', run_name='__main__', alter_sys=True)
