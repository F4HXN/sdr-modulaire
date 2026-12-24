"""Fenêtre de gestion des sources.

Les clés RTL-SDR branchées sont détectées (ni modifiables ni supprimables). Les autres sources sont
nommées par l'utilisateur et se créent, se modifient et se suppriment ici : clé distante (rtl_tcp),
son du PC (entrée au choix), son réseau, fichier audio. On peut en avoir plusieurs du même type
(deux serveurs rtl_tcp, deux entrées son…)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
                               QVBoxLayout, QWidget)

from ..sources import SOURCES, lister_entrees
from ..sources.audio_source import PORT_PULSE
from ..sources.autres_sources import PORT_RTL_TCP, essayer_tcp
from ..sources.rtlsdr_source import libelle_cle, lister_cles

EN_SERVICE = QColor("#39ff9f")
TYPES = {"rtl_tcp": "RTL-SDR distante (rtl_tcp)", "son_pc": "Son du PC", "son_reseau": "Son réseau (PipeWire-Pulse)",
         "fichier_audio": "Fichier audio (WAV)"}
TYPES = {t: nom for t, nom in TYPES.items() if t in SOURCES}      # celles qui existent sur ce système
EXPLICATIONS = {
    "son_pc": "Son déjà démodulé, lu sur une entrée son de ce PC : micro, carte son reliée à un récepteur, "
              "ou ce que joue le PC (navigateur, autre logiciel).",
    "rtl_tcp": "Clé RTL-SDR branchée sur un autre PC, qui lance « rtl_tcp -a 0.0.0.0 » (port 1234). Les IQ "
               "passent par le réseau : 4,8 Mo/s à 2,4 MS/s, préférez 1 MS/s en Wi-Fi.",
    "son_reseau": "Son déjà démodulé d'un autre PC, lu par son serveur PipeWire-Pulse en TCP (port 4713, "
                  "« module-native-protocol-tcp » activé là-bas), sans pilotage.",
    "fichier_audio": "Un fichier WAV rejoué en boucle à vitesse réelle (tout taux, mono ou stéréo, ramené à "
                     "48 kHz) : pour passer un enregistrement dans les décodeurs (SSTV, FT8, fax, CW…).",
}
PORTS = {"rtl_tcp": PORT_RTL_TCP, "son_reseau": PORT_PULSE}
AVEC_ADRESSE = ("rtl_tcp", "son_reseau")


def sources_perso(r) -> list[dict]:
    """Sources nommées ; la première fois, tirées des anciens réglages (entrée son, serveur, compte SSH)."""
    if not r.sources_creees:
        r.sources_creees = True
        if not r.sources_perso:
            r.sources_perso = [{"nom": "Son du PC", "type": "son_pc", "entree": r.son_pc_entree, "hote": ""}]
    r.sources_perso = [p for p in r.sources_perso if p.get("type") in TYPES]   # types inconnus : ignorés
    return r.sources_perso


def perso_en_service(r) -> dict | None:
    """La source nommée en service : celle choisie en dernier si elle est du bon type, sinon la
    première dont le réglage correspond."""
    liste = [p for p in sources_perso(r) if p["type"] == r.source]
    p = next((p for p in liste if p["nom"] == r.source_perso), None)
    if p is None:
        cle = {"son_pc": ("entree", r.son_pc_entree), "rtl_tcp": ("hote", r.rtl_tcp_hote),
               "son_reseau": ("hote", r.son_reseau_hote), "fichier_audio": ("chemin", r.fichier_audio)}.get(r.source)
        p = next((p for p in liste if cle and p.get(cle[0], "") == cle[1]), None)
    return p


def description(p: dict) -> str:
    if p["type"] == "son_pc":
        return f"entrée : {p.get('entree') or 'par défaut'}"
    if p["type"] == "rtl_tcp":
        return f"serveur : {p.get('hote') or '—'}"
    if p["type"] == "son_reseau":
        return f"PC : {p.get('hote') or '—'}, entrée {p.get('entree') or 'par défaut'}"
    if p["type"] == "fichier_audio":
        return f"fichier : {p.get('chemin') or '—'}"
    return f"SSH : {p.get('hote') or '—'}" + (f", entrée {p['entree']}" if p.get("entree") else "")


def _texte(texte: str) -> QLabel:
    l = QLabel(texte)
    l.setWordWrap(True)
    l.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return l


class DialogueSource(QDialog):
    """Nouvelle source, ou modification d'une source nommée."""

    def __init__(self, parent, fenetre, p: dict | None, noms_pris: set[str]) -> None:
        super().__init__(parent)
        self.fenetre, self.noms_pris = fenetre, noms_pris
        self.setWindowTitle("Modifier la source" if p else "Nouvelle source")
        self.setMinimumSize(560, 360)
        p = p or {"nom": "", "type": "rtl_tcp", "entree": "", "hote": ""}
        f = QFormLayout(self)
        self.e_nom = QLineEdit(p["nom"])
        self.e_nom.setPlaceholderText("ex. Clé du grenier")
        f.addRow("Nom", self.e_nom)
        self.c_type = QComboBox()
        for t, texte in TYPES.items():
            self.c_type.addItem(texte, t)
        self.c_type.setCurrentIndex(self.c_type.findData(p["type"]))
        f.addRow("Type", self.c_type)
        self.l_aide = _texte("")
        self.l_aide.setMinimumHeight(self.l_aide.fontMetrics().lineSpacing() * 3 + 6)   # texte d'aide jamais coupé
        f.addRow(self.l_aide)

        self.c_entree = QComboBox()             # son du PC : entrées de ce PC
        self.c_entree.addItem("Entrée par défaut", "")
        for e in lister_entrees():
            self.c_entree.addItem(e["description"], e["nom"])
            self.c_entree.setItemData(self.c_entree.count() - 1, e["nom"], Qt.ToolTipRole)
        if p["type"] == "son_pc" and p.get("entree") and self.c_entree.findData(p["entree"]) < 0:
            self.c_entree.addItem(f"{p['entree']} (absente)", p["entree"])
        self.c_entree.setCurrentIndex(max(0, self.c_entree.findData(p.get("entree", "") if p["type"] == "son_pc" else "")))
        f.addRow("Entrée", self.c_entree)

        self.e_hote = QLineEdit(p.get("hote", ""))
        f.addRow("Adresse", self.e_hote)
        self.e_distante = QLineEdit(p.get("entree", "") if p["type"] == "son_reseau" else "")
        self.e_distante.setPlaceholderText("vide = entrée par défaut du PC distant")
        f.addRow("Entrée son", self.e_distante)
        self.ligne_chemin = QWidget()
        lc = QHBoxLayout(self.ligne_chemin)
        lc.setContentsMargins(0, 0, 0, 0)
        self.e_chemin = QLineEdit(p.get("chemin", ""))
        self.e_chemin.setPlaceholderText("fichier .wav")
        b_parcourir = QPushButton("Parcourir…")
        b_parcourir.clicked.connect(self._parcourir)
        lc.addWidget(self.e_chemin, 1)
        lc.addWidget(b_parcourir)
        f.addRow("Fichier", self.ligne_chemin)
        self.b_essai = QPushButton("Tester la connexion")
        self.b_essai.clicked.connect(self._tester)
        self.l_essai = _texte("")
        self.l_essai.setMinimumHeight(self.l_essai.fontMetrics().lineSpacing() * 2 + 4)   # message SSH sur 2 lignes
        f.addRow(self.b_essai, self.l_essai)
        self.l_erreur = QLabel()
        self.l_erreur.setStyleSheet("color: #ff7a7a")
        f.addRow(self.l_erreur)
        boutons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        boutons.button(QDialogButtonBox.Ok).setText("Enregistrer")
        boutons.button(QDialogButtonBox.Cancel).setText("Annuler")
        boutons.accepted.connect(self._valider)
        boutons.rejected.connect(self.reject)
        f.addRow(boutons)
        self.form = f
        self.c_type.currentIndexChanged.connect(self._voir)
        self._voir()

    def _type(self) -> str:
        return self.c_type.currentData()

    def _voir(self, *_) -> None:
        t = self._type()
        self.l_aide.setText(EXPLICATIONS[t])
        for w, visible in ((self.c_entree, t == "son_pc"), (self.e_hote, t in AVEC_ADRESSE),
                           (self.e_distante, t == "son_reseau"), (self.ligne_chemin, t == "fichier_audio"),
                           (self.b_essai, t in AVEC_ADRESSE)):
            self.form.setRowVisible(w, visible)
        self.e_hote.setPlaceholderText({"rtl_tcp": "machine[:port], ex. 192.168.0.20 (port 1234 par défaut)",
                                        "son_reseau": "machine[:port], ex. 192.168.0.20 (port 4713 par défaut)"}
                                       .get(t, ""))
        if not self.e_nom.text().strip() or self.e_nom.text() in TYPES.values():
            self.e_nom.setText(TYPES[t])
        self.l_essai.clear()
        self.adjustSize()                       # hauteur recalculée : rangées affichées ou masquées

    def _parcourir(self) -> None:
        chemin, _ = QFileDialog.getOpenFileName(self, "Fichier audio", self.e_chemin.text() or "",
                                                "Fichiers WAV (*.wav *.WAV);;Tous les fichiers (*)")
        if chemin:
            self.e_chemin.setText(chemin)
            if not self.e_nom.text().strip() or self.e_nom.text() in TYPES.values():
                self.e_nom.setText(chemin.rsplit("/", 1)[-1])

    def _tester(self) -> bool:
        hote, t = self.e_hote.text().strip(), self._type()
        if not hote:
            self.l_essai.setText("Indique l'adresse.")
            return False
        from PySide6.QtWidgets import QApplication
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            erreur = essayer_tcp(hote, PORTS[t], b"RTL0" if t == "rtl_tcp" else b"")
        finally:
            QApplication.restoreOverrideCursor()
        self.l_essai.setText("✓ Connexion réussie." if not erreur else f"✗ {erreur}")
        self.l_essai.setStyleSheet(f"color: {'#39ff9f' if not erreur else '#ff7a7a'}")
        return not erreur

    def _valider(self) -> None:
        nom, t, hote = self.e_nom.text().strip(), self._type(), self.e_hote.text().strip()
        if not nom:
            self.l_erreur.setText("Donne un nom à la source.")
        elif nom in self.noms_pris:
            self.l_erreur.setText(f"Une autre source s'appelle déjà « {nom} ».")
        elif t in AVEC_ADRESSE and not hote:
            self.l_erreur.setText("Indique l'adresse.")
        elif t == "fichier_audio" and not self.e_chemin.text().strip():
            self.l_erreur.setText("Choisis le fichier WAV.")
        else:
            self.accept()

    def resultat(self) -> dict:
        t = self._type()
        return {"nom": self.e_nom.text().strip(), "type": t,
                "entree": self.c_entree.currentData() if t == "son_pc"
                else self.e_distante.text().strip() if t == "son_reseau" else "",
                "hote": self.e_hote.text().strip() if t in AVEC_ADRESSE else "",
                "chemin": self.e_chemin.text().strip() if t == "fichier_audio" else ""}


class DialogueSources(QDialog):
    def __init__(self, fenetre) -> None:
        super().__init__(fenetre)
        self.fenetre = fenetre
        self.setWindowTitle("Gestion des sources")
        self.resize(780, 440)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Les clés RTL-SDR branchées sont trouvées toutes seules ; les autres sources "
                             "s'ajoutent, se modifient et se suppriment ici."))
        milieu = QHBoxLayout()
        self.liste = QListWidget()
        self.liste.setFixedWidth(300)
        milieu.addWidget(self.liste)
        droite = QVBoxLayout()
        self.l_detail = _texte("")
        self.l_detail.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        droite.addWidget(self.l_detail, 1)
        self.b_materiel = QPushButton("Informations sur le matériel…")
        self.b_materiel.clicked.connect(self.fenetre._afficher_materiel)
        droite.addWidget(self.b_materiel, 0, Qt.AlignLeft)
        milieu.addLayout(droite, 1)
        lay.addLayout(milieu, 1)

        gestion = QHBoxLayout()
        self.b_ajouter = QPushButton("Ajouter…")
        self.b_ajouter.clicked.connect(self._ajouter)
        self.b_modifier = QPushButton("Modifier…")
        self.b_modifier.clicked.connect(self._modifier)
        self.b_supprimer = QPushButton("Supprimer")
        self.b_supprimer.clicked.connect(self._supprimer)
        b_maj = QPushButton("Actualiser")
        b_maj.setToolTip("Chercher à nouveau les clés RTL-SDR branchées")
        b_maj.clicked.connect(self._remplir)
        for b in (self.b_ajouter, self.b_modifier, self.b_supprimer, b_maj):
            gestion.addWidget(b)
        gestion.addStretch(1)
        lay.addLayout(gestion)

        self.etat = QLabel()
        lay.addWidget(self.etat)
        bas = QHBoxLayout()
        bas.addStretch(1)
        self.b_utiliser = QPushButton("Utiliser cette source")
        self.b_utiliser.clicked.connect(self._utiliser)
        bas.addWidget(self.b_utiliser)
        self.b_marche = QPushButton("▶ Démarrer la source")
        self.b_marche.setDefault(True)
        self.b_marche.setToolTip("Passe sur la source choisie si besoin, puis démarre la réception")
        self.b_marche.clicked.connect(self._marche)
        bas.addWidget(self.b_marche)
        fermer = QPushButton("Fermer")
        fermer.clicked.connect(self.accept)
        bas.addWidget(fermer)
        lay.addLayout(bas)

        self.liste.currentItemChanged.connect(self._afficher)
        self.liste.itemDoubleClicked.connect(lambda _: self._modifier())
        self._remplir()

    # ------------------------------------------------------------------ liste
    def _cle_en_service(self, c: dict) -> bool:
        r = self.fenetre.reglages
        if r.source != "rtlsdr":
            return False
        doublon = sum(x["serie"] == c["serie"] for x in self.cles) > 1
        return ((c["serie"] == r.rtlsdr_serie or (not r.rtlsdr_serie and c["index"] == 0))
                and (not doublon or c["index"] == r.rtlsdr_index))

    def _remplir(self, choisir=None) -> None:
        r = self.fenetre.reglages
        self.cles = lister_cles()
        actuel = perso_en_service(r)
        elements = [(libelle_cle(c, self.cles), ("cle", c), self._cle_en_service(c)) for c in self.cles]
        if not self.cles:
            elements.append(("RTL-SDR : aucune clé détectée", ("aucune", None), False))
        elements += [(p["nom"], ("perso", p), p is actuel) for p in sources_perso(r)]
        self.liste.blockSignals(True)
        self.liste.clear()
        rang = None
        for k, (texte, donnee, actif) in enumerate(elements):
            item = QListWidgetItem(("● " if actif else "    ") + texte)
            item.setData(Qt.UserRole, donnee)
            item.setData(Qt.UserRole + 1, actif)
            if actif:
                item.setForeground(EN_SERVICE)
                item.setToolTip("Source en service")
                self.etat.setText(f"En service : {texte} ({'en marche' if self.fenetre.moteur.actif else 'arrêtée'})")
            if (choisir is not None and donnee[1] is choisir) or (choisir is None and actif):
                rang = k
            self.liste.addItem(item)
        self.liste.blockSignals(False)
        self.liste.setCurrentRow(rang or 0)
        self._afficher()

    def _choix(self):
        item = self.liste.currentItem()
        return item.data(Qt.UserRole) if item else ("aucune", None)

    def _afficher(self, *_) -> None:
        genre, x = self._choix()
        if genre == "cle":
            self.l_detail.setText("<br>".join([
                f"<b>{libelle_cle(x, self.cles)}</b>", "Clé RTL-SDR branchée (trouvée toute seule).",
                f"Fabricant : {x['fabricant'] or '—'}", f"Produit : {x['produit'] or x['nom'] or '—'}",
                f"Numéro de série : {x['serie'] or '—'}", f"Position USB : clé {x['index'] + 1}"]))
        elif genre == "perso":
            self.l_detail.setText(f"<b>{x['nom']}</b><br>{TYPES[x['type']]}<br>{description(x)}"
                                  f"<br><br>{EXPLICATIONS[x['type']]}")
        else:
            self.l_detail.setText("Aucune clé RTL-SDR détectée.<br><br>Branche la clé puis clique « Actualiser ». "
                                  "Si elle n'apparaît toujours pas, " + (
                                  "installe son pilote : menu Démarrer → SDR Modulaire → Pilote de la clé RTL-SDR."
                                  if sys.platform == "win32" else
                                  "un autre logiciel l'utilise peut-être, ou le pilote DVB-T du système la bloque "
                                  "(blacklist dvb_usb_rtl28xxu)."))
        self.b_materiel.setVisible(genre == "cle")
        self.b_modifier.setEnabled(genre == "perso")
        self.b_supprimer.setEnabled(genre == "perso")
        self.b_utiliser.setEnabled(genre != "aucune")
        self._maj_marche()

    def _choisie_en_service(self) -> bool:
        item = self.liste.currentItem()
        return bool(item and item.data(Qt.UserRole + 1))

    def _maj_marche(self) -> None:
        tourne = self._choisie_en_service() and self.fenetre.moteur.actif
        self.b_marche.setText("■ Arrêter la source" if tourne else "▶ Démarrer la source")
        self.b_marche.setEnabled(self._choix()[0] != "aucune")

    def _marche(self) -> None:
        """Démarrer la source choisie (en passant dessus si besoin), ou l'arrêter si elle tourne."""
        m = self.fenetre.moteur
        if self._choisie_en_service() and m.actif:
            m.arreter()
        else:
            if not self._choisie_en_service():
                self._utiliser()
                if not self._choisie_en_service():      # passage refusé (connexion SSH…)
                    return
            if not m.actif:
                self.fenetre.demarrer()
        self._remplir()

    # ------------------------------------------------------------------ gestion
    def _noms(self, sauf=None) -> set[str]:
        return {p["nom"] for p in sources_perso(self.fenetre.reglages) if p is not sauf}

    def _ajouter(self) -> None:
        d = DialogueSource(self, self.fenetre, None, self._noms())
        if d.exec() == QDialog.Accepted:
            p = d.resultat()
            sources_perso(self.fenetre.reglages).append(p)
            self._enregistrer(p)

    def _modifier(self) -> None:
        genre, p = self._choix()
        if genre != "perso":
            return
        r = self.fenetre.reglages
        etait = perso_en_service(r) is p
        d = DialogueSource(self, self.fenetre, p, self._noms(sauf=p))
        if d.exec() != QDialog.Accepted:
            return
        nouveau = d.resultat()
        p.clear()
        p.update(nouveau)
        if etait:                       # source en service modifiée : elle repart avec ses nouveaux réglages
            self.fenetre.utiliser_source(p["type"], profil=p)
        self._enregistrer(p)

    def _supprimer(self) -> None:
        genre, p = self._choix()
        if genre != "perso":
            return
        r = self.fenetre.reglages
        if perso_en_service(r) is p:
            QMessageBox.information(self, "Sources", f"« {p['nom']} » est la source en service : "
                                    "choisis-en une autre avant de la supprimer.")
            return
        if QMessageBox.question(self, "Sources", f"Supprimer la source « {p['nom']} » ?") != QMessageBox.Yes:
            return
        r.sources_perso = [x for x in sources_perso(r) if x is not p]
        self._enregistrer()

    def _enregistrer(self, choisir=None) -> None:
        try:
            self.fenetre.reglages.sauver()
        except OSError:
            pass
        self._remplir(choisir)

    def _utiliser(self) -> None:
        genre, x = self._choix()
        if genre == "cle":
            self.fenetre.utiliser_source("rtlsdr", index=x["index"], serie=x["serie"])
        elif genre == "perso":
            self.fenetre.utiliser_source(x["type"], profil=x)
        self._remplir()
