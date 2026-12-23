# Fonctionnement détaillé

Complément du [README](../README.md) : les sources de réception, puis chaque module.

## Sources

- **Gestion des sources** (menu Source → Gérer les sources…) : les clés RTL-SDR branchées sont trouvées toutes seules (fabricant, produit, numéro de série, position USB) ; les autres sources sont nommées et se créent, se modifient et se suppriment (**Ajouter…**, **Modifier…** ou double-clic, **Supprimer**) : **RTL-SDR distante (rtl_tcp)** (clé d'un autre PC qui lance `rtl_tcp -a 0.0.0.0`, adresse `machine[:port]`, gain, PPM, bias-T et échantillonnage direct transmis), son du PC (entrée au choix), **son réseau** (le son d'un autre PC par PipeWire-Pulse TCP 4713, sans pilotage), **fichier audio** (WAV de tout taux rejoué en boucle à 48 kHz pour les décodeurs) ; « Tester la connexion » pour les sources réseau. La relecture d'un fichier IQ reste dans le module Enregistreur IQ ; plusieurs du même type possibles (deux serveurs rtl_tcp…). Source en service en vert, **Utiliser cette source**, **▶ Démarrer la source** / **■ Arrêter la source**. Le menu Source liste les mêmes sources pour un choix rapide ; les anciens réglages (serveur, compte SSH, entrée son) deviennent des sources nommées au premier lancement
- Sources de son déjà démodulé (menu Source) : **Son du PC**, une entrée son au choix dans une liste (carte son, codec USB d'un transceiver…), ou **Son réseau**, le son d'un autre PC (PipeWire-Pulse TCP 4713). Pas de démodulation : spectre du son de 0 à 3, 4, 6, 12 ou 24 kHz, et les modules (CW, SSTV, FT8, fax…) reçoivent ce son.

## Modules

Fournis avec l'application : S-mètre (cadran à aiguille et barre de LED, comme dans SDR Web), Mémoires, Enregistreur audio (WAV),
Capteurs 433 MHz, Stéréo et RDS en FM.

Le module **Mémoires** gère les fréquences favorites : tableau numéroté, trié par nom (« Relais 2 » avant
« Relais 10 »), recherche, groupes, ajout / modification / suppression, double-clic pour
écouter. Tout est enregistré automatiquement ; « Sauvegarder… » écrit un CSV compatible CHIRP
(ou un JSON) et « Importer… » relit ces fichiers, ceux de CHIRP et ceux de SDR Web.
Groupes : bouton **Groupes…** (créer, même vide, renommer — ses mémoires suivent, un nom déjà pris réunit les deux —,
supprimer — ses mémoires restent, sans groupe —, monter / descendre), clic droit sur la sélection pour la ranger dans un
groupe (ou un nouveau, ou sans groupe), filtre « Sans groupe ». Ordre et groupes vides gardés dans `groupes.json`.
Mode **DMR** : une mémoire DMR garde aussi le slot et le TG ; rappelée, elle règle le récepteur en NFM et active
le module Voix DMR sur ce slot et ce TG (ajoutée pendant une écoute DMR, elle reprend le slot et le TG en cours).
Scans (comme dans SDR Web) : une case devant chaque mémoire, cochée par défaut. **Scan canaux** parcourt les
mémoires cochées autres que DMR (0,35 s chacune), s'arrête quand le niveau dépasse le bruit mesuré de la marge
réglable (10 dB par défaut) et reprend 3 s après la fin du signal. **Scan TG** parcourt les fréquences des mémoires
DMR cochées (2 s chacune) en faisant écouter à Voix DMR tous leurs TG à la fois, et reste sur un appel entendu puis
3 s encore. Les scans ne parcourent que les mémoires affichées (groupe choisi, recherche) ; la liste suit le scan
(fréquence écoutée en cyan, appel entendu en vert) et le canal s'affiche à côté de la fréquence.

À télécharger (Modules → Ajouter des modules…) :

- **ADS-B** : avions sur 1090 MHz, carte (fond radar ou OpenStreetMap, OSM France, relief OpenTopoMap, OSM sombre, au choix) et tableau ;
- **Scanner de fréquences** : plage début–fin avec un pas, seuil relatif au bruit, en boucle ;
  se cale au milieu des stations plus larges que le pas (WFM) ;
- **Décodeur SSTV** : images Martin M1/M2, Scottie S1/S2/DX, Robot 36/72, PD50 à PD290 (l'ISS émet en
  PD120 sur 145,800 MHz NFM ; en HF : 14,230 · 21,340 · 28,680 MHz USB). Nouveau décodeur depuis le
  23/12/2026 : en-tête VIS reconnu jusqu'à ± 350 Hz d'écart d'accord, image déjà commencée reprise toute seule
  (quatre tops de ligne réguliers) ou à la main (mode puis « Démarrer »), filtre de bruit réglé sur le bruit mesuré.
  Galerie des images reçues (ouvrir, copier, corbeille), dossier au choix (`~/.config/sdr-modulaire/donnees/sstv/`
  d'origine) ; liste de fréquences préréglées qui accorde dans le bon mode (ISS, 2 m, 6 m, 10 à 80 m en USB/LSB),
  icône de la barre de titre pour l'image en grand. Tests : `tests/test_sstv.py`, `tests/test_sstv_module.py`.
  Aussi dans SDR Web (`web/sstv.js`, décodeur d'origine, sans ces ajouts).
- **Pilotage rigctl** : serveur compatible rigctld sur `localhost:4532` (IPv4 `127.0.0.1` et IPv6 `::1`,
  connexions locales seulement) : Gpredict corrige le Doppler des satellites, WSJT-X, fldigi… règlent
  fréquence et mode. Dans Gpredict : radio « RX only », hôte localhost, port 4532, puis « Engage ».
- **Décodeur CW** : Morse décodé par un réseau de neurones (CNN + GRU bidirectionnel + CTC, poids
  embarqués, numpy seul), 10 à 42 WPM, robuste au bruit, au QSB et à la manipulation manuelle ; texte
  avec ~4,5 s de retard. Mode CW, squelch ouvert. Entraînement : `outils/decodeur_cw/` ; aussi dans SDR Web
  (`web/cw.js`, poids `web/cw-poids.bin` exportés par `outils/decodeur_cw/exporter_web.py`) ;
- **Décodeur APRS** : trames AFSK 1200 bauds décodées sans logiciel externe (plus besoin de Dire Wolf),
  sur 144,800 MHz (ou 144,390, ou l'ISS 145,825) extrait des IQ, même si le VFO écoute ailleurs ; alerte
  de saturation. Sur les 100 trames bruitées de `gen_packets -n 100` : 72 décodées (Dire Wolf : 70).
  Carte des stations comme pour l'ADS-B (positions non compressées, compressées, Mic-E, objets, items).
  Aussi dans SDR Web (`web/aprs.js`, même algorithme, mêmes trames).
- **Décodeur FT8 / FT4 / FT2** : messages FT8 (créneaux de 15 s), FT4 (7,5 s) et FT2 (3,75 s, mode
  expérimental) reçus en USB, décodés par `jt9` de WSJT-X (`sudo apt install wsjtx`). Le FT2 demande le `jt9`
  de WSJT-X Improved 3.1 ou plus récent (option `-2`) : le module le cherche dans `$SDRMOD_JT9_FT2`, le PATH,
  `~/.local/lib/wsjtx-improved/` et `/usr/bin`, et le reconnaît en lisant le fichier sans l'exécuter.
  Horloge synchronisée (NTP) requise. Liste « Bande » : 160 m à 70 cm, fréquences d'appel de WSJT-X
  (FT2 : table provisoire de WSJT-X Improved, 160 m à 2 m sauf 80 m en Région 1), accord en USB d'un clic
  (clé qui reçoit la HF ou convertisseur). Test : `python3 -m tests.test_decodeur_ft`.
  Aussi dans SDR Web (`web/ft8-worker.js`, moteur ft8_lib compilé en WebAssembly dans `web/ft8-lib/`).
- **Décodeur WSPR** : balises WSPR reçues en USB, décodées par `wsprd` de WSJT-X sur les cycles de 2 min
  (114 s enregistrées à partir de chaque minute paire UTC). Tableau : heure, S/B, Δt, fréquence, dérive, indicatif,
  locator, puissance, et distance si « Mon locator » est rempli. Liste « Bande » : 2200 m à 70 cm, fréquences d'accord
  de WSJT-X, accord en USB d'un clic. Mode « Profond » (`wsprd -d`). Journal CSV par mois dans le dossier du module. Responsive : boutons
  repliés sur plusieurs lignes, colonnes secondaires (dérive, Δt, dBm, fréquence, km) masquées quand la place manque,
  largeur partagée entre les colonnes ; agrandi par l'icône de sa barre de titre, le texte suit la taille de la fenêtre.
  Test : `tests/test_decodeur_wspr.py`.
- **Voix DMR** : la voix des appels DMR (relais et direct) sur la fréquence du VFO, quel que soit le mode, avec le
  décodeur du Récepteur DMR (burst A suivi à ±8 symboles : pas de coupures). Choix du slot et du groupe (TG) écoutés,
  volume, timbre (Clair, Normal, Doux, Très doux) ; le son du récepteur est coupé (bouton Muet) pendant l'écoute et
  rétabli au retrait du module. Journal des appels (slot, CC, TG, ID, alias, durée, écouté / filtré / chiffré) ;
  clic sur l'ID ou l'alias : fiche RadioID.net, double-clic sur un groupe : écouter ce TG. Appels chiffrés muets.
  Vocodeur AMBE+2 intégré pour Linux x86-64 (mbelib-neo 2.6.13, GPL ; recette dans `outils/vocodeur_dmr/`) ; une
  `libmbe-neo.so` placée dans `~/.config/sdr-modulaire/lib/` passe avant, la libmbe du système sert à défaut. Essayé sur un hotspot (TG 91) : 45 s de voix sur 60 s, aucune trame en erreur, ~20 % d'un cœur.
- **Correction PPM** (intégrée à l'application depuis le 12/12/2026, ce n'est plus un module : en bas du panneau Réglages,
  cadre « Erreur de la clé », bouton repliable « Mesurer l'erreur de la clé », la mesure ne tourne que volet ouvert) :
  mesure l'erreur de fréquence de la clé et la corrige.
  *Sur la fréquence écoutée* : écart d'un émetteur dont la fréquence est connue (relais, balise, hotspot bien réglé),
  mesuré pendant qu'il dépasse de 10 dB le bruit voisin, en Hz et en ppm ; « Corriger » applique le réglage. C'est le plus
  juste pour la bande écoutée (avec un tuner FC0013, l'erreur change avec la fréquence). *Test 4G* : la clé passe ~1 s
  sur cinq canaux 4G (768 à 816 MHz, 1,92 MS/s), l'écart est lu sur le préfixe cyclique des symboles, puis fréquence,
  mode, taux et gain sont rétablis ; « Appliquer » règle la clé. Le repli à 15 kHz près est levé par l'accord des relais
  (juste même avec une clé à plus de 9 ppm du réglage). Essayé sur une NESDR SMArt v5 : -10,3 ppm, cinq relais à 0,2 ppm près.
- **Tonalités CTCSS et DTMF** (relais VHF / UHF) : sur la fréquence du VFO, quel que soit le mode, la sous-porteuse
  CTCSS d'accès d'un relais (tonalité normalisée parmi les 52, fréquence mesurée au centième de hertz, déviation,
  durée), les codes DTMF entendus (regroupés en séquences) et la tonalité 1750 Hz d'ouverture des relais.
  CTCSS par DFT sur 2 s avec interpolation (150,0 / 151,4 et 156,7 / 157,7 Hz bien séparés), DTMF par Goertzel.
  Fonctionne jusqu'à ~5 dB de C/N sur les signaux de `tests/test_tonalites.py`.
  Aussi dans SDR Web (`web/tonalites.js`, même algorithme, mêmes résultats).
- **Décodeur AIS (navires)** : 161,975 et 162,025 MHz décodés ensemble, quel que soit le mode du VFO, sans logiciel
  externe. Positions (classes A et B), identité et voyage (nom, indicatif, type de navire, dimensions, destination),
  stations côtières et aides à la navigation ; carte (navires orientés selon leur route, vecteur vitesse sur 6 min,
  couleur selon le type) et tableau trié par distance. GMSK 9 600 bauds : composante continue par moyenne centrée
  (décalage de la clé affiché), trois seuils, horloge bit recalée sur les passages par zéro ; HDLC et CRC comme l'APRS.
  Lecture des champs vérifiée sur les exemples de la documentation de gpsd ; sur un banc de 40 salves avec ±1,5 kHz de
  décalage : toutes jusqu'à 15 dB de C/N, ~3/4 à 13 dB. Aussi dans SDR Web (`web/ais.js`, mêmes résultats).
- **Fax météo (WEFAX)** (ondes courtes) : cartes des stations météo (DWD Pinneberg 3 855 · 7 880 · 13 882,5 kHz,
  Northwood, Athènes, Boston), choisies dans une liste (ou VFO en USB + 1,9 kHz).
  Le module extrait le canal de la station dans les IQ (mode du VFO indifférent), attend le signal de départ, cale le
  bord gauche et la pente sur le phasage, trace la carte et l'enregistre en PNG au signal d'arrêt. Démarrage à la main,
  clic sur le bord gauche, pente réglable, inversion (LSB). Choisir une station démarre la réception et accorde aussitôt (USB
  1,9 kHz sous la fréquence annoncée). Avec le son du PC (radio réglée à la main), la station est prise dans le son, en USB.
  Radio reliée par le son, clé qui reçoit la HF (V4, échantillonnage direct) ou convertisseur. Aussi dans SDR Web (`web/fax-meteo.js`, même carte).
- **Décodeur ACARS** (VHF AM, 131 MHz) : messages des avions et des stations sol, sans logiciel externe. Liste de
  fréquences préenregistrées (Europe 131,525 · 131,725 · 131,825 MHz, Amérique du Nord, Japon, Asie, ou fréquence du
  VFO) : toutes celles qui tiennent dans la bande reçue sont décodées en même temps, quel que soit le mode ; bouton
  « Accorder ». Affiche sens (↓ avion vers sol, ↑ sol vers avion), immatriculation, vol, label et sa signification,
  numéro de message, texte. Démodulation MSK cohérente (2 400 bauds), CRC-16, correction de 1 à 3 caractères de
  parité fausse ou de deux bits d'un caractère. Testé sur des signaux synthétiques construits comme l'inverse exact
  du démodulateur d'acarsdec (MSK vérifiée : enveloppe constante, 1 200 / 2 400 Hz) ; pas encore sur l'air.
  Aussi dans SDR Web (`web/acars.js`, mêmes messages sur le même signal).
- **Enregistreur IQ** (toute la bande reçue) : enregistre les échantillons IQ au taux de la clé dans un WAV deux canaux
  8 bits (2 octets par échantillon : 288 Mo par minute à 2,4 MS/s), nommé et marqué comme ceux de SDR# / HDSDR
  (fréquence centrale et heure UTC dans le bloc `auxi`), donc lisible par SDR#, HDSDR, SDR++. Nouveau fichier si
  le centre ou le taux change, ou près de 4 Go ; arrêt si le disque passe sous 1 Go libre. **Relecture** : le
  module remplace la clé par l'enregistrement, à vitesse réelle, au taux et au centre du fichier (position réglable,
  en boucle ou non) ; on s'accorde n'importe où dans la bande et tous les modules marchent comme en direct.
  Lit aussi les WAV IQ 16 bits et flottants, SigMF (cu8, ci8, ci16_le, cf32_le) et les fichiers bruts de gqrx.
  Aussi dans SDR Web (`web/enregistreur-iq.js` : même format de fichier, enregistrement dans un dossier choisi
  sous Chrome, relecture des WAV 8 et 16 bits).
- **Décodeur RTTY** : télétype Baudot depuis l'audio USB ou LSB (45,45 Bd / 170 Hz des radioamateurs, 50 Bd / 450 ou 85 Hz du
  DWD). Filtres adaptés, seuil suivi séparément sur chaque tonalité, contrôle d'alternance contre le texte au hasard.
  Réception multicanal : jusqu'à 12 émissions, une ligne chacune. Aussi dans SDR Web (`web/rtty.js`).
- **Décodeur PSK** : BPSK31, 63, 125, 250, 500 et QPSK31 depuis l'audio USB ou LSB. Horloge des symboles prise sur les creux
  d'énergie, phase différentielle, Viterbi en QPSK, Varicode ; texte seulement si la phase est cohérente. Une recherche toutes les
  1,5 s trouve les émissions entre 200 et 3 000 Hz : jusqu'à 12 lignes, et accord automatique sur la plus nette. Aussi dans SDR Web.
- **Décodeur Olivia** : 4/125, 4/250, 8/250, 8/500, 16/500, 16/1000 et 32/1000 depuis l'audio USB ou LSB. Énergie de chaque
  tonalité mesurée quatre fois par symbole, bits souples, corrélation aux 64 fonctions de Walsh pour chaque calage possible :
  texte complet jusqu'à −12 dB environ (bruit dans 2 500 Hz). Le mode se choisit à la main. Une recherche toutes les 2,3 s
  trouve les émissions de ce mode : jusqu'à 12 lignes, et accord automatique sur la plus nette. Aussi dans SDR Web.
- **Décodeur POCSAG** : pagers à 512, 1 200 et 2 400 bauds, débit reconnu sur le préambule, correction BCH(31,21), messages
  numériques et texte. Comparé à `multimon-ng`. Aussi dans SDR Web (`web/pocsag.js`).
- **Identification des stations (EiBi)** : station, langue et zone cible d'après la fréquence et l'heure UTC. La base est
  gardée sur le disque et rafraîchie tous les 10 jours. Aussi dans SDR Web (`web/eibi.js`).
- **Vu-mètre égaliseur** : 8 à 32 bandes en colonnes de LED, crête maintenue, échelle automatique. Aussi dans SDR Web.
- **Sortie MQTT** : envoie vers un serveur MQTT (Mosquitto…) le niveau, la fréquence et les décodages des modules actifs,
  en JSON horodaté (UTC). Rien ne part avant « Connecter » ; ensuite la connexion reprend seule, y compris au démarrage
  suivant. Émission seulement : aucun ordre n'est accepté. Client MQTT 3.1.1 dans le module (qualité de service 0, TLS,
  utilisateur et mot de passe), sans dépendance. Serveur coupé : les 1000 derniers messages attendent la reconnexion.
  Réglages, mot de passe compris, dans `~/.config/sdr-modulaire/donnees/sortie_mqtt/reglages.json`, lisible par
  l'utilisateur seul. Pas dans SDR Web.

  | Sujet | Contenu |
  |---|---|
  | `sdr/etat` | `en ligne` ou `hors ligne` (retenu, testament MQTT) |
  | `sdr/recepteur` | `frequence` (Hz), `mode` (retenu) |
  | `sdr/niveau` | `niveau_dbfs`, `maximum_dbfs`, toutes les 10 s au départ |
  | `sdr/decodage/<module>` | `aprs`, `ais`, `adsb`, `acars`, `pocsag`, `ft`, `wspr`, `cw`, `rtty`, `psk`, `olivia`, `tonalites`, `voix_dmr`, `sstv`, `capteurs433`, `rds` |

  CW, RTTY, PSK et Olivia : une ligne par message (4 s de silence, ou 200 caractères). ADS-B : l'état de chaque avion toutes les 10 s.
  SSTV : le mode et la taille, sans l'image. Pas de message pour le fax météo.
  Les décodeurs publient sur le bus, sujet `decodage` : un nouveau module qui le fait est envoyé sans rien changer.
  Essais : `tests/test_sortie_mqtt.py` (vrai Mosquitto, par Docker), `tests/test_decodages_bus.py` (12 décodeurs), `tests/test_decodeur_wspr.py`.

  Vers InfluxDB puis Grafana, avec Telegraf (exemple pas encore essayé) :

  ```toml
  [[inputs.mqtt_consumer]]
    servers = ["tcp://localhost:1883"]
    topics = ["sdr/niveau", "sdr/decodage/#"]
    data_format = "json"
    json_time_key = "horodatage"
    json_time_format = "2006-01-02T15:04:05.000Z07:00"
    tag_keys = ["module", "mode"]
    json_string_fields = ["message", "resume", "trame", "texte", "source", "indicatif"]
  ```
