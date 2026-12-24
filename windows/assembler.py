"""Assemblage de la version Windows de SDR Modulaire, exécuté dans le conteneur Debian (voir construire.sh)."""
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

source, outils, sortie = map(Path, sys.argv[1:])
ici = source / 'windows'
t = Path('/tmp/t')
app = Path('/tmp/SDR-Modulaire')
run = lambda *c, **k: subprocess.run([str(x) for x in c], check=True, **k)
for d in (t, app / 'app', app / 'outils/wsjtx', app / 'licences'): d.mkdir(parents=True)
version = re.search(r'__version__ = "([^"]+)"', (source / 'sdrmod/__init__.py').read_text())[1]
CC = 'x86_64-w64-mingw32-gcc'

# 1. SDR Modulaire, avec ses modules. Voix DMR attend un vocodeur pour Windows : pas dans cette version.
lib = app / 'app'
shutil.copytree(source / 'sdrmod', lib / 'sdrmod')
shutil.copytree(source / 'modules', lib / 'modules')
for p in (source / 'modules-a-telecharger').glob('*.py'):
    if p.name != 'voix_dmr.py': shutil.copy(p, lib / 'modules')
for n in ('lanceur.py', 'controle.py'): shutil.copy(ici / n, lib)
(lib / 'deepcw').mkdir()
for n in ('engine.py', 'LICENSE'): shutil.copy(source / 'outils/deepcw' / n, lib / 'deepcw')
for n in ('model.onnx', 'model.onnx.json'): shutil.copy(outils / n, lib / 'deepcw')

# 2. Python et ses bibliothèques (roues Windows).
run('tar', '-xzf', outils / 'python.tar.gz', '-C', app)
py = app / 'python'
site = py / 'Lib/site-packages'
shutil.rmtree(site)
run('python3', '-m', 'pip', 'install', '-q', '--no-cache-dir', '--no-compile', '--no-deps', '--only-binary=:all:', '--platform', 'win_amd64',
    '--python-version', '3.14', '--implementation', 'cp', '--target', site, '-r', ici / 'requirements.txt')
for n in ('test', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip'): shutil.rmtree(py / 'Lib' / n, ignore_errors=True)
for p in [py / 'tcl', py / 'include', py / 'libs', py / 'Scripts', site / 'bin', *(py / 'DLLs').glob('t*8*.dll'),
          *(py / 'DLLs').glob('t*9*.dll'), *(py / 'DLLs').glob('_tkinter*')]:
    if p.is_dir(): shutil.rmtree(p)
    elif p.exists(): p.unlink()
for n in ('numpy', 'scipy', 'pyqtgraph'):
    for p in [*(site / n).rglob('tests'), *(site / n).glob('examples')]:
        if p.is_dir() and p.parent.name != '_core': shutil.rmtree(p, ignore_errors=True)
for p in app.rglob('*.pdb'): p.unlink()

# 3. Qt : seulement les modules utiles et ce dont ils dépendent.
qt = site / 'PySide6'
garder = {'QtCore', 'QtGui', 'QtWidgets', 'QtSvg', 'QtSvgWidgets', 'QtTest', 'QtOpenGL', 'QtOpenGLWidgets', 'QtNetwork', 'QtPrintSupport'}
for p in list(qt.iterdir()):
    if p.suffix in ('.pyi', '.exe', '.lib') or (p.suffix == '.pyd' and p.stem.split('.')[0] not in garder): 
        if p.is_file(): p.unlink()
for n in ('glue', 'include', 'typesystems', 'doc', 'scripts', 'qml', 'metatypes', 'resources', 'lib'):
    shutil.rmtree(qt / n, ignore_errors=True)
for p in (qt / 'plugins').iterdir():
    if p.name not in {'platforms', 'imageformats', 'iconengines', 'styles', 'tls'}: shutil.rmtree(p)
for p in (qt / 'translations').rglob('*.qm'):
    if not re.match(r'(qt|qtbase)_(fr|en)\.qm', p.name): p.unlink()


def besoins(p):
    r = subprocess.run(['x86_64-w64-mingw32-objdump', '-p', str(p)], capture_output=True, text=True).stdout
    return re.findall(r'DLL Name: (\S+)', r)


dlls = {p.name.lower(): p for p in qt.glob('*.dll')}
file, vus = [*qt.glob('*.pyd'), *(qt / 'plugins').rglob('*.dll')], set()
while file:
    for n in map(str.lower, besoins(file.pop())):
        if n in dlls and n not in vus: vus.add(n); file.append(dlls[n])
for n, p in dlls.items():
    if n.startswith('qt6') and n not in vus: p.unlink()
    elif not n.startswith(('qt6', 'pyside6', 'msvcp', 'vcruntime', 'concrt', 'opengl32sw', 'd3dcompiler', 'icu')) and n not in vus: print('gardé :', n)
for p in qt.glob('pyside6qml*'): p.unlink()
# Bibliothèques Visual C++ à côté de python.exe : ONNX Runtime les cherche là si le PC ne les a pas.
for p in [*qt.glob('msvcp140*.dll'), *qt.glob('vcruntime140*.dll'), *qt.glob('concrt140.dll'),
          *(site / 'shiboken6').glob('msvcp140*.dll'), *(site / 'shiboken6').glob('vcruntime140*.dll')]:
    if not (py / p.name).exists(): shutil.copy(p, py)
for n in ('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll'): assert (py / n).exists(), n

# 4. Pilote RTL-SDR Blog (clé V4 comprise, libusb dedans) et rtl_433, compilés ici ; jt9 et wsprd de WSJT-X Improved ; Zadig.
for n in ('rtl-sdr-blog.tar.gz', 'rtl_433.tar.gz', 'libusb.tar.bz2'):
    (t / n.split('.')[0]).mkdir(); run('tar', '-xf', outils / n, '--strip-components=1', '-C', t / n.split('.')[0])
usb, blog, r433 = t / 'libusb', t / 'rtl-sdr-blog', t / 'rtl_433'
run('./configure', '--host=x86_64-w64-mingw32', '--disable-shared', '--enable-static', f'--prefix={t}/usr', cwd=usb, stdout=subprocess.DEVNULL)
run('make', '-j4', 'install', cwd=usb, stdout=subprocess.DEVNULL)
out = app / 'outils'
run(CC, '-shared', '-O2', '-s', '-static', '-static-libgcc', '-Drtlsdr_EXPORTS', '-I', blog / 'include', '-I', t / 'usr/include/libusb-1.0',
    *sorted((blog / 'src').glob('tuner_*.c')), blog / 'src/librtlsdr.c', '-o', out / 'rtlsdr.dll', f'-Wl,--out-implib,{t}/usr/lib/librtlsdr.dll.a',
    t / 'usr/lib/libusb-1.0.a', '-lws2_32', '-lole32', '-luuid', '-lsetupapi')
for p in (blog / 'include').glob('*.h'): shutil.copy(p, t / 'usr/include')
# rtl_433 25.12 lit son entrée standard en mode texte sous Windows (arrêt au premier octet 0x1A) et refuse « -c nul ».
for f, avant, apres in (
        ('rtl_433.c', '                in_file = stdin;\n', '                in_file = stdin;\n#ifdef _WIN32\n                _setmode(_fileno(stdin), _O_BINARY);\n#endif\n'),
        ('confparse.c', '    struct stat st;\n', '    struct stat st;\n#ifdef _WIN32\n    if (!_stricmp(path, "nul"))\n        return 0;\n#endif\n')):
    c = (r433 / 'src' / f).read_text(); assert c.count(avant) == 1, f
    (r433 / 'src' / f).write_text(c.replace(avant, apres))
run('cmake', '-S', r433, '-B', t / 'b', '-DCMAKE_BUILD_TYPE=Release', f'-DCMAKE_TOOLCHAIN_FILE={r433}/cmake/Toolchain-gcc-mingw-w64-x86-64.cmake',
    '-DENABLE_RTLSDR=ON', '-DENABLE_SOAPYSDR=OFF', '-DENABLE_OPENSSL=OFF', '-DBUILD_TESTING=OFF',
    f'-DLibRTLSDR_INCLUDE_DIR={t}/usr/include', f'-DLibRTLSDR_LIBRARY={t}/usr/lib/librtlsdr.dll.a',
    '-DCMAKE_EXE_LINKER_FLAGS=-static -static-libgcc -s', stdout=subprocess.DEVNULL)
run('make', '-C', t / 'b', '-j4', 'rtl_433', stdout=subprocess.DEVNULL)
shutil.copy(next(t.rglob('rtl_433.exe')), out)
print('rtl_433.exe demande :', besoins(out / 'rtl_433.exe'))
print('rtlsdr.dll demande :', besoins(out / 'rtlsdr.dll'))
run('7z', 'x', '-y', f'-o{t}/w', outils / 'wsjtx.exe', 'bin/*', stdout=subprocess.DEVNULL)
w = {p.name.lower(): p for p in (t / 'w/bin').iterdir()}
file, vus = ['jt9.exe', 'wsprd.exe'], set()
while file:
    n = file.pop()
    if n in w and n not in vus: vus.add(n); shutil.copy(w[n], out / 'wsjtx'); file += map(str.lower, besoins(w[n]))
shutil.copy(outils / 'zadig.exe', out)

# 5. Icône, démarreur, licences.
images = []
for c in (16, 24, 32, 48, 64, 128, 256):
    run('rsvg-convert', '-w', c, '-h', c, '-o', t / 'i.png', lib / 'sdrmod/ressources/icone.svg'); images.append((c, (t / 'i.png').read_bytes()))
pos, entetes = 6 + 16 * len(images), b''
for c, d in images: entetes += struct.pack('<BBBBHHII', c % 256, c % 256, 0, 0, 1, 32, len(d), pos); pos += len(d)
(app / 'sdr-modulaire.ico').write_bytes(struct.pack('<HHH', 0, 1, len(images)) + entetes + b''.join(d for _, d in images))
(t / 'r.rc').write_text(f'1 ICON "{app}/sdr-modulaire.ico"\n')
run('x86_64-w64-mingw32-windres', t / 'r.rc', '-O', 'coff', '-o', t / 'r.o')
run(CC, '-O2', '-s', '-municode', '-mwindows', '-static', ici / 'demarreur.c', t / 'r.o', '-o', app / 'SDR-Modulaire.exe')
lic = app / 'licences'
(lic / 'LICENCES.txt').write_text('\ufeff' + (ici / 'LICENCES.md').read_text(), encoding='utf-8', newline='\r\n')
shutil.copy(source / 'LICENSE', lic / 'SDR-Modulaire.txt')
for n, p in (('rtl-sdr-blog', blog / 'COPYING'), ('rtl_433', r433 / 'COPYING'), ('libusb', usb / 'COPYING')): shutil.copy(p, lic / f'{n}.txt')

# 6. Fichiers Python déjà compilés, par un Python Linux de la même version. Sans eux, le premier démarrage compile
#    un millier de fichiers que l'antivirus analyse un par un : plus d'une minute. « unchecked » : la date ne compte pas.
(t / 'pl').mkdir(); run('tar', '-xzf', outils / 'python-linux.tar.gz', '-C', t / 'pl')
for p in list(app.rglob('__pycache__')): shutil.rmtree(p)
subprocess.run([t / 'pl/python/bin/python3', '-I', '-W', 'ignore', '-m', 'compileall', '-q', '-j', '4', '--invalidation-mode', 'unchecked-hash',
                '-s', app, py / 'Lib', lib], stdout=subprocess.DEVNULL)
pyc = list(app.rglob('*.pyc')); assert len(pyc) > 2000 and all('cpython-314' in p.name for p in pyc), len(pyc)
print(len(pyc), 'fichiers compilés,', sum(p.stat().st_size for p in pyc) // 10**6, 'Mo')

# 7. Installateur.
ko = sum(p.stat().st_size for p in app.rglob('*') if p.is_file()) // 1024
cible = sortie / f'SDR-Modulaire-{version}-Setup.exe'
run('makensis', '-V2', '-INPUTCHARSET', 'UTF8', f'-DVERSION={version}', f'-DAPP={app}', f'-DTAILLE={ko}', f'-DSORTIE={cible}', ici / 'installeur.nsi')
print(ko // 1024, 'Mo installés ;', cible.stat().st_size // 10**6, 'Mo à télécharger')
