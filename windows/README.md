# SDR Modulaire pour Windows (10 et 11, 64 bits)

`./windows/construire.sh dossier-de-sortie` fabrique `SDR-Modulaire-<version>-Setup.exe` depuis Linux, avec Docker.
Tout est dedans : Python, Qt, NumPy, pilote RTL-SDR Blog, `rtl_433.exe`, `jt9` et `wsprd`, DeepCW, Zadig.
Installation pour l'utilisateur courant, sans droits d'administrateur (sauf le pilote USB, posé par Zadig).

- `SDR-Modulaire.exe` lance `app/lanceur.py`. Journal : `%USERPROFILE%\.config\sdr-modulaire\journal.txt`.
- Contrôle : `python\python.exe -I -X utf8 app\lanceur.py --auto-controle`
- Mise à jour : `sdrmod/ui/mise_a_jour.py` lit `https://rtl-sdr.fr/version-windows.json` (signé) ; l'installateur est relancé avec `/MAJ`.
  À chaque version : changer `__version__`, construire, publier, signer.
- Pas encore portés : Voix DMR (vocodeur), son réseau.
