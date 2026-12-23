"""Assemblage de l'AppDir de SDR Modulaire, exécuté dans le conteneur Ubuntu 22.04 (voir construire.sh)."""
from pathlib import Path
import re
import shutil
import subprocess
import sys

source, outils, sortie = map(Path, sys.argv[1:])
ici = source / 'appimage'
app = Path('/AppDir')
run = lambda *c, **k: subprocess.run([str(x) for x in c], check=True, **k)
texte = lambda *c: subprocess.run([str(x) for x in c], check=True, capture_output=True, text=True).stdout

# 1. SDR Modulaire, avec tous ses modules ; une copie plus récente dans ~/.config passe devant.
lib = app / 'usr/lib/sdr-modulaire'
lib.mkdir(parents=True)
shutil.copytree(source / 'sdrmod', lib / 'sdrmod')
shutil.copytree(source / 'modules', lib / 'modules')
for p in (source / 'modules-a-telecharger').glob('*.py'): shutil.copy(p, lib / 'modules')
for n in ('lanceur.py', 'controle.py', '60-sdr-modulaire-rtlsdr.rules'): shutil.copy(ici / n, lib)
(lib / 'deepcw').mkdir()
for n in ('engine.py', 'LICENSE'): shutil.copy(source / 'outils/deepcw' / n, lib / 'deepcw')
for n in ('model.onnx', 'model.onnx.json'): shutil.copy(outils / n, lib / 'deepcw')
shutil.copy(ici / 'AppRun', app); (app / 'AppRun').chmod(0o755)

# 2. Python et ses bibliothèques.
run('tar', '-xzf', outils / 'python.tar.gz', '-C', app / 'usr')
python = app / 'usr/python/bin/python3.14'
run(python, '-I', '-m', 'pip', 'install', '--no-cache-dir', '--no-compile', '--no-deps', '--only-binary=:all:',
    '-r', ici / 'requirements.txt')
run(python, '-I', '-m', 'pip', 'check')
site = app / 'usr/python/lib/python3.14/site-packages'
std = site.parent
for n in ('test', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', 'config-3.14-x86_64-linux-gnu'):
    shutil.rmtree(std / n, ignore_errors=True)
pl = app / 'usr/python/lib'
for p in [*pl.glob('tcl*'), *pl.glob('tk*'), *pl.glob('itcl*'), *pl.glob('thread*'), *pl.glob('libtcl*'), *pl.glob('libtk*'),
          *(std / 'lib-dynload').glob('_tkinter*'), *(app / 'usr/python').glob('include'), *(app / 'usr/python').glob('share'),
          *site.glob('pip*')]:
    shutil.rmtree(p) if p.is_dir() else p.unlink()
for n in ('numpy', 'scipy', 'pyqtgraph'):
    for p in [*(site / n).rglob('tests'), *(site / n).glob('examples')]:
        if p.is_dir() and p.parent.name != '_core': shutil.rmtree(p, ignore_errors=True)

# 3. Qt : seulement les modules utiles et ce dont ils dépendent.
qt = site / 'PySide6'
garder = {'QtCore', 'QtGui', 'QtWidgets', 'QtSvg', 'QtSvgWidgets', 'QtTest', 'QtDBus', 'QtOpenGL', 'QtOpenGLWidgets',
          'QtNetwork', 'QtPrintSupport'}
for p in list(qt.iterdir()):
    if p.name.endswith('.pyi') or (p.name.endswith('.abi3.so') and p.name.split('.')[0].startswith('Qt')
                                   and p.name.split('.')[0] not in garder): p.unlink()
    elif p.is_file() and not p.name.endswith(('.py', '.so')) and '.so.' not in p.name and p.open('rb').read(4) == b'\x7fELF': p.unlink()
for n in ('glue', 'include', 'typesystems', 'doc', 'scripts', 'support/__pycache__', 'Qt/qml', 'Qt/libexec', 'Qt/metatypes', 'Qt/resources'):
    shutil.rmtree(qt / n, ignore_errors=True)
greffons = {'platforms', 'platformthemes', 'platforminputcontexts', 'imageformats', 'iconengines', 'styles', 'tls',
            'xcbglintegrations', 'wayland-shell-integration', 'wayland-decoration-client', 'wayland-graphics-integration-client'}
for p in (qt / 'Qt/plugins').iterdir():
    if p.name not in greffons: shutil.rmtree(p)
for p in (qt / 'Qt/translations').rglob('*.qm'):
    if not re.match(r'(qt|qtbase)_(fr|en)\.qm', p.name): p.unlink()

# 4. Pilote RTL-SDR Blog (clé V4 comprise), PortAudio et rtl_433, compilés ici ; pactl et parec d'Ubuntu.
out = app / 'usr/outils'
for n in ('bin', 'lib', 'libexec', 'pilote'): (out / n).mkdir(parents=True)
c = Path('/c')
for n in ('rtl-sdr-blog', 'portaudio', 'rtl_433'):
    (c / n).mkdir(parents=True); run('tar', '-xzf', outils / f'{n}.tar.gz', '--strip-components=1', '-C', c / n)
muet = dict(stdout=subprocess.DEVNULL)
run('cmake', '-S', c / 'rtl-sdr-blog', '-B', c / 'b1', '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_INSTALL_PREFIX=/usr/local',
    '-DDETACH_KERNEL_DRIVER=ON', '-DINSTALL_UDEV_RULES=OFF', '-DCMAKE_POLICY_VERSION_MINIMUM=3.5', **muet)
run('make', '-C', c / 'b1', '-j4', 'install', **muet)
run('ldconfig')
run('./configure', '--prefix=/usr/local', '--with-alsa', '--without-jack', '--without-oss', '--disable-static', cwd=c / 'portaudio', **muet)
run('make', '-C', c / 'portaudio', 'lib/libportaudio.la', **muet)
run('cmake', '-S', c / 'rtl_433', '-B', c / 'b3', '-DCMAKE_BUILD_TYPE=Release', '-DENABLE_RTLSDR=ON', '-DENABLE_SOAPYSDR=OFF',
    '-DENABLE_OPENSSL=OFF', '-DBUILD_TESTING=OFF', env={'PKG_CONFIG_PATH': '/usr/local/lib/pkgconfig', 'PATH': '/usr/bin:/bin'}, **muet)
run('make', '-C', c / 'b3', '-j4', 'rtl_433', **muet)
shutil.copy(next((c / 'b1').rglob('librtlsdr.so.*.*')).resolve(), out / 'pilote/librtlsdr.so')
(out / 'pilote/librtlsdr.so.0').symlink_to('librtlsdr.so')
shutil.copy(next((c / 'portaudio/lib/.libs').glob('libportaudio.so.2.*')), out / 'lib/libportaudio.so.2')
shutil.copy(next(p for p in (c / 'b3').rglob('rtl_433') if p.is_file()), out / 'libexec')
for n in ('pactl', 'pacat'): shutil.copy(f'/usr/bin/{n}', out / 'libexec')
run('strip', out / 'pilote/librtlsdr.so', out / 'lib/libportaudio.so.2', out / 'libexec/rtl_433')
for p in (out / 'libexec').iterdir(): run('patchelf', '--set-rpath', '$ORIGIN/../lib:$ORIGIN/../pilote', p)
run('patchelf', '--set-rpath', '$ORIGIN/../lib', out / 'pilote/librtlsdr.so')
run('patchelf', '--set-rpath', '$ORIGIN', out / 'lib/libportaudio.so.2')
(out / 'bin/rtl_433').symlink_to('../libexec/rtl_433')
# pactl 15.99 écrit « 0,00 » dans son JSON sous une langue à virgule décimale : toujours lancé avec le point.
(out / 'bin/pactl').write_text('#!/bin/sh\nexec env LC_ALL=C.UTF-8 "$(dirname "$(readlink -f "$0")")/../libexec/pactl" "$@"\n')
(out / 'bin/pactl').chmod(0o755)
for n in ('pacat', 'parec', 'paplay', 'parecord'): (out / 'bin' / n).symlink_to('../libexec/pacat')

# 5. Bibliothèques Ubuntu manquantes. Jamais embarquées : celles du noyau, du pilote graphique et de l'affichage.
SYSTEME = re.compile(r'^(ld-linux|libc\.|libm\.|libdl|libpthread|librt\.|libresolv|libutil|libanl|libnss|libGL|libEGL|libGLX|libOpenGL|'
                     r'libdrm|libgbm|libX11\.|libX11-xcb|libxcb\.so|libxcb-dri|libfontconfig|libfreetype|libstdc\+\+|libgcc_s|libz\.|'
                     r'libexpat|libasound|libwayland)')
cache = {'libpulsecommon-15.99.so': '/usr/lib/x86_64-linux-gnu/pulseaudio/libpulsecommon-15.99.so'}
for ligne in texte('ldconfig', '-p').splitlines():
    m = re.match(r'\s+(\S+) \(libc6,x86-64.*=> (\S+)', ligne)
    if m: cache.setdefault(m[1], m[2])
paquets = {'pulseaudio-utils'}
besoins = lambda p: texte('patchelf', '--print-needed', p).split()


def completer(depart, dossier, deja=()):
    """Copier dans dossier les bibliothèques qui manquent ; rend (utilisées, introuvables)."""
    file, vus, manque = list(depart), set(), set()
    while file:
        for n in besoins(file.pop()):
            if n in vus or SYSTEME.match(n): continue
            vus.add(n)
            ailleurs = next((d / n for d in deja if (d / n).exists()), None)
            dest = ailleurs or dossier / n
            if not dest.exists():
                if n not in cache: manque.add(n); continue
                vrai = Path(cache[n]).resolve()
                shutil.copy(vrai, dest); dest.chmod(0o755)
                run('patchelf', '--set-rpath', '$ORIGIN', dest)
                r = subprocess.run(['dpkg', '-S', '*' + str(vrai).removeprefix('/usr')], capture_output=True, text=True).stdout
                paquets.add(r.split(':')[0])
            file.append(dest)
    return vus, manque


qtlib = qt / 'Qt/lib'
deja = (qt, site / 'shiboken6')
for p in (qt / 'Qt/plugins').rglob('*.so'):                 # greffon dont une dépendance n'existe pas : inutile
    manque = {n for n in besoins(p) if not SYSTEME.match(n) and not (qtlib / n).exists() and n not in cache}
    if manque: print('greffon retiré :', p.name, manque); p.unlink()
for p in qt.glob('libpyside6qml*'): p.unlink()
utilises, manque = completer([*qt.glob('*.so*'), *(site / 'shiboken6').glob('*.so*'), *(qt / 'Qt/plugins').rglob('*.so')], qtlib, deja)
assert not manque, manque
for p in list(qtlib.iterdir()):
    if p.name not in utilises: shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
_, manque = completer([*(out / 'libexec').iterdir(), out / 'pilote/librtlsdr.so', out / 'lib/libportaudio.so.2'], out / 'lib', (out / 'pilote',))
assert not manque, manque

# 6. Licences.
doc = app / 'usr/share/doc/sdr-modulaire'
(doc / 'composants-ubuntu').mkdir(parents=True)
paquets.discard('')
lignes = []
for p in sorted(paquets):
    shutil.copy((Path('/usr/share/doc') / p / 'copyright').resolve(), doc / 'composants-ubuntu' / (p + '.copyright'))
    lignes.append(texte('dpkg-query', '-W', '-f', '${source:Package} ${source:Version} (${binary:Package})\n', p).splitlines()[0])
(doc / 'composants-ubuntu/VERSIONS.txt').write_text(
    'Paquets Ubuntu 22.04 (sources : https://launchpad.net/ubuntu/+source/NOM/VERSION)\n' + '\n'.join(lignes) + '\n')
shutil.copy(ici / 'LICENCES.md', doc); shutil.copy(source / 'LICENSE', doc / 'LICENSE-SDR-Modulaire')
shutil.copy(c / 'rtl-sdr-blog/COPYING', doc / 'rtl-sdr-blog.COPYING')
shutil.copy(c / 'portaudio/LICENSE.txt', doc / 'portaudio.LICENSE')
shutil.copy(c / 'rtl_433/COPYING', doc / 'rtl_433.COPYING')

# 7. Menu et icône.
menu = app / 'usr/share/applications/sdr-modulaire.desktop'
menu.parent.mkdir(parents=True)
menu.write_text('[Desktop Entry]\nType=Application\nName=SDR Modulaire\nComment=Récepteur SDR à modules pour clé RTL-SDR\n'
                'Exec=sdr-modulaire\nIcon=sdr-modulaire\nTerminal=false\nCategories=Network;HamRadio;AudioVideo;Audio;\n'
                'StartupWMClass=sdr-modulaire\n')
shutil.copy(menu, app)
icone = app / 'usr/share/icons/hicolor/scalable/apps/sdr-modulaire.svg'
icone.parent.mkdir(parents=True)
shutil.copy(lib / 'sdrmod/ressources/icone.svg', icone)
shutil.copy(icone, app); (app / '.DirIcon').symlink_to(icone.name)

# 8. Rien d'utile n'a été retiré : tout est chargé pour de vrai, plusieurs fois.
for _ in range(3): run(app / 'AppRun', '--auto-controle', env={'PATH': '/usr/bin:/bin', 'HOME': '/tmp'})
for p in app.rglob('__pycache__'): shutil.rmtree(p)
# Modules déjà compilés : l'AppImage est en lecture seule, Python ne pourrait pas les garder.
subprocess.run([python, '-I', '-m', 'compileall', '-q', '-j', '4', '--invalidation-mode', 'unchecked-hash',
                '-s', app, '-p', '/', std, lib], stdout=subprocess.DEVNULL)
versions = set()
for p in app.rglob('*'):
    if p.is_file() and not p.is_symlink() and p.open('rb').read(4) == b'\x7fELF':
        versions |= {tuple(map(int, v.split('.'))) for v in re.findall(r'GLIBC_(\d+\.\d+)', texte('objdump', '-T', p))}
print('glibc exigée :', '.'.join(map(str, max(versions))))
version = re.search(r'__version__ = "([^"]+)"', (lib / 'sdrmod/__init__.py').read_text())[1]
cible = sortie / f'SDR-Modulaire-{version}-x86_64.AppImage'
run('chmod', '+x', outils / 'appimagetool')
run(outils / 'appimagetool', '--appimage-extract-and-run', '--no-appstream', '--runtime-file', outils / 'runtime', app, cible,
    env={'ARCH': 'x86_64', 'PATH': '/usr/bin:/bin', 'HOME': '/tmp', 'VERSION': version}, **muet)
print(texte('du', '-sh', app), cible.stat().st_size // 10**6, 'Mo')
