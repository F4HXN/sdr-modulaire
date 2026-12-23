"""Textes de l'aide des modules : {nom du module : (à quoi ça sert, [étapes], remarque ou "")}."""

AIDE_MODULES = {
    "S-mètre": ("Montre la force du signal reçu, avec une aiguille et une barre de LED.", [
        "<b>Signal</b> : force du signal.", "<b>Modulation</b> : niveau de la voix ou du son transmis."], ""),
    "Mémoires": ("Garde tes fréquences favorites.", [
        "Règle la fréquence, puis clique sur <b>Ajouter</b>.",
        "<b>Double-clic</b> sur une ligne pour l'écouter.",
        "<b>Groupes…</b> range les mémoires ; la liste en haut choisit le groupe affiché.",
        "<b>Scan canaux</b> parcourt les mémoires cochées et s'arrête sur un signal ; <b>Marge</b> règle sa sensibilité.",
        "<b>Sauvegarder…</b> et <b>Importer…</b> : fichiers CSV compatibles CHIRP."], "Tout est enregistré tout seul."),
    "Capteurs 433 MHz": ("Affiche les sondes météo et télécommandes sans fil des environs.", [
        "Clique sur <b>Accorder sur 433,92 MHz</b>.", "Attends : beaucoup de sondes n'émettent qu'une fois par minute."],
        "Il faut le programme rtl_433. Réception arrêtée, ce module écoute la clé lui-même et la rend dès que tu "
        "cliques sur Démarrer."),
    "Stéréo et RDS en FM": ("Radios FM en stéréo, avec le nom de la station et le texte RDS.", [
        "Règle la fréquence d'une radio FM.", "Clique sur <b>Passer en WFM</b>.",
        "Coche <b>Écouter sur la sortie stéréo</b>."], ""),
    "Enregistreur audio": ("Enregistre le son que tu entends dans un fichier WAV.", [], ""),
    "ADS-B (avions)": ("Montre les avions reçus sur 1090 MHz : vol, altitude, vitesse et position.", [
        "Clique sur <b>Accorder sur 1090 MHz</b> : fréquence, gain et échantillonnage se règlent seuls.",
        "Clique sur <b>Ouvrir la carte</b>.",
        "Sur la carte : <b>molette</b> pour zoomer, glisser pour se déplacer, liste en haut à droite pour le fond de carte."],
        "Il faut une antenne pour 1090 MHz (brin d'environ 6,5 cm), dehors ou près d'une fenêtre."),
    "Décodeur AIS (navires)": ("Montre les bateaux reçus : nom, vitesse, route et destination.", [
        "Clique sur <b>Accorder</b>.", "Clique sur <b>Carte</b> ; la <b>molette</b> zoome."],
        "Portée : quelques dizaines de kilomètres de la côte, selon l'antenne."),
    "Décodeur APRS": ("Trames et positions des radioamateurs sur 144,800 MHz.", [
        "Clique sur <b>Accorder</b>.", "Les trames s'affichent dans la liste.",
        "<b>Carte</b> montre les stations ; la <b>molette</b> zoome."],
        "Si « SATURATION » s'affiche, baisse le gain RF."),
    "Décodeur ACARS": ("Messages écrits échangés entre les avions et le sol, vers 131 MHz.", [
        "Choisis les fréquences, puis clique sur <b>Accorder</b>.", "Les messages s'ajoutent à la liste."], ""),
    "Décodeur CW": ("Traduit le Morse en texte.", [
        "Clique sur <b>Mode CW</b> et ouvre le squelch.", "Clique sur le signal Morse dans le spectre.",
        "Choisis le décodeur : <b>DeepCW</b> (le plus précis) ou <b>Intégré</b> (plus léger)."],
        "Le texte arrive avec quelques secondes de retard."),
    "Décodeur FT8 / FT4 / FT2": ("Messages numériques très courts des radioamateurs.", [
        "Choisis le mode, <b>FT8</b> le plus souvent.", "Choisis la <b>bande</b> : le récepteur se règle seul en USB.",
        "Attends la fin d'un créneau : 15 secondes en FT8."],
        "Il faut WSJT-X installé et un PC à l'heure exacte. Ondes courtes : clé ou convertisseur qui les reçoit."),
    "Décodeur WSPR": ("Balises de faible puissance, pour voir jusqu'où porte la radio.", [
        "Choisis la <b>bande</b> : la réception démarre et se règle seule.", "Écris ton <b>locator</b> pour avoir les distances.",
        "Attends : la <b>barre du cycle</b> avance pendant 2 minutes. Verte, elle reçoit ; ambre, elle décode ; bleue, "
        "elle attend le prochain cycle."], "Il faut WSJT-X installé et un PC à l'heure exacte."),
    "Décodeur RTTY": ("Télétype : textes des radioamateurs et bulletins météo.", [
        "Choisis un préréglage, puis clique sur <b>Accorder</b>.", "Texte illisible ? Essaie <b>Inverser</b>.",
        "<b>Réception multicanal</b> décode plusieurs émissions à la fois."], ""),
    "Décodeur PSK": ("Textes tapés au clavier par les radioamateurs, en PSK31.", [
        "Choisis une fréquence dans <b>Prérégler une fréquence…</b> : le récepteur se règle seul en USB.",
        "Laisse <b>BPSK31</b>, de loin le plus courant.", "Le texte de l'émission la plus nette s'affiche en bas. "
        "Pour en suivre une autre, clique sur sa <b>ligne</b> ou sur le <b>spectre</b>.",
        "<b>Accord auto</b> cherche une autre émission quand la tienne s'arrête."],
        "Ondes courtes : clé ou convertisseur qui les reçoit. Le 20 m (14,070 MHz) est le plus actif en journée."),
    "Décodeur Olivia": ("Textes des radioamateurs, lisibles même quand on n'entend presque rien.", [
        "Choisis une fréquence dans <b>Prérégler une fréquence…</b> : le récepteur se règle seul en USB, dans le mode habituel.",
        "Le <b>mode</b> (8/250…) doit être le même que celui de l'émetteur : si rien ne sort sur un signal, essaie les autres.",
        "Patiente : le texte arrive par paquets, 2 à 5 lettres toutes les 1 à 2 secondes.",
        "Pour suivre une autre émission, clique sur sa <b>ligne</b> ou sur le <b>spectre</b>."],
        "Ondes courtes : clé ou convertisseur qui les reçoit. Olivia est peu utilisé : il faut parfois attendre."),
    "Décodeur POCSAG": ("Messages des bipeurs (radiomessagerie).", [
        "Accorde-toi sur la fréquence du réseau.", "La vitesse est reconnue toute seule."], ""),
    "Décodeur SSTV": ("Reçoit des images envoyées par radio.", [
        "Choisis une fréquence dans <b>Prérégler une fréquence…</b>.",
        "Attends une émission : l'image se dessine toute seule, même si elle est déjà commencée.",
        "<b>Garder l'image</b> l'enregistre avant la fin ; <b>Abandonner</b> l'efface et attend la suivante.",
        "Image pleine de grain ? Coche <b>Filtre de bruit</b>.",
        "En bas, les images reçues : <b>double-clic</b> pour ouvrir ; un clic pour choisir, puis <b>Copier</b> ou "
        "<b>Corbeille</b>.",
        "<b>Changer</b> choisit le dossier des images ; <b>Habituel</b> revient au dossier de départ."],
        "Rien ne démarre ? Choisis le mode, puis <b>Démarrer</b>."),
    "Fax météo (WEFAX)": ("Cartes météo envoyées en ondes courtes.", [
        "Choisis la station : la réception démarre et s'accorde toute seule.", "La carte se dessine ligne par ligne, en une dizaine de minutes.",
        "Carte déjà commencée ? Clique sur <b>Démarrer</b>."],
        "Marche avec une radio reliée par le son, une clé ou un convertisseur qui reçoit les ondes courtes."),
    "Voix DMR": ("Fait entendre la voix des appels DMR (relais et hotspots).", [
        "Accorde-toi sur la fréquence du relais ou du hotspot.", "Choisis le <b>slot</b> et le <b>groupe</b> (TG), ou <b>Tous</b>.",
        "<b>Double-clic</b> sur un groupe du journal pour l'écouter."],
        "Les appels chiffrés restent muets. Le vocodeur est intégré."),
    "Tonalités CTCSS et DTMF": ("Trouve la tonalité d'accès d'un relais et les codes DTMF.", [
        "Accorde-toi sur le relais.", "Attends qu'une station parle : la tonalité s'affiche en 2 secondes environ."], ""),
    "Scanner de fréquences": ("Cherche des signaux entre deux fréquences.", [
        "Écris le début, la fin et le pas.", "Clique sur <b>▶ Scanner</b> : il s'arrête sur un signal.",
        "<b>Passer</b> continue ; <b>Ignorer</b> saute cette fréquence à l'avenir."], ""),
    "Enregistreur IQ": ("Enregistre toute la bande reçue pour la réécouter plus tard.", [
        "Clique sur <b>● Enregistrer</b>, puis à nouveau pour arrêter.",
        "<b>Rejouer un fichier…</b> : tu peux alors écouter n'importe quelle station de l'enregistrement.",
        "<b>Revenir à la clé</b> quand tu as fini."], "Les fichiers sont très gros."),
    "Identification des stations (EiBi)": ("Donne le nom de la radio en ondes courtes que tu écoutes.", [
        "Accorde-toi sur une radio : son nom, sa langue et sa zone s'affichent."], "D'après les horaires de la base EiBi."),
    "Pilotage rigctl (Gpredict)": ("Laisse un autre logiciel régler la fréquence (satellites avec Gpredict).", [
        "Dans Gpredict : hôte <b>localhost</b>, port <b>4532</b>, type « RX only ».", "Clique sur <b>Engage</b> dans Gpredict.",
        "<b>Suspendre le pilotage</b> te rend la main."], ""),
    "Sortie MQTT": ("Envoie le niveau, la fréquence et les décodages vers un serveur MQTT (Home Assistant, Node-RED, Grafana).", [
        "Écris l'adresse du <b>serveur</b>, et l'utilisateur et le mot de passe s'il en demande.",
        "Clique sur <b>Connecter</b> : la connexion reprend seule aux prochains démarrages.",
        "Active les décodeurs voulus : chaque message part sous <b>sdr/decodage/…</b>."],
        "Il faut un serveur MQTT sur le réseau, par exemple Mosquitto. Le module n'accepte aucun ordre."),
    "Vu-mètre égaliseur": ("Montre le son en colonnes de LED, comme une chaîne hi-fi.", [
        "Choisis le nombre de <b>bandes</b>.", "<b>Reflet</b> ajoute ou enlève le reflet au sol."], ""),
}
