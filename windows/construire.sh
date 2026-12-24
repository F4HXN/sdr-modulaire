#!/bin/sh
# Construire l'installateur Windows depuis Linux : ./windows/construire.sh dossier-de-sortie
# Demande Docker. Tout se fait dans un conteneur Debian jetable, sans sudo, avec le dernier commit.
set -eu
ICI=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd); DEPOT=$(dirname "$ICI")
mkdir -p "$1/outils"; SORTIE=$(readlink -f "$1"); OUTILS=$SORTIE/outils
python3 - "$ICI/outils.lock.json" "$OUTILS" <<'PY'
import concurrent.futures as cf, hashlib, json, pathlib, sys, urllib.request
def un(item):
    nom, o = item
    p = pathlib.Path(sys.argv[2]) / nom
    if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != o['sha256']:
        d = urllib.request.urlopen(urllib.request.Request(o['url'], headers={'User-Agent': 'curl/8'}), timeout=90).read()
        if hashlib.sha256(d).hexdigest() != o['sha256']: raise SystemExit('Empreinte incorrecte : ' + nom)
        p.write_bytes(d)
list(cf.ThreadPoolExecutor(6).map(un, json.load(open(sys.argv[1])).items()))
PY
rm -rf "$OUTILS/source"; mkdir "$OUTILS/source"; git -C "$DEPOT" archive HEAD | tar -x -C "$OUTILS/source"
docker build -q -t sdrmod-windows "$ICI" >/dev/null
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$OUTILS:/outils" -v "$SORTIE:/sortie" sdrmod-windows \
  python3 /outils/source/windows/assembler.py /outils/source /outils /sortie
cd "$SORTIE"; for f in *-Setup.exe; do sha256sum "$f" > "$f.sha256"; done; cat ./*.sha256
