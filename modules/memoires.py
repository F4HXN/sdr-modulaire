"""Mémoires : gestion des fréquences favorites.

Tableau trié par nom, « Relais 2 » avant « Relais 10 » (CH : numéro de la mémoire), recherche, groupes,
ajout / modification / suppression, double-clic pour rappeler. Mode « DMR » : slot et TG en plus ;
le rappel règle le récepteur en NFM et active le module Voix DMR sur ce slot et ce TG. Sauvegarde automatique dans
memoires.json à chaque changement. Scans, comme dans SDR Web (ils remplacent l'ancien Scanner de mémoires) :
une case devant chaque mémoire (cochée par défaut) ; « Scan canaux » parcourt les mémoires cochées autres que
DMR (0,35 s chacune, arrêt quand le niveau dépasse le bruit mesuré de la marge, reprise 3 s après la fin du
signal) ; « Scan TG » parcourt les fréquences des mémoires DMR cochées (2 s chacune) en écoutant à la fois tous
leurs TG avec le module Voix DMR, et reste sur un appel entendu puis 3 s encore. Les deux scans ne parcourent
que les mémoires affichées (groupe choisi et recherche). Export (nom daté) et import en CSV compatible CHIRP, avec le slot et le TG
des mémoires DMR en deux colonnes de plus, ou en JSON : mêmes fichiers que SDR Web.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
import unicodedata
from collections import deque
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QMenu, QMessageBox, QPushButton, QSlider, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from sdrmod.modules import Module

MEMOIRES_DEFAUT = [
    {"nom": "Appel FM 2 m", "frequence": 145_500_000, "mode": "NFM", "groupe": ""},
    {"nom": "APRS", "frequence": 144_800_000, "mode": "NFM", "groupe": ""},
    {"nom": "Appel FM 70 cm", "frequence": 433_500_000, "mode": "NFM", "groupe": ""},
]
MODES_DEFAUT = ["AM", "NFM", "WFM", "USB", "LSB", "CW"]
TOUS = "Tous les groupes"
SANS = "Sans groupe"
DMR = "DMR"                     # mode des mémoires DMR : reçues en NFM, voix par le module Voix DMR
MODULE_DMR = "Voix DMR"
SLOTS = ["Tous", "Slot 1", "Slot 2"]
STABILISATION = 0.15            # s ignorées après chaque changement de fréquence (scan canaux)
DUREE_CANAL = 0.35              # s passées sur chaque canal (scan canaux)
HYSTERESIS = 3.0                # dB sous le seuil avant de considérer que le signal est parti
REPRISE = 3.0                   # s de silence (ou après un appel DMR) avant de reprendre le scan
DUREE_TG = 2.0                  # s passées sur chaque fréquence (scan TG)
DEFILEMENT_TG = 1.0             # s d'affichage de chaque canal scanné à côté de la fréquence (scan TG)
SCAN_COULEUR = QColor(0, 229, 255, 60)      # mémoires de la fréquence scannée
ENTENDUE_COULEUR = QColor(57, 255, 159, 90)  # mémoire dont l'appel est entendu
CHOISIE_COULEUR = QColor(0, 229, 255, 60)    # mémoire écoutée (hors scan), en gras
NOUVELLE_COULEUR = QColor(255, 210, 63, 75)  # mémoire ajoutée depuis l'ouverture du module (comme SDR Web)


def texte_dmr(m: dict) -> str:
    """« TS2 · TG 91 » (vide si la mémoire n'est pas en DMR)."""
    if m.get("mode") != DMR:
        return ""
    return " · ".join(p for p in (f"TS{m['slot']}" if m.get("slot") else "",
                                  f"TG {m['tg']}" if m.get("tg") else "TG tous") if p)

# CSV de CHIRP : colonnes de son format, modes CHIRP ↔ modes du récepteur.
COLONNES_CHIRP = ["Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq", "cToneFreq",
                  "DtcsCode", "DtcsPolarity", "RxDtcsCode", "CrossMode", "Mode", "TStep", "Skip", "Power",
                  "Comment", "URCALL", "RPT1CALL", "RPT2CALL", "DVCODE", "Slot", "TG"]   # Slot, TG : DMR (CHIRP les ignore)
VERS_CHIRP = {"NFM": "FM", "WFM": "WFM", "AM": "AM", "USB": "USB", "LSB": "LSB", "CW": "CW", "DMR": "DMR"}
DEPUIS_CHIRP = {"FM": "NFM", "NFM": "NFM", "WFM": "WFM", "AM": "AM", "NAM": "AM", "USB": "USB",
                "LSB": "LSB", "CW": "CW", "CWR": "CW", "DMR": "DMR"}


def ordre_memoire(m: dict) -> tuple:
    """Clé de tri des mémoires, comme SDR Web : nom sans casse ni accents, nombres dans l'ordre naturel
    (« Relais 2 » avant « Relais 10 »), puis fréquence."""
    nom = unicodedata.normalize("NFD", m.get("nom", "")).encode("ascii", "ignore").decode().casefold()
    return tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.findall(r"\d+|\D+", nom)), m["frequence"]


def nom_export(extension: str) -> str:
    """memoires_2026-12-11_14h05.csv : daté, une sauvegarde n'écrase pas la précédente."""
    return time.strftime("memoires_%Y-%m-%d_%Hh%M.") + extension


def lire_frequence(texte) -> int | None:
    """« 145.5 », « 145,500 » (MHz) ou « 145500000 » (Hz) → Hz ; None si illisible."""
    try:
        v = float(str(texte).strip().replace(",", ".").replace(" ", ""))
    except ValueError:
        return None
    if not v > 0:
        return None
    return round(v * 1e6) if v < 100_000 else round(v)


def canal_dmr_proche(f: int) -> int:
    """DMR : canaux sur une grille de 6,25 kHz. Une fréquence prise au VFO à quelques centaines de Hz près
    (439,1499 MHz) est ramenée sur le canal (439,1500), sinon le Scan TG la verrait comme une autre fréquence."""
    c = round(f / 6250) * 6250
    return c if abs(f - c) <= 1000 else f


def normaliser(m: dict, modes: list[str]) -> dict | None:
    """Mémoire venue d'un fichier → forme interne, ou None si inutilisable."""
    f = m.get("frequence", m.get("f"))
    if isinstance(f, bool):
        return None
    f = lire_frequence(f) if isinstance(f, str) else (round(f) if isinstance(f, (int, float)) and f > 0 else None)
    if f is None:
        return None
    mode = str(m.get("mode", "NFM")).upper()
    r = {"nom": str(m.get("nom", "") or "—").strip(), "frequence": f,
         "mode": mode if mode in modes else "NFM", "groupe": str(m.get("groupe", "") or "").strip()}
    if r["mode"] == DMR:
        r["slot"] = entier(m.get("slot"), (1, 2))
        r["tg"] = entier(m.get("tg"))
        r["frequence"] = canal_dmr_proche(r["frequence"])
    if m.get("scan") is False:          # case du scan décochée (cochée par défaut)
        r["scan"] = False
    return r


def sans_scan(m: dict) -> dict:
    """La mémoire sans sa case de scan : pour comparer deux mémoires."""
    return {k: v for k, v in m.items() if k != "scan"}


def entier(v, permis=None) -> int:
    """Slot ou TG : nombre (ou « Slot 2 », « TG 91 ») → entier, 0 = tous."""
    chiffres = "".join(c for c in str(v or "") if c.isdigit())
    n = int(chiffres) if chiffres else 0
    return n if permis is None or n in permis else 0


def vers_csv_chirp(memoires: list[dict]) -> str:
    sortie = io.StringIO()
    w = csv.writer(sortie, lineterminator="\r\n")
    w.writerow(COLONNES_CHIRP)
    for i, m in enumerate(sorted(memoires, key=ordre_memoire)):
        ligne = dict.fromkeys(COLONNES_CHIRP, "")
        ligne.update(Location=i, Name=m["nom"], Frequency=f"{m['frequence'] / 1e6:.6f}",
                     Offset="0.000000", rToneFreq="88.5", cToneFreq="88.5", DtcsCode="023",
                     DtcsPolarity="NN", RxDtcsCode="023", CrossMode="Tone->Tone",
                     Mode=VERS_CHIRP.get(m["mode"], "FM"), TStep="5.00", Power="50W",   # CHIRP refuse une puissance vide
                     Comment=m.get("groupe", ""))
        if m["mode"] == DMR:
            ligne.update(Slot=m.get("slot", 0), TG=m.get("tg", 0))
        w.writerow([ligne[c] for c in COLONNES_CHIRP])
    return sortie.getvalue()


def depuis_csv(texte: str, modes: list[str]) -> list[dict]:
    """CSV de CHIRP (Name, Frequency, Mode, Comment) ou en français (Nom, Fréquence, Mode, Groupe)."""
    try:
        dialecte = csv.Sniffer().sniff(texte[:2000], delimiters=",;\t")
    except csv.Error:
        dialecte = csv.excel
    trouves = []
    for l in csv.DictReader(io.StringIO(texte), dialect=dialecte):
        l = {(k or "").strip().lower(): (v or "").strip() for k, v in l.items() if isinstance(v, str) or v is None}
        f = next((l[k] for k in ("frequency", "fréquence", "frequence", "fréquence (mhz)", "mhz") if l.get(k)), "")
        mode = l.get("mode", "").upper()
        m = normaliser({"nom": l.get("name") or l.get("nom") or "", "frequence": f,
                        "mode": DEPUIS_CHIRP.get(mode, mode or "NFM"),
                        "groupe": l.get("comment") or l.get("groupe") or "",
                        "slot": l.get("slot", ""), "tg": l.get("tg", "")}, modes)
        if m:
            trouves.append(m)
    return trouves


class DialogueMemoire(QDialog):
    def __init__(self, parent, titre, m: dict, modes: list[str], groupes: list[str], f_actuelle, mode_actuel):
        super().__init__(parent)
        self.setWindowTitle(titre)
        form = QFormLayout(self)
        self.nom = QLineEdit(m["nom"])
        self.freq = QLineEdit(f"{m['frequence'] / 1e6:.6f}".rstrip("0").rstrip("."))
        self.freq.setPlaceholderText("MHz, ex. 145.500")
        b_actuelle = QPushButton("Fréquence actuelle")
        b_actuelle.setToolTip("Reprendre la fréquence et le mode du récepteur")
        ligne = QHBoxLayout()
        ligne.addWidget(self.freq, 1)
        ligne.addWidget(b_actuelle)
        self.mode = QComboBox()
        self.mode.addItems(modes)
        self.mode.setCurrentText(m["mode"])
        self.groupe = QComboBox()
        self.groupe.setEditable(True)
        self.groupe.addItems([""] + groupes)
        self.groupe.setCurrentText(m.get("groupe", ""))
        self.groupe.lineEdit().setPlaceholderText("aucun (ex. Relais, Aviation…)")
        self.slot = QComboBox()
        self.slot.addItems(SLOTS)
        self.slot.setCurrentIndex(int(m.get("slot", 0) or 0))
        self.tg = QLineEdit(str(m.get("tg") or ""))
        self.tg.setPlaceholderText("tous (ex. 91)")
        self.tg.setToolTip("Groupe DMR écouté ; vide = tous")

        def actuelle():
            self.freq.setText(f"{f_actuelle() / 1e6:.6f}".rstrip("0").rstrip("."))
            self.mode.setCurrentText(mode_actuel())
        b_actuelle.clicked.connect(actuelle)
        form.addRow("Nom", self.nom)
        form.addRow("Fréquence (MHz)", ligne)
        form.addRow("Mode", self.mode)
        form.addRow("Slot DMR", self.slot)
        form.addRow("TG DMR", self.tg)
        form.addRow("Groupe", self.groupe)

        def dmr(mode):
            for champ in (self.slot, self.tg):
                champ.setEnabled(mode == DMR)
                form.labelForField(champ).setEnabled(mode == DMR)
        self.mode.currentTextChanged.connect(dmr)
        dmr(self.mode.currentText())
        self.erreur = QLabel()
        self.erreur.setStyleSheet("color: #ff5252")
        form.addRow(self.erreur)
        boutons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        boutons.accepted.connect(self._valider)
        boutons.rejected.connect(self.reject)
        form.addRow(boutons)
        self.nom.setFocus()
        self.nom.selectAll()

    def _valider(self):
        if lire_frequence(self.freq.text()) is None:
            self.erreur.setText("Fréquence illisible : en MHz, par exemple 145.500")
            return
        if self.mode.currentText() == DMR and self.tg.text().strip() and not self.tg.text().strip().isdigit():
            self.erreur.setText("TG : un numéro (ex. 91), ou vide pour tous")
            return
        self.accept()

    def resultat(self) -> dict:
        r = {"nom": self.nom.text().strip() or "—", "frequence": lire_frequence(self.freq.text()),
             "mode": self.mode.currentText(), "groupe": self.groupe.currentText().strip()}
        if r["mode"] == DMR:
            r["slot"] = self.slot.currentIndex()
            r["tg"] = entier(self.tg.text())
            if r["frequence"]:
                r["frequence"] = canal_dmr_proche(r["frequence"])
        return r


class DialogueGroupes(QDialog):
    """Groupes des mémoires : créer, renommer, supprimer, ordonner."""

    def __init__(self, module: "Memoires"):
        super().__init__(module.widget)
        self.m = module
        self.setWindowTitle("Groupes des mémoires")
        self.resize(360, 380)
        lay = QHBoxLayout(self)
        self.liste = QListWidget()
        self.liste.itemDoubleClicked.connect(lambda _: self._renommer())
        lay.addWidget(self.liste, 1)
        col = QVBoxLayout()
        for texte, action, aide in (
                ("Nouveau…", self._nouveau, "Créer un groupe (vide pour l'instant)"),
                ("Renommer…", self._renommer, "Renommer le groupe ; ses mémoires suivent (même nom qu'un "
                                              "autre groupe : les deux sont réunis)"),
                ("Supprimer", self._supprimer, "Supprimer le groupe ; ses mémoires restent, sans groupe"),
                ("Monter", lambda: self._deplacer(-1), "Plus haut dans la liste des groupes"),
                ("Descendre", lambda: self._deplacer(1), "Plus bas dans la liste des groupes"),
                ("Afficher", self._afficher, "N'afficher que ce groupe dans le tableau")):
            b = QPushButton(texte)
            b.setToolTip(aide)
            b.clicked.connect(action)
            col.addWidget(b)
        col.addStretch(1)
        fermer = QPushButton("Fermer")
        fermer.clicked.connect(self.accept)
        col.addWidget(fermer)
        lay.addLayout(col)
        self._remplir()

    def _remplir(self, choix: str | None = None) -> None:
        self.liste.clear()
        for g in self.m.groupes():
            n = sum(1 for x in self.m.memoires if x["groupe"] == g)
            self.liste.addItem(f"{g}  ({n})")
            self.liste.item(self.liste.count() - 1).setData(Qt.UserRole, g)
        sans = sum(1 for x in self.m.memoires if not x["groupe"])
        if sans:
            self.liste.addItem(f"— {SANS.lower()} ({sans})")
            self.liste.item(self.liste.count() - 1).setFlags(Qt.ItemIsEnabled)
        for i in range(self.liste.count()):
            if choix and self.liste.item(i).data(Qt.UserRole) == choix:
                self.liste.setCurrentRow(i)

    def _choisi(self) -> str | None:
        it = self.liste.currentItem()
        return it.data(Qt.UserRole) if it else None

    def _nouveau(self) -> None:
        nom, ok = QInputDialog.getText(self, "Nouveau groupe", "Nom du groupe :")
        if ok and nom.strip():
            self.m.creer_groupe(nom)
            self._remplir(nom.strip())

    def _renommer(self) -> None:
        g = self._choisi()
        if not g:
            return
        nom, ok = QInputDialog.getText(self, "Renommer le groupe", "Nouveau nom :", text=g)
        if ok and nom.strip() and nom.strip() != g:
            self.m.renommer_groupe(g, nom)
            self._remplir(nom.strip())

    def _supprimer(self) -> None:
        g = self._choisi()
        if not g:
            return
        n = sum(1 for x in self.m.memoires if x["groupe"] == g)
        if n and QMessageBox.question(self, "Supprimer le groupe",
                                      f"Supprimer le groupe « {g} » ?\nSes {n} mémoire(s) restent, sans groupe.") \
                != QMessageBox.Yes:
            return
        self.m.supprimer_groupe(g)
        self._remplir()

    def _deplacer(self, sens: int) -> None:
        g = self._choisi()
        if g:
            self.m.deplacer_groupe(g, sens)
            self._remplir(g)

    def _afficher(self) -> None:
        g = self._choisi()
        if g:
            self.m.c_groupe.setCurrentText(g)
            self.accept()


class Memoires(Module):
    nom = "Mémoires"
    description = "Fréquences favorites : ajouter, modifier, ranger par groupe, rappeler, sauvegarder dans un fichier."

    def demarrer(self) -> None:
        self.fichier = self.ctx.dossier_donnees("memoires") / "memoires.json"
        try:
            liste = json.loads(self.fichier.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            liste = MEMOIRES_DEFAUT
        self.memoires = [m for m in (normaliser(x, self.modes()) for x in liste if isinstance(x, dict)) if m]
        self.memoires.sort(key=ordre_memoire)
        self.dossier_export = str(Path.home())
        self.visibles: list[int] = []
        self.scan: dict | None = None
        self.choisie: dict | None = None            # mémoire dont le canal est affiché à côté de la fréquence
        self.nouvelles: list[dict] = []             # mémoires ajoutées depuis l'ouverture du module : surlignées en jaune
        self.niveaux: deque = deque(maxlen=200)     # (instant, dBFS), rempli par le thread DSP
        self.abonner("niveau", lambda db: self.niveaux.append((time.monotonic(), float(db))))
        self.abonner("vfo", self._sur_vfo)
        self.fichier_scan = self.fichier.with_name("scan.json")
        try:
            self.marge = int(json.loads(self.fichier_scan.read_text(encoding="utf-8")).get("marge", 10))
        except (OSError, ValueError, AttributeError, TypeError):
            self.marge = 10
        # groupes : leur ordre, et ceux qui sont encore vides (les mémoires ne gardent que leur nom)
        self.fichier_groupes = self.fichier.with_name("groupes.json")
        try:
            ordre = json.loads(self.fichier_groupes.read_text(encoding="utf-8"))
            self.ordre_groupes = [str(g).strip() for g in ordre if str(g).strip()]
        except (FileNotFoundError, ValueError, TypeError):
            self.ordre_groupes = []

    def modes(self) -> list[str]:
        modes = getattr(self.ctx, "modes", None)
        liste = list(modes()) if modes else list(MODES_DEFAUT)
        return liste if DMR in liste else liste + [DMR]

    # ------------------------------------------------------------ interface
    def creer_widget(self) -> QWidget:
        w = self.widget = QWidget()
        w.setProperty("plein_ecran", True)                      # le tableau profite de tout l'écran
        w.setMinimumWidth(340)                                  # assez pour lire les noms
        lay = QVBoxLayout(w)
        filtres = QHBoxLayout()
        self.recherche = QLineEdit()
        self.recherche.setPlaceholderText("Rechercher…")
        self.recherche.setClearButtonEnabled(True)
        self.recherche.textChanged.connect(self._filtre_change)
        self.c_groupe = QComboBox()
        self.c_groupe.setToolTip("N'afficher qu'un groupe")
        self.c_groupe.currentIndexChanged.connect(self._filtre_change)
        filtres.addWidget(self.recherche, 1)
        filtres.addWidget(self.c_groupe)
        lay.addLayout(filtres)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["CH", "MHz", "Mode", "Nom", "Groupe"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setToolTip("Double-clic : écouter · Entrée : modifier · Suppr : supprimer · "
                              "clic droit : ranger dans un groupe · case : comprise dans les scans")
        self.table.itemChanged.connect(self._case_scan)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu_table)
        en_tete = self.table.horizontalHeader()
        for c in (0, 1, 2):
            en_tete.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        en_tete.setSectionResizeMode(3, QHeaderView.Stretch)      # le nom prend la place libre
        en_tete.setSectionResizeMode(4, QHeaderView.Interactive)
        en_tete.setStretchLastSection(False)
        en_tete.resizeSection(4, 72)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.cellDoubleClicked.connect(lambda r, _c: self._rappeler(r))
        lay.addWidget(self.table, 1)
        QShortcut(QKeySequence.Delete, self.table, self._supprimer, context=Qt.WidgetShortcut)
        QShortcut(QKeySequence(Qt.Key_Return), self.table, self._modifier, context=Qt.WidgetShortcut)

        boutons = QHBoxLayout()
        for texte, action, aide in (
                ("Ajouter", self._ajouter, "Mémoriser la fréquence et le mode actuels"),
                ("Modifier", self._modifier, "Changer le nom, la fréquence, le mode ou le groupe"),
                ("Supprimer", self._supprimer, "Supprimer les mémoires sélectionnées")):
            b = QPushButton(texte)
            b.setToolTip(aide)
            b.clicked.connect(action)
            boutons.addWidget(b)
        lay.addLayout(boutons)
        fichiers = QHBoxLayout()
        b_export = QPushButton("Sauvegarder…")
        b_export.setToolTip("Enregistrer les mémoires dans un fichier CSV (compatible CHIRP) ou JSON")
        b_export.clicked.connect(self._exporter)
        b_import = QPushButton("Importer…")
        b_import.setToolTip("Ajouter des mémoires depuis un fichier CSV (CHIRP) ou JSON")
        b_import.clicked.connect(self._importer)
        b_groupes = QPushButton("Groupes…")
        b_groupes.setToolTip("Créer, renommer, supprimer et ordonner les groupes")
        b_groupes.clicked.connect(self._gerer_groupes)
        fichiers.addWidget(b_groupes)
        fichiers.addWidget(b_export)
        fichiers.addWidget(b_import)
        lay.addLayout(fichiers)

        scans = QHBoxLayout()
        self.b_scan_c = QPushButton("Scan canaux")
        self.b_scan_c.setToolTip("Parcourir les mémoires cochées autres que DMR : arrêt sur un signal au-dessus "
                                 "du bruit (marge), reprise 3 s après")
        self.b_scan_c.setCheckable(True)
        self.b_scan_c.clicked.connect(lambda: self.basculer_scan("canaux"))
        self.b_scan_tg = QPushButton("Scan TG")
        self.b_scan_tg.setToolTip("Écouter à tour de rôle les mémoires DMR cochées (tous leurs TG à la fois sur "
                                  "une même fréquence)")
        self.b_scan_tg.setCheckable(True)
        self.b_scan_tg.clicked.connect(lambda: self.basculer_scan("tg"))
        scans.addWidget(self.b_scan_c)
        scans.addWidget(self.b_scan_tg)
        lay.addLayout(scans)
        self.l_marge = QWidget()
        lm = QHBoxLayout(self.l_marge)
        lm.setContentsMargins(0, 0, 0, 0)
        self.c_marge = QSlider(Qt.Horizontal)
        self.c_marge.setRange(3, 30)
        self.c_marge.setValue(self.marge)
        self.c_marge.setToolTip("Le scan canaux s'arrête quand le niveau dépasse le bruit mesuré de cette marge : "
                                "plus petite = plus sensible")
        self.v_marge = QLabel()
        self.c_marge.valueChanged.connect(self._regler_marge)
        lm.addWidget(QLabel("Marge"))
        lm.addWidget(self.c_marge, 1)
        lm.addWidget(self.v_marge)
        lay.addWidget(self.l_marge)
        self.l_scan = QLabel()
        self.l_scan.setWordWrap(True)
        lay.addWidget(self.l_scan)
        self.minuterie_scan = QTimer(w, interval=50, timeout=self._pas_scan)
        self.minuterie_niveau = QTimer(w, interval=500, timeout=self._afficher_marge)
        self.minuterie_niveau.start()
        self.etat = QLabel()
        self.etat.setWordWrap(True)
        self.etat.setStyleSheet("color: #8899aa")
        lay.addWidget(self.etat)
        self._remplir()
        self._afficher_marge()
        return w

    def groupes(self) -> list[str]:
        """Groupes dans l'ordre choisi (Groupes…), groupes vides compris ; les autres à la suite, triés."""
        vus = {m["groupe"] for m in self.memoires if m["groupe"]}
        ordre = list(dict.fromkeys(self.ordre_groupes))
        return ordre + sorted(vus - set(ordre), key=str.lower)

    # ------------------------------------------------------------ groupes
    def creer_groupe(self, nom: str) -> None:
        nom = nom.strip()
        if nom and nom not in self.groupes():
            self.ordre_groupes = self.groupes() + [nom]
            self._enregistrer()

    def renommer_groupe(self, ancien: str, nouveau: str) -> None:
        """Ses mémoires suivent ; un nom déjà pris réunit les deux groupes."""
        nouveau = nouveau.strip()
        if not nouveau or nouveau == ancien:
            return
        ordre = self.groupes()
        if nouveau in ordre:
            ordre.remove(ancien)
        else:
            ordre[ordre.index(ancien)] = nouveau
        self.ordre_groupes = ordre
        for m in self.memoires:
            if m["groupe"] == ancien:
                m["groupe"] = nouveau
        filtre = self.c_groupe.currentText() == ancien
        self._enregistrer()
        if filtre:                          # le tableau montrait ce groupe : il montre le nouveau nom
            self.c_groupe.setCurrentText(nouveau)

    def supprimer_groupe(self, nom: str) -> None:
        """Le groupe disparaît, ses mémoires restent (sans groupe)."""
        self.ordre_groupes = [g for g in self.groupes() if g != nom]
        for m in self.memoires:
            if m["groupe"] == nom:
                m["groupe"] = ""
        self._enregistrer()

    def deplacer_groupe(self, nom: str, sens: int) -> None:
        ordre = self.groupes()
        i = ordre.index(nom)
        j = min(max(i + sens, 0), len(ordre) - 1)
        ordre[i], ordre[j] = ordre[j], ordre[i]
        self.ordre_groupes = ordre
        self._enregistrer()

    def ranger(self, indices: list[int], groupe: str) -> None:
        """Met ces mémoires dans un groupe (créé au besoin) ; "" = sans groupe."""
        groupe = groupe.strip()
        if groupe and groupe not in self.groupes():
            self.ordre_groupes = self.groupes() + [groupe]
        for i in indices:
            self.memoires[i]["groupe"] = groupe
        self._enregistrer()
        self.etat.setText(f"{len(indices)} mémoire(s) " + (f"dans « {groupe} »" if groupe else "sans groupe"))

    def _menu_table(self, pos) -> None:
        sel = self._selection()
        if not sel:
            return
        menu = QMenu(self.table)
        sous = menu.addMenu(f"Ranger dans un groupe ({len(sel)})")
        for g in self.groupes():
            sous.addAction(g, lambda g=g: self.ranger(sel, g))
        if self.groupes():
            sous.addSeparator()
        sous.addAction("Nouveau groupe…", lambda: self._ranger_nouveau(sel))
        sous.addAction(SANS, lambda: self.ranger(sel, ""))
        menu.addSeparator()
        menu.addAction("Modifier…", self._modifier)
        menu.addAction("Supprimer", self._supprimer)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _ranger_nouveau(self, sel: list[int]) -> None:
        nom, ok = QInputDialog.getText(self.widget, "Nouveau groupe", "Nom du groupe :")
        if ok and nom.strip():
            self.ranger(sel, nom)

    def _gerer_groupes(self) -> None:
        DialogueGroupes(self).exec()

    def _remplir(self, *_):
        choix = self.c_groupe.currentText() or TOUS
        groupes = [TOUS] + self.groupes() + ([SANS] if any(not m["groupe"] for m in self.memoires) else [])
        self.c_groupe.blockSignals(True)
        self.c_groupe.clear()
        self.c_groupe.addItems(groupes)
        self.c_groupe.setCurrentText(choix if choix in groupes else TOUS)
        self.c_groupe.blockSignals(False)
        groupe = self.c_groupe.currentText()
        cherche = self.recherche.text().strip().lower().replace(",", ".")
        n = len(self.memoires)
        largeur = len(str(n))
        self.visibles = [
            i for i, m in enumerate(self.memoires)
            if (groupe == TOUS or m["groupe"] == groupe or (groupe == SANS and not m["groupe"]))
            and (not cherche or cherche in f"{m['nom']} {m['frequence'] / 1e6:.6f} {m['groupe']} {m['mode']} "
                                            f"{texte_dmr(m)}".lower())]
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.visibles))
        for r, i in enumerate(self.visibles):
            m = self.memoires[i]
            mode = f"DMR {m['tg']}" if m["mode"] == DMR and m.get("tg") else m["mode"]
            for c, v in enumerate([f"{i + 1:0{largeur}d}", f"{m['frequence'] / 1e6:.4f}", mode, m["nom"], m["groupe"]]):
                item = QTableWidgetItem(v)
                item.setToolTip(f"{m['nom']} · {m['frequence'] / 1e6:.6f} MHz {m['mode']}"
                                + (f" · {texte_dmr(m)}" if m["mode"] == DMR else "")
                                + (f" · {m['groupe']}" if m["groupe"] else ""))
                if c in (0, 1):
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c == 0:                       # case : comprise dans le Scan TG (DMR) ou le Scan canaux
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Unchecked if m.get("scan") is False else Qt.Checked)
                self.table.setItem(r, c, item)
        self.table.blockSignals(False)
        # Hauteur fixe de la liste dans la colonne : de 4 à 12 lignes selon le nombre de mémoires affichées
        lignes = max(4, min(12, len(self.visibles)))
        haut = (self.table.horizontalHeader().sizeHint().height() + lignes * self.table.verticalHeader().defaultSectionSize()
                + 2 * self.table.frameWidth() + 2)
        self.table.setMinimumHeight(haut)            # détaché en fenêtre, la liste peut encore s'allonger
        self.etat.setText(f"{len(self.visibles)} / {n} mémoire(s) · enregistrées automatiquement")
        self._maj_scan()

    def _selection(self) -> list[int]:
        return sorted({self.visibles[ix.row()] for ix in self.table.selectionModel().selectedRows()})

    def _rappeler(self, rang: int) -> None:
        self.arreter_scan()
        m = self.memoires[self.visibles[rang]]
        self.rappeler(m)
        self.afficher_choisie(m)

    def rappeler(self, m: dict) -> None:
        if m["mode"] != DMR:
            self.ctx.regler_mode(m["mode"])
            self.ctx.regler_frequence(m["frequence"])
            return
        modes = getattr(self.ctx, "modes", None)
        # mode DMR du récepteur s'il existe (il active Voix DMR), sinon NFM
        self.ctx.regler_mode(DMR if modes and DMR in modes() else "NFM")
        self.ctx.regler_frequence(m["frequence"])
        activer = getattr(self.ctx, "activer_module", None)
        voix = activer(MODULE_DMR) if activer else None
        if voix is None:
            self.etat.setText(f"Module « {MODULE_DMR} » absent : Modules → Ajouter des modules… pour "
                              "entendre la voix (reçu en NFM en attendant).")
            return
        if hasattr(voix, "regler_canal"):
            voix.regler_canal(m.get("slot", 0), m.get("tg", 0))
        self.etat.setText(f"{m['nom']} : DMR {texte_dmr(m)}, voix par le module « {MODULE_DMR} »")

    def _dialogue(self, titre, m):
        d = DialogueMemoire(self.widget, titre, m, self.modes(), self.groupes(), self.ctx.frequence, self.ctx.mode)
        return d.resultat() if d.exec() == QDialog.Accepted else None

    def _ajouter(self) -> None:
        groupe = self.c_groupe.currentText()
        m = {"nom": "", "frequence": round(self.ctx.frequence()), "mode": self.ctx.mode(),
             "groupe": "" if groupe in (TOUS, SANS) else groupe}
        voix = self.ctx.module(MODULE_DMR) if hasattr(self.ctx, "module") else None
        if voix is not None:                        # écoute DMR en cours : mémoire DMR, slot et TG repris
            m.update(mode=DMR, slot=voix.dmr.slot_sel, tg=voix.dmr.tg_sel)
        m = self._dialogue("Nouvelle mémoire", m)
        if m:
            self.memoires.append(m)
            self.nouvelles.append(m)
            self._enregistrer(selection=m)
            self.etat.setText(f"Mémoire ajoutée : {m['nom']} (surlignée en jaune dans la liste)")

    def _modifier(self) -> None:
        sel = self._selection()
        if not sel:
            self.etat.setText("Sélectionnez la mémoire à modifier.")
            return
        m = self._dialogue("Modifier la mémoire", self.memoires[sel[0]])
        if m:
            ancienne = self.memoires[sel[0]]
            if ancienne.get("scan") is False:
                m["scan"] = False
            self.nouvelles = [m if x is ancienne else x for x in self.nouvelles]
            if self.choisie is ancienne:
                self.choisie = m
            self.memoires[sel[0]] = m
            self._enregistrer(selection=m)

    def _supprimer(self) -> None:
        sel = self._selection()
        if not sel:
            return
        if len(sel) > 1 and QMessageBox.question(self.widget, "Mémoires", f"Supprimer {len(sel)} mémoires ?") \
                != QMessageBox.Yes:
            return
        for i in reversed(sel):
            del self.memoires[i]
        self._enregistrer()

    def _enregistrer(self, selection: dict | None = None) -> None:
        self.arreter_scan()
        self.memoires.sort(key=ordre_memoire)
        self._sauver()
        self._remplir()
        for r, i in enumerate(self.visibles):
            if self.memoires[i] is selection:
                self.table.selectRow(r)
                self.table.scrollToItem(self.table.item(r, 0))

    def _sauver(self) -> None:
        self.fichier.write_text(json.dumps(self.memoires, indent=2, ensure_ascii=False), encoding="utf-8")
        self.ordre_groupes = self.groupes()
        self.fichier_groupes.write_text(json.dumps(self.ordre_groupes, indent=1, ensure_ascii=False),
                                        encoding="utf-8")

    # ------------------------------------------------------------ fichiers
    def exporter_vers(self, p: Path) -> None:
        if p.suffix.lower() == ".json":
            p.write_text(json.dumps(self.memoires, indent=2, ensure_ascii=False), encoding="utf-8")
        else:
            p.write_text(vers_csv_chirp(self.memoires), encoding="utf-8")

    def _exporter(self) -> None:
        chemin, filtre = QFileDialog.getSaveFileName(
            self.widget, "Sauvegarder les mémoires", str(Path(self.dossier_export) / nom_export("csv")),
            "CSV compatible CHIRP (*.csv);;JSON (*.json)")
        if not chemin:
            return
        p = Path(chemin)
        if p.suffix.lower() not in (".csv", ".json"):
            p = p.with_suffix(".json" if "JSON" in filtre else ".csv")
        try:
            self.exporter_vers(p)
        except OSError as e:
            QMessageBox.warning(self.widget, "Mémoires", f"Impossible d'écrire {p} :\n{e}")
            return
        self.dossier_export = str(p.parent)
        self.etat.setText(f"{len(self.memoires)} mémoire(s) sauvegardée(s) dans {p.name}")

    def _importer(self) -> None:
        chemin, _ = QFileDialog.getOpenFileName(self.widget, "Importer des mémoires", self.dossier_export,
                                                "Mémoires (*.csv *.json);;Tous les fichiers (*)")
        if not chemin:
            return
        p = Path(chemin)
        try:
            texte = p.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            QMessageBox.warning(self.widget, "Mémoires", f"Impossible de lire {p.name} :\n{e}")
            return
        self.dossier_export = str(p.parent)
        n, majs, pareilles = self.importer_texte(texte)
        if n is None:
            QMessageBox.warning(self.widget, "Mémoires", f"Aucune mémoire reconnue dans {p.name}.")
            return
        self.etat.setText(f"{p.name} : {n} mémoire(s) ajoutée(s)" + (", surlignée(s) en jaune" if n else "")
                          + (f", {majs} mise(s) à jour" if majs else "")
                          + (f", {pareilles} inchangée(s)" if pareilles else ""))

    def importer_texte(self, texte: str) -> tuple[int | None, int, int]:
        """Mémoires d'un fichier JSON ou CSV : (ajoutées, mises à jour, inchangées), ou (None, 0, 0).

        Comme SDR Web : chaque mémoire du fichier remplace au plus UNE mémoire de la liste de même fréquence
        et même mode, de préférence identique, sinon du même nom, sinon une qui n'est pas dans le fichier.
        Plusieurs mémoires sur la même fréquence (relais DMR avec plusieurs TG…) sont donc toutes gardées."""
        modes = self.modes()
        liste = []
        if texte.lstrip().startswith("["):
            try:
                liste = [m for m in (normaliser(x, modes) for x in json.loads(texte) if isinstance(x, dict)) if m]
            except ValueError:
                liste = []
        else:
            liste = depuis_csv(texte, modes)
        if not liste:
            return None, 0, 0
        cle = lambda m: (m["frequence"], m["mode"])
        prises: set[int] = set()
        ajoutees = majs = pareilles = 0
        for m in liste:
            libres = [i for i, x in enumerate(self.memoires) if i not in prises and cle(x) == cle(m)]
            i = next((i for i in libres if sans_scan(self.memoires[i]) == sans_scan(m)), None)
            if i is None:
                i = next((i for i in libres if self.memoires[i]["nom"] == m["nom"]), None)
            if i is None:
                i = next((i for i in libres if not any(y is not m and sans_scan(y) == sans_scan(self.memoires[i])
                                                       for y in liste)), None)
            if i is None:
                prises.add(len(self.memoires))
                self.memoires.append(m)
                self.nouvelles.append(m)
                ajoutees += 1
            else:
                prises.add(i)
                if sans_scan(self.memoires[i]) == sans_scan(m):
                    pareilles += 1
                else:
                    if "scan" not in m and self.memoires[i].get("scan") is False:
                        m = dict(m, scan=False)          # la case décochée reste décochée
                    self.memoires[i] = m
                    majs += 1
        self._enregistrer()
        if ajoutees and hasattr(self, "table"):      # la liste défile jusqu'à la première ajoutée
            r = next((r for r, i in enumerate(self.visibles) if any(self.memoires[i] is x for x in liste)
                      and any(self.memoires[i] is x for x in self.nouvelles)), None)
            if r is not None:
                self.table.scrollToItem(self.table.item(r, 0))
        return ajoutees, majs, pareilles

    # ------------------------------------------------------------ scans (comme SDR Web)
    def arreter(self) -> None:
        self.arreter_scan()
        self.afficher_choisie(None)

    def affichee(self, m: dict) -> bool:
        """Mémoire affichée (groupe choisi et recherche) : les scans ne parcourent que celles-là."""
        if not hasattr(self, "c_groupe"):
            return True
        groupe = self.c_groupe.currentText() or TOUS
        cherche = self.recherche.text().strip().lower().replace(",", ".")
        return ((groupe == TOUS or m["groupe"] == groupe or (groupe == SANS and not m["groupe"]))
                and (not cherche or cherche in f"{m['nom']} {m['frequence'] / 1e6:.6f} {m['groupe']} {m['mode']} "
                                               f"{texte_dmr(m)}".lower()))

    def afficher_choisie(self, m: dict | None) -> None:
        """« CH 05/12 · nom » à côté de la fréquence ; None l'efface."""
        if m is None and self.choisie is None:
            return
        self.choisie = m
        self._maj_scan()                            # la mémoire écoutée est surlignée dans la liste
        afficher = getattr(self.ctx, "afficher_canal", None)
        if afficher:
            i = next((i for i, x in enumerate(self.memoires) if x is m), -1)
            n = len(self.memoires)
            dmr = f"{texte_dmr(m)} · " if m and m["mode"] == DMR else ""
            afficher(f"CH {i + 1:0{len(str(n))}d}/{n} · {dmr}{m['nom']}" if i >= 0 else None)

    def _sur_vfo(self, f, *_):
        """Thread DSP : la fréquence quitte le canal affiché → on l'efface (dans le fil de Qt)."""
        if self.choisie is not None and abs(round(f) - self.choisie["frequence"]) > 1 and self.scan is None:
            QTimer.singleShot(0, lambda: self.afficher_choisie(None) if self.scan is None else None)

    def _filtre_change(self, *_):
        self._remplir()
        if self.scan:                                   # le scan reprend sur les mémoires affichées
            type_ = self.scan["type"]
            self.arreter_scan()
            self.basculer_scan(type_)

    def _case_scan(self, item: QTableWidgetItem) -> None:
        if item.column() != 0 or not 0 <= item.row() < len(self.visibles):
            return
        m = self.memoires[self.visibles[item.row()]]
        coche = item.checkState() == Qt.Checked
        if coche == (m.get("scan") is not False):
            return
        if coche:
            m.pop("scan", None)
        else:
            m["scan"] = False
        self._sauver()
        if self.scan:                                   # le scan reprend avec les cases à jour
            type_ = self.scan["type"]
            self.arreter_scan()
            self.basculer_scan(type_)

    def _regler_marge(self, v: int) -> None:
        self.marge = int(v)
        try:
            self.fichier_scan.write_text(json.dumps({"marge": self.marge}), encoding="utf-8")
        except OSError:
            pass
        self._afficher_marge()

    def niveau_depuis(self, t: float):
        valeurs = [db for ti, db in list(self.niveaux) if ti >= t]
        return max(valeurs) if valeurs else None

    def _afficher_marge(self) -> None:
        if not hasattr(self, "v_marge"):
            return
        db = self.niveau_depuis(time.monotonic() - 0.5)
        b = self.bruit_scan(self.scan["m"]) if self.scan and self.scan["type"] == "canaux" else None
        t = f"{self.marge} dB" + ("" if db is None else f" (niveau {db:.0f}" + ("" if b is None else f", bruit {b:.0f}")
                                  + " dBFS)")
        if self.v_marge.text() != t:
            self.v_marge.setText(t)

    def basculer_scan(self, type_: str = "tg") -> None:
        deja = self.scan["type"] if self.scan else None
        if self.scan:
            self.arreter_scan()
        if deja == type_:
            return
        groupe = self.c_groupe.currentText() if hasattr(self, "c_groupe") else TOUS
        dans = f" dans le groupe « {groupe} »" if groupe != TOUS else ""
        if type_ == "canaux":
            cochees = [m for m in self.memoires if m["mode"] != DMR and m.get("scan") is not False and self.affichee(m)]
            if not cochees:
                self.l_scan.setText(f"Scan canaux : aucune mémoire (hors DMR) cochée{dans}.")
                self._maj_scan()
                return
            self.scan = {"type": "canaux", "cochees": cochees, "i": -1, "m": None, "f": None, "etat": "mesure",
                         "t_accord": 0.0, "t_silence": None, "tours": 1, "plancher": {}, "mesures": deque(maxlen=20),
                         "entendue": None, "db": None, "bruit": None}
            self.suivant_canal()
        else:
            cochees = [m for m in self.memoires if m["mode"] == DMR and m.get("scan") is not False and self.affichee(m)]
            if not cochees:
                self.l_scan.setText(f"Scan TG : aucune mémoire DMR cochée{dans}.")
                self._maj_scan()
                return
            frequences = list(dict.fromkeys(m["frequence"] for m in cochees))
            self.scan = {"type": "tg", "cochees": cochees, "frequences": frequences, "i": -1, "f": None,
                         "f_reglee": None, "jusque": 0.0, "tenue": 0.0, "prolonge": False, "entendue": None}
            modes = getattr(self.ctx, "modes", None)
            self.ctx.regler_mode(DMR if modes and DMR in modes() else "NFM")
            activer = getattr(self.ctx, "activer_module", None)
            self.scan["voix"] = activer(MODULE_DMR) if activer else None
            if self.scan["voix"] is None:
                self.scan = None
                self.l_scan.setText(f"Scan TG : module « {MODULE_DMR} » absent (Modules → Ajouter des modules…).")
                self._maj_scan()
                return
            self.suivant_tg()
        self.minuterie_scan.start()
        self._maj_scan()

    def arreter_scan(self) -> None:
        if not self.scan:
            return
        if self.scan["type"] == "tg":
            voix = self.ctx.module(MODULE_DMR) if hasattr(self.ctx, "module") else None
            if voix is not None and hasattr(voix, "regler_scan"):
                voix.regler_scan(None)
        self.scan = None
        if hasattr(self, "minuterie_scan"):
            self.minuterie_scan.stop()
        self._maj_scan()

    # Scan canaux : mémoires cochées autres que DMR ; arrêt si le niveau dépasse le bruit de la marge.
    def suivant_canal(self) -> None:
        s = self.scan
        s["i"] = (s["i"] + 1) % len(s["cochees"])
        if s["i"] == 0 and s["m"] is not None:
            s["tours"] += 1
        s["m"] = s["cochees"][s["i"]]
        self.rappeler(s["m"])
        s.update(f=round(self.ctx.frequence()), t_accord=time.monotonic(), t_silence=None, etat="mesure", entendue=None)
        self.afficher_choisie(s["m"])

    def bruit_scan(self, m: dict):
        """Bruit de référence d'une mémoire : le plus bas entre son propre minimum et la médiane des dernières
        mesures (presque toutes sans signal) ; None tant qu'on ne sait rien."""
        s = self.scan
        l = sorted(s["mesures"])
        v = [x for x in (s["plancher"].get(id(m)), l[len(l) // 2] if len(l) >= 3 else None) if x is not None]
        return min(v) if v else None

    def _pas_canaux(self) -> None:
        s = self.scan
        if abs(round(self.ctx.frequence()) - s["f"]) > 1:
            self.arreter_scan()
            self.l_scan.setText("Scan canaux arrêté : fréquence changée à la main.")
            return
        maintenant = time.monotonic()
        if s["etat"] == "mesure":
            if maintenant - s["t_accord"] < STABILISATION + DUREE_CANAL:
                return
            db = self.niveau_depuis(s["t_accord"] + STABILISATION)
            if db is None:
                self.suivant_canal()
                return
            bruit = self.bruit_scan(s["m"])
            s["plancher"][id(s["m"])] = min(s["plancher"].get(id(s["m"]), db), db)
            s["mesures"].append(db)
            if bruit is not None and db > bruit + self.marge:
                s.update(etat="signal", entendue=s["m"], db=db, bruit=bruit)
            else:
                self.suivant_canal()
        else:
            db = self.niveau_depuis(maintenant - 0.3)
            if db is None:
                pass                                    # pas de mesure récente : on ne conclut rien
            else:
                s["db"] = db
                if db > s["bruit"] + self.marge - HYSTERESIS:
                    s["t_silence"] = None
                elif s["t_silence"] is None:
                    s["t_silence"] = maintenant
                elif maintenant - s["t_silence"] >= REPRISE:
                    self.suivant_canal()
        self._maj_scan()

    # Scan TG : fréquences des mémoires DMR cochées, 2 s chacune ; tous les TG d'une fréquence écoutés à la fois.
    def suivant_tg(self) -> None:
        s = self.scan
        s["i"] = (s["i"] + 1) % len(s["frequences"])
        s["f"] = s["frequences"][s["i"]]
        s["jusque"] = time.monotonic() + DUREE_TG
        s["prolonge"] = False
        s["defile"], s["t_defile"] = 0, time.monotonic()
        self.ctx.regler_frequence(s["f"])
        s["f_reglee"] = round(self.ctx.frequence())     # la clé peut borner la fréquence : c'est elle qu'on surveille
        ici = [m for m in s["cochees"] if m["frequence"] == s["f"]]
        self.afficher_choisie(ici[0])
        if hasattr(s["voix"], "regler_scan"):
            s["voix"].regler_scan([(m.get("slot", 0), m.get("tg", 0)) for m in ici])

    def entendue_tg(self):
        """Appel entendu (Voix DMR ne joue que les TG cochés) : la mémoire qui lui correspond, sinon None."""
        s = self.scan
        appel = s["voix"].appel_entendu() if hasattr(s["voix"], "appel_entendu") else None
        if appel is None:
            return None
        slot, tg = appel
        ici = [m for m in s["cochees"] if m["frequence"] == s["f"]]
        return (next((m for m in ici if (not m.get("slot") or m["slot"] == slot) and m.get("tg") and m["tg"] == tg), None)
                or next((m for m in ici if not m.get("slot") or m["slot"] == slot), None) or (ici[0] if ici else None))

    def _pas_tg(self) -> None:
        s = self.scan
        if abs(round(self.ctx.frequence()) - s["f_reglee"]) > 1 or self.ctx.mode() not in (DMR, "NFM"):
            self.arreter_scan()
            self.l_scan.setText("Scan TG arrêté : fréquence ou mode changé.")
            return
        if hasattr(self.ctx, "module") and self.ctx.module(MODULE_DMR) is None:
            self.arreter_scan()
            return
        maintenant = time.monotonic()
        m = self.entendue_tg()
        if m is not None:
            s["tenue"] = maintenant + REPRISE
            if m is not s["entendue"]:
                s["entendue"] = m
                self.afficher_choisie(m)
        elif s["entendue"] is not None and maintenant > s["tenue"]:
            s["entendue"] = None
        # En attente d'un appel : les canaux scannés de la fréquence défilent à côté de la fréquence.
        if s["entendue"] is None and maintenant - s["t_defile"] >= DEFILEMENT_TG:
            ici = [x for x in s["cochees"] if x["frequence"] == s["f"]]
            s["defile"] = (s["defile"] + 1) % len(ici)
            s["t_defile"] = maintenant
            self.afficher_choisie(ici[s["defile"]])
        # Signal DMR sans appel encore lu : 1 s de plus pour lire le groupe.
        signal = s["voix"].signal_present() if hasattr(s["voix"], "signal_present") else False
        if not s["prolonge"] and signal and m is None and maintenant > s["jusque"] - 0.3:
            s["jusque"] += 1.0
            s["prolonge"] = True
        if len(s["frequences"]) > 1 and maintenant > max(s["jusque"], s["tenue"]):
            self.suivant_tg()
        self._maj_scan()

    def _pas_scan(self) -> None:
        if not self.scan:
            self.minuterie_scan.stop()
            return
        if self.scan["type"] == "canaux":
            self._pas_canaux()
        else:
            self._pas_tg()

    def _maj_scan(self) -> None:
        """Boutons utiles aux mémoires affichées, texte du scan, lignes surlignées (comme SDR Web)."""
        if not hasattr(self, "b_scan_tg"):
            return
        s = self.scan
        vues = [self.memoires[i] for i in self.visibles]
        type_ = s["type"] if s else None
        voir_c = any(m["mode"] != DMR for m in vues) or type_ == "canaux"
        self.b_scan_tg.setVisible(any(m["mode"] == DMR for m in vues) or type_ == "tg")
        self.b_scan_c.setVisible(voir_c)
        self.l_marge.setVisible(voir_c)             # isVisible() serait faux tant que le module n'est pas affiché
        self.b_scan_tg.setText("Arrêter le scan" if type_ == "tg" else "Scan TG")
        self.b_scan_tg.setChecked(type_ == "tg")
        self.b_scan_c.setText("Arrêter le scan" if type_ == "canaux" else "Scan canaux")
        self.b_scan_c.setChecked(type_ == "canaux")
        groupe = self.c_groupe.currentText()
        prefixe = f"[{groupe}] " if groupe != TOUS else ""
        if s is None:
            t = None
        elif type_ == "tg":
            e = s["entendue"]
            t = (f"{prefixe}Scan TG : {len(s['cochees'])} canal(aux) sur {len(s['frequences'])} fréquence(s) · "
                 f"{s['f'] / 1e6:.4f} MHz" + (f" · écoute : {texte_dmr(e)} · {e['nom']}" if e else " · en attente d'un appel"))
        else:
            m = s["m"]
            t = f"{prefixe}Scan canaux : {len(s['cochees'])} mémoire(s) · {m['frequence'] / 1e6:.4f} MHz {m['mode']} · {m['nom']}"
            if s["etat"] == "signal":
                t += f" · ● signal {s['db']:.0f} dBFS (+{s['db'] - s['bruit']:.0f} dB)"
                if s["t_silence"] is not None:
                    t += f" · reprise dans {max(0, REPRISE - (time.monotonic() - s['t_silence'])):.0f} s"
            else:
                t += f" · tour {s['tours']}"
        if t is not None and self.l_scan.text() != t:
            self.l_scan.setText(t)
        # La liste suit le scan : mémoires de la fréquence écoutée en cyan, appel entendu en vert.
        premiere = None
        bloque = self.table.blockSignals(True)     # couleurs et gras : pas un changement de case à cocher
        for r, i in enumerate(self.visibles):
            m = self.memoires[i]
            ici = s is not None and (m["frequence"] == s["f"] and m["mode"] == DMR and m.get("scan") is not False
                                     if type_ == "tg" else m is s["m"])
            entendue = s is not None and s.get("entendue") is m
            affichee = m is self.choisie                  # celle affichée à côté de la fréquence : en gras
            choisie = s is None and affichee
            nouvelle = any(m is x for x in self.nouvelles)
            couleur = (ENTENDUE_COULEUR if entendue else SCAN_COULEUR if ici else CHOISIE_COULEUR if choisie
                       else NOUVELLE_COULEUR if nouvelle else None)
            for c in range(self.table.columnCount()):
                item = self.table.item(r, c)
                if item is not None:
                    item.setBackground(QBrush(couleur) if couleur else QBrush())
                    if item.font().bold() != affichee:
                        f = item.font()
                        f.setBold(affichee)
                        item.setFont(f)
            if (entendue or ici) and (premiere is None or entendue):
                premiere = r
        self.table.blockSignals(bloque)
        vue = (s["f"], id(s.get("m")), id(s.get("entendue"))) if s else None
        if premiere is not None and getattr(self, "_vue_scan", None) != vue:
            self._vue_scan = vue
            self.table.scrollToItem(self.table.item(premiere, 0))
