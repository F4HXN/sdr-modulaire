# Modules à télécharger

Ces modules ne sont **pas** chargés automatiquement par SDR Modulaire. Le plus simple : dans l'application,
**Modules → Ajouter des modules…**, puis **Installer**. À la main :

1. copiez le fichier dans `~/.config/sdr-modulaire/modules/` ;
2. dans l'application : **Modules → Gérer les modules → Rescanner les dossiers**, puis cochez-le.

Ils sont aussi téléchargeables sur <https://rtl-sdr.fr/sdr-modulaire.html#modules-a-venir>.

Le catalogue lu par l'application (`https://rtl-sdr.fr/catalogue-modules.json`) est signé en Ed25519 :
l'application refuse d'installer si la signature ne correspond pas à la clé publique qu'elle contient,
si l'adresse de téléchargement sort de `https://rtl-sdr.fr/`, ou si l'empreinte SHA-256 d'un module diffère.
Toute modification d'un module impose donc de régénérer puis de resigner le catalogue (c'est fait
par le script de déploiement du site).

| Fichier   | Ce qu'il fait |
|-----------|---------------|
| `adsb.py` | avions sur 1090 MHz (2,4 MS/s, gain maximal) : carte radar mondiale et tableau dans une fenêtre séparée |
| `scanner_frequences.py` | balaie une plage début–fin avec un pas, s'arrête sur un signal qui dépasse le bruit estimé, se cale au milieu des stations larges (WFM) |
| `sstv.py` | décodeur SSTV : Martin, Scottie, Robot, PD (ISS en PD120 sur 145,800 MHz NFM) ; mode reconnu par le VIS, image calée sur les tops de synchro, PNG enregistrés |
| `pilotage_rigctl.py` | serveur rigctld local (port 4532, IPv4 et IPv6, connexions locales seulement) : Gpredict suit les satellites (Doppler), WSJT-X, fldigi… pilotent fréquence et mode |
| `decodeur_cw.py` | décode le Morse par réseau de neurones (CNN + GRU + CTC), 10 à 42 WPM, robuste au bruit et au QSB ; texte avec ~4,5 s de retard. Mode CW, squelch ouvert. Entraînement : `outils/decodeur_cw/` |
| `decodeur_rtty.py` | télétype RTTY (Baudot ITA2) depuis l'audio USB ou LSB : 45,45 Bd / 170 Hz des radioamateurs, 50 Bd / 450 ou 85 Hz du DWD ; filtres adaptés, correction automatique du seuil, « Accorder » sur le spectre, AFC, « Inverser », journal. Test : `tests/test_decodeur_rtty.py` (numpy seul) |
| `decodeur_psk.py` | PSK31 et modes voisins (BPSK31, 63, 125, 250, 500, QPSK31) depuis l'audio USB ou LSB : accord automatique, jusqu'à 12 émissions à la fois, fréquences préréglées du 160 m au 6 m, journal. Test : `tests/test_decodeur_psk.py` (numpy et scipy) |
| `decodeur_olivia.py` | Olivia (4/125, 4/250, 8/250, 8/500, 16/500, 16/1000, 32/1000) depuis l'audio USB ou LSB, lisible même quand le signal est inaudible : accord automatique, jusqu'à 12 émissions à la fois, fréquences préréglées du 160 m au 10 m, journal. Test : `tests/test_decodeur_olivia.py` (numpy et scipy) |
| `decodeur_aprs.py` | trames APRS (AFSK 1200, AX.25) décodées sans logiciel externe, sur 144,800 MHz extrait des IQ même si le VFO écoute ailleurs ; alerte de saturation |
| `decodeur_ft.py` | messages FT8, FT4 et FT2 reçus en USB, décodés par `jt9` sur les créneaux UTC de 15 s, 7,5 s ou 3,75 s (FT2 : `jt9` de WSJT-X Improved 3.1, reconnu sans l'exécuter) ; liste des bandes (160 m à 70 cm) qui accorde en USB sur la fréquence d'appel ; horloge synchronisée requise |
| `decodeur_wspr.py` | balises WSPR reçues en USB, décodées par `wsprd` (WSJT-X) sur les cycles UTC de 2 min (minutes paires) : indicatif, locator, puissance, S/B, dérive, distance depuis le locator de la station ; liste des bandes (2200 m à 70 cm) qui accorde en USB ; journal CSV mensuel ; horloge synchronisée requise |
| `voix_dmr.py` | voix des appels DMR (relais et direct) sur la fréquence du VFO : slot et TG écoutés, volume, timbre, son du récepteur coupé pendant l'écoute ; journal des appels, fiche RadioID.net d'un clic. Vocodeur intégré pour Linux x86-64 (mbelib-neo, GPL) |
| `decodeur_ais.py` | navires (AIS) sur 161,975 et 162,025 MHz décodés ensemble : nom, MMSI, position, vitesse, route, type, destination ; carte et tableau ; stations côtières et aides à la navigation |
| `fax_meteo.py` | fax météo (WEFAX) en ondes courtes : stations préenregistrées (DWD, Northwood, Athènes, Boston), départ et arrêt automatiques, phasage (bord gauche, pente), PNG enregistrés |
| `decodeur_acars.py` | messages ACARS (VHF AM) sans logiciel externe : listes de fréquences préenregistrées (Europe, Amérique du Nord, Japon, Asie) décodées ensemble, immatriculation, vol, label, texte ; CRC et correction d'erreurs |
| `enregistreur_iq.py` | enregistre toute la bande reçue (WAV IQ 8 bits à la SDR#, bloc `auxi`) et la rejoue à la place de la clé pour démoduler après coup ; lit aussi WAV 16/32 bits, SigMF et gqrx |
| `tonalites.py` | sous-porteuse CTCSS d'accès d'un relais (tonalité normalisée, fréquence mesurée, déviation, durée), codes DTMF et tonalité 1750 Hz, sur la fréquence du VFO quel que soit le mode ; journal horodaté |
| `sortie_mqtt.py` | envoie le niveau, la fréquence et les décodages des modules actifs vers un serveur MQTT (JSON) : Home Assistant, Node-RED, InfluxDB, Grafana ; client MQTT compris, TLS au choix |
| `vumetre.py` | vu-mètre égaliseur à LED : l'audio en 8 à 32 bandes (échelle logarithmique jusqu'à 3,2, 5 ou 16 kHz selon le mode), colonnes vertes, jaunes et rouges avec crête et reflet, colonne VU du niveau global ; fenêtre « Agrandir » |
