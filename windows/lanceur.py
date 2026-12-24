"""Entrée de SDR Modulaire sous Windows (lancée par SDR-Modulaire.exe)."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import warnings

app = Path(__file__).resolve().parent
outils = app.parent / 'outils'
reglages = Path.home() / '.config/sdr-modulaire'
sys.path.insert(0, str(app))
warnings.filterwarnings('ignore', message='pkg_resources is deprecated')

if sys.stderr is None:                      # pythonw : pas de console, le journal va dans un fichier
    reglages.mkdir(parents=True, exist_ok=True)
    try:
        sys.stdout = sys.stderr = open(reglages / 'journal.txt', 'w', encoding='utf-8', buffering=1)
    except OSError:                         # déjà ouvert ailleurs
        sys.stdout = sys.stderr = open(os.devnull, 'w', encoding='utf-8')

# rtl_433, jt9, wsprd et le pilote RTL-SDR Blog (il gère aussi la clé V4) : ceux de l'installation.
os.environ['PATH'] = os.pathsep.join([str(outils), str(outils / 'wsjtx'), os.environ.get('PATH', '')])
os.environ['SDRMOD_JT9_FT2'] = str(outils / 'wsjtx/jt9.exe')
_pilote = ctypes.CDLL(str(outils / 'rtlsdr.dll'))      # chargé ici : pyrtlsdr retrouve « rtlsdr.dll » déjà en mémoire

# Les programmes auxiliaires s'ouvrent sans fenêtre noire.
_init = subprocess.Popen.__init__


def _sans_console(self, *a, **k):
    k['creationflags'] = k.get('creationflags', 0) | subprocess.CREATE_NO_WINDOW
    _init(self, *a, **k)


subprocess.Popen.__init__ = _sans_console


def lier_les_enfants():
    """Si SDR Modulaire disparaît d'un coup, Windows arrête aussi rtl_433, qui rend la clé."""
    class Base(ctypes.Structure):
        _fields_ = [('a', ctypes.c_int64), ('b', ctypes.c_int64), ('LimitFlags', wintypes.DWORD), ('c', ctypes.c_size_t),
                    ('d', ctypes.c_size_t), ('e', wintypes.DWORD), ('f', ctypes.c_size_t), ('g', wintypes.DWORD), ('h', wintypes.DWORD)]

    class Etendu(ctypes.Structure):
        _fields_ = [('base', Base), ('io', ctypes.c_uint64 * 6), ('m', ctypes.c_size_t * 4)]
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    travail = k.CreateJobObjectW(None, None)
    # fin avec la dernière poignée (0x2000) ; un programme peut demander à en sortir (0x0800)
    info = Etendu(base=Base(LimitFlags=0x2000 | 0x0800))
    return bool(k.SetInformationJobObject(travail, 9, ctypes.byref(info), ctypes.sizeof(info))
                and k.AssignProcessToJobObject(travail, k.GetCurrentProcess()))


def poser_deepcw():
    """Le Décodeur CW cherche DeepCW dans le dossier de réglages : on l'y met s'il n'y est pas."""
    dest = reglages / 'lib/deepcw'
    for f in (app / 'deepcw').iterdir():
        if not (dest / f.name).exists():
            dest.mkdir(parents=True, exist_ok=True)
            tmp = dest / (f.name + '.tmp')
            shutil.copyfile(f, tmp)
            tmp.replace(dest / f.name)


if '--auto-controle' in sys.argv[1:]:
    runpy.run_path(str(app / 'controle.py'), run_name='__main__')
elif '--preparer' in sys.argv[1:]:
    # Par l'installateur : tout charger une fois. Python compile ses fichiers et Windows les analyse ici, sous la
    # barre de progression, et pas au premier démarrage, qui prenait plus d'une minute sans rien afficher.
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from PySide6.QtWidgets import QApplication
    import sdrmod.ui.fenetre                                # noqa: F401
    from sdrmod.modules import DOSSIERS_MODULES, GestionnaireModules
    _qt = QApplication([])
    GestionnaireModules(None, [DOSSIERS_MODULES[0]]).decouvrir()
    for dll in ('platforms/qwindows.dll', 'styles/qmodernwindowsstyle.dll'):
        try:
            ctypes.CDLL(str(app.parent / 'python/Lib/site-packages/PySide6/plugins' / dll))
        except OSError:
            pass
else:
    # icône et regroupement propres dans la barre des tâches
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p('F4HXN.SDRModulaire'))
    if not lier_les_enfants():
        print('Programmes auxiliaires non liés à SDR Modulaire', file=sys.stderr)
    try:
        poser_deepcw()
    except OSError as e:
        print('DeepCW non installé :', e, file=sys.stderr)
    runpy.run_module('sdrmod', run_name='__main__', alter_sys=True)
