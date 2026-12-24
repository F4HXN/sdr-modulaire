# SDR Modulaire

Récepteur SDR pour Linux et Windows, écrit en Python. Le cœur est réduit (source, spectre, démodulation, son) et tout le reste
est un **module**, ajouté ou retiré pendant l'écoute, sans redémarrer.

![Fenêtre principale : spectre, S-mètre et mémoires](docs/captures/fenetre-principale.png)

*Fenêtre principale avec les modules S-mètre et Mémoires (signaux simulés).*

> En cours de développement : des choses peuvent encore changer d'une version à l'autre.

Présentation : <https://rtl-sdr.fr/sdr-modulaire.html> · version navigateur : <https://rtl-sdr.fr/sdr-web.html>

## Installer

### Le plus simple : l'AppImage

Un seul fichier, avec tout dedans : Python, le pilote RTL-SDR Blog (clé V4 comprise), `rtl_433`, DeepCW, le vocodeur DMR et
tous les modules. Pour un PC 64 bits (x86-64) sous Ubuntu 22.04, Debian 12, Fedora ou plus récent.

1. Télécharge **SDR-Modulaire-0.1.0-x86_64.AppImage** (162 Mo) sur
   [GitHub](https://github.com/F4HXN/sdr-modulaire/releases/tag/v0.1.0) ou sur
   [rtl-sdr.fr](https://rtl-sdr.fr/telechargements/SDR-Modulaire-0.1.0-x86_64.AppImage).
2. Rends-le exécutable (clic droit → Propriétés, ou la commande ci-dessous) et lance-le :

   ```bash
   chmod +x SDR-Modulaire-0.1.0-x86_64.AppImage
   ./SDR-Modulaire-0.1.0-x86_64.AppImage
   ```

3. Si la clé est refusée faute de droits, une seule fois par PC, puis débranche et rebranche la clé :

   ```bash
   ./SDR-Modulaire-0.1.0-x86_64.AppImage --installer-regles-usb
   ```

Seul WSJT-X reste à installer à part, pour les modules FT8 et WSPR. L'AppImage ne se met pas à jour toute seule.
Elle est construite par `appimage/construire.sh` (Docker) ; licences des composants : [appimage/LICENCES.md](appimage/LICENCES.md).

### Windows 10 et 11 (64 bits)

Télécharge **[SDR-Modulaire-0.1.2-Setup.exe](https://rtl-sdr.fr/telechargements/SDR-Modulaire-0.1.2-Setup.exe)** (106 Mo) et lance-le.
Il est aussi dans les [Releases GitHub](https://github.com/F4HXN/sdr-modulaire/releases/tag/v0.1.2).
Tout est dedans : Python, le pilote RTL-SDR Blog, `rtl_433`, `jt9` et `wsprd`, DeepCW. Pas de droits d'administrateur.

- « Éditeur inconnu » : l'installateur n'est pas signé par un certificat payant. **Informations complémentaires → Exécuter quand même**.
- Première clé RTL-SDR sur le PC : coche la case du pilote à la fin. Dans Zadig, choisis la clé, puis **WinUSB**.
- Une nouvelle version est signalée au démarrage et s'installe d'un clic (menu **Aide**).
- Pas encore sous Windows : le module Voix DMR et la source Son réseau.

Construction : `windows/construire.sh` ; licences des composants : [windows/LICENCES.md](windows/LICENCES.md).

### Depuis le code

Sur Debian ou Ubuntu, avec Python 3.10 ou plus récent :

```bash
sudo apt install git python3-venv rtl-sdr librtlsdr-dev libportaudio2
git clone https://github.com/F4HXN/sdr-modulaire.git
cd sdr-modulaire
python3 -m venv ~/.venv/sdrmod
~/.venv/sdrmod/bin/pip install -r requirements.txt
```

- **RTL-SDR Blog V4** : installer le pilote `rtl-sdr-blog`, celui de la distribution ne gère pas son tuner R828D.
- Clé déjà prise par le pilote TNT : mettre `dvb_usb_rtl28xxu` en liste noire.
- Erreur `rtlsdr_set_dithering` au lancement : `~/.venv/sdrmod/bin/pip install pyrtlsdr==0.2.93`.

## Lancer

Depuis le dossier du projet :

```bash
~/.venv/sdrmod/bin/python -m sdrmod            # ajouter --debug pour un journal détaillé
```

1. Branche la clé, clique sur **Démarrer**.
2. Règle la fréquence : molette sur un chiffre de l'afficheur, double-clic pour la saisir, ou clic dans le spectre.
3. Ajoute des modules avec la barre bleue **+ Ajouter un module**, en haut de la colonne de droite.

La barre rouge **? AIDE MODULES** (ou F1) ouvre l'aide illustrée, avec une fiche par module. Dans la barre de titre d'un
module : **?** pour sa fiche, **↗** pour l'ouvrir dans sa propre fenêtre, **✕** pour le fermer.

## Ce que fait l'application

- **Spectre et chute d'eau** : FFT de 1 024 à 16 384 points, zoom, échelle automatique, fréquence écoutée gardée au milieu.
- **Modes** : AM, NFM, WFM, USB, LSB, CW, DMR. Bande passante mémorisée par mode, AGC, squelch, volume.
- **Centrer** (touche C) : accorde au milieu du signal le plus fort autour de la fréquence.
- **Clé RTL-SDR** : modèle et tuner reconnus, gain automatique, manuel ou **Ajuster** (le plus fort sans saturation),
  échantillonnage direct, bias-T, convertisseur HF.
- **Correction ppm** : mesurée sur un émetteur connu ou sur les antennes-relais 4G (**Mesurer l'erreur de la clé**, en bas
  des Réglages), puis gardée pour les démarrages suivants.
- **Autres sources** (menu Source → Gérer les sources…) : clé d'un autre PC (`rtl_tcp`), son du PC, son d'un autre PC
  (PipeWire-Pulse), fichier audio. Avec une source de son, les décodeurs qui lisent l'audio marchent aussi.
  Pour un IC-7300, voir [Écouter un IC-7300](#écouter-un-ic-7300--installer-dabord-le-serveur).
- **Domotique et tableaux de bord** : le module Sortie MQTT envoie le niveau, la fréquence et les décodages
  (voir [Sortie MQTT](#sortie-mqtt)).
- Réglages, modules et disposition retrouvés au lancement suivant.

## Modules

Fournis avec l'application :

| Module | Ce qu'il fait |
|---|---|
| S-mètre | niveau du signal à l'aiguille et en LED, mesure de la modulation |
| Mémoires | fréquences favorites, groupes, import et export CHIRP, scan des canaux et des TG DMR |
| Enregistreur audio | son écouté, en WAV |
| Capteurs 433 MHz | sondes météo et capteurs, avec `rtl_433` |
| Stéréo et RDS en FM | stéréo, nom de la station et texte RDS |

À installer d'un clic (**Modules → Ajouter des modules…**) :

| Module | Ce qu'il fait | À prévoir |
|---|---|---|
| ADS-B | avions sur 1 090 MHz, carte et tableau | |
| Décodeur AIS | navires sur 162 MHz, carte et tableau | |
| Décodeur APRS | stations et positions sur 144,800 MHz, carte | |
| Décodeur ACARS | messages des avions vers 131 MHz | |
| Décodeur FT8 / FT4 / FT2 | messages des radioamateurs | WSJT-X (`jt9`) ; Improved 3.1 pour le FT2 |
| Décodeur WSPR | balises de faible puissance, cycles de 2 minutes | WSJT-X (`wsprd`) |
| Décodeur RTTY | télétype, jusqu'à 12 émissions à la fois | |
| Décodeur PSK | PSK31 et modes voisins (BPSK31 à 500, QPSK31), jusqu'à 12 émissions à la fois | |
| Décodeur Olivia | Olivia 4/125 à 32/1000, lisible sous le bruit, jusqu'à 12 émissions à la fois | |
| Décodeur CW | morse par réseau de neurones ; moteur DeepCW en option | `outils/deepcw/installer.sh` pour DeepCW |
| Décodeur SSTV | images de l'ISS et des radioamateurs, galerie | |
| Fax météo (WEFAX) | cartes météo en ondes courtes | |
| Décodeur POCSAG | messagerie de pagers, dont DAPNET | |
| Tonalités CTCSS et DTMF | tonalité d'accès des relais, codes DTMF, 1 750 Hz | |
| Identification des stations | nom des stations en ondes courtes (base EiBi) | |
| Scanner de fréquences | cherche les signaux entre deux fréquences | |
| Enregistreur IQ | enregistre toute la bande reçue et la rejoue | place sur le disque |
| Pilotage rigctl | Gpredict, WSJT-X, fldigi règlent la fréquence | |
| Voix DMR | voix des appels, choix du slot et du groupe, journal | vocodeur intégré (Linux x86-64) |
| Vu-mètre égaliseur | son écouté, en colonnes de LED | |
| Sortie MQTT | niveau, fréquence et décodages vers Home Assistant, Node-RED, Grafana | un serveur MQTT (Mosquitto…) |

Les ondes courtes demandent une clé qui les reçoit (RTL-SDR Blog V4, échantillonnage direct) ou un convertisseur.
Le fonctionnement détaillé de chaque module est dans [docs/DETAILS.md](docs/DETAILS.md).

Le catalogue des modules est **signé** (Ed25519) : l'application vérifie la signature, l'adresse (`https://rtl-sdr.fr/`
seulement) et l'empreinte SHA-256 de chaque fichier avant de l'installer. **Installer depuis un fichier…** reste possible,
sous ta responsabilité.

## Écouter un IC-7300 : installer d'abord le serveur

SDR Modulaire ne se branche pas directement sur la radio. Il lit son son par le serveur d'**IC-7300 Scope**, à installer
d'abord.

1. Sur le PC relié à l'IC-7300 par USB (Linux), télécharge [IC-7300 Scope](https://github.com/F4HXN/ic7300-scope) et
   installe son serveur :

   ```bash
   sudo apt install git python3-serial python3-pyqt5 pulseaudio-utils
   sudo usermod -aG dialout $USER       # puis fermer et rouvrir la session
   git clone https://github.com/F4HXN/ic7300-scope.git ~/git/ic7300-scope
   cd ~/git/ic7300-scope && ./install-serveur.sh
   ```

   Garde le dossier `~/git/ic7300-scope` : le serveur y reste installé. Il démarre ensuite à chaque ouverture de session.
2. Dans SDR Modulaire : **Source → Gérer les sources… → Ajouter…**, type **Son réseau (PipeWire-Pulse)**. Adresse : l'IP de
   ce PC (`127.0.0.1` si c'est le même). Entrée son :

   ```
   alsa_input.usb-Burr-Brown_from_TI_USB_Audio_CODEC-00.iec958-stereo
   ```

3. **Tester la connexion**, **Enregistrer**, puis **Utiliser cette source** et **Démarrer**.

Les décodeurs qui lisent l'audio (CW, FT8, SSTV, WSPR…) reçoivent alors le son de la radio. C'est de la réception seule : la
fréquence et le mode se règlent sur la radio ou dans IC-7300 Scope.

Le son est partagé sans mot de passe (port 4713) : à garder sur un réseau de confiance, jamais ouvert sur Internet.

## Sortie MQTT

Ajoute le module **Sortie MQTT**, écris l'adresse du serveur (Mosquitto…), puis **Connecter**. Messages en JSON :

| Sujet | Contenu |
|---|---|
| `sdr/etat` | `en ligne` ou `hors ligne` |
| `sdr/recepteur` | fréquence et mode |
| `sdr/niveau` | niveau moyen et maximal, toutes les 10 s (réglable) |
| `sdr/decodage/<module>` | un message par décodage : `aprs`, `ais`, `adsb`, `ft`, `wspr`, `cw`, `capteurs433`… |

Le module envoie seulement, il n'accepte aucun ordre. Rien ne part avant le premier **Connecter**. Liste des champs et
exemple Telegraf pour InfluxDB et Grafana (pas encore essayé) : [docs/DETAILS.md](docs/DETAILS.md).

## Écrire un module

Un module est un seul fichier `.py`, à poser dans `~/.config/sdr-modulaire/modules/` :

```python
from sdrmod.modules import Module

class MonModule(Module):
    nom = "Mon module"
    description = "Ce qu'il fait."

    def demarrer(self):
        self.abonner("audio", self.sur_audio)    # désabonnement automatique au retrait

    def sur_audio(self, echantillons, taux):     # fil de traitement : rester rapide
        ...
```

Puis **Modules → Gérer les modules → Rescanner**. Un module qui échoue est retiré tout seul, la réception continue.
Guide complet, avec un texte prêt à donner à une IA : [MODULES.md](MODULES.md). Modèle à copier : `modules/_modele.py`.

## Organisation du code

```
sdrmod/                   application : moteur, traitement du signal, bus, modules
  sources/                matériels et sources de son
  demods/                 modes (un fichier par famille)
  ui/                     fenêtre, spectre, réglages, aide
modules/                  modules fournis
modules-a-telecharger/    modules du catalogue
appimage/                 construction de l'AppImage
outils/                   entraînement du décodeur CW, DeepCW, captures de l'aide, vocodeur DMR
tests/                    essais
web/                      SDR Web, la version navigateur
```

La source est lue dans un fil, traitée dans un autre, et publiée sur un bus (`iq`, `audio`, `niveau`, `vfo`) auquel les
modules s'abonnent. Les décodeurs y publient leurs messages (`decodage`).

## Essais

Chaque fichier de `tests/` se lance seul, sans clé ni écran, avec un dossier personnel provisoire :

```bash
HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen ~/.venv/sdrmod/bin/python -m tests.test_interface
```

## Licence

MIT, voir [LICENSE](LICENSE) : utilisation, modification et redistribution libres en gardant la mention de copyright.

Exceptions : `web/rtlsdr.js`, portage de librtlsdr, est sous GPL-2.0 ou ultérieure ; le vocodeur mbelib-neo embarqué dans `voix_dmr.py`
aussi ([ses sources](https://rtl-sdr.fr/sources/vocodeur-dmr-2.6.13.tar.gz)). DeepCW (`outils/deepcw/`) est sous sa propre licence MIT.
