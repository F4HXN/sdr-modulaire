"""Fenêtre principale."""

from __future__ import annotations

import logging
import time

import numpy as np
from PySide6.QtCore import QByteArray, QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QShortcut
from PySide6.QtWidgets import (QComboBox, QInputDialog, QDockWidget, QFrame, QLabel, QMainWindow,
                               QMessageBox, QAbstractScrollArea, QScrollArea, QSizePolicy, QSlider, QStyle, QToolButton, QVBoxLayout, QWidget)

from .. import __version__
from ..audio import SortieAudio
from ..bus import Bus
from ..config import PAS_ACCORD, Reglages
from ..demods import decouvrir
from ..modules import Contexte, GestionnaireModules
from ..moteur import Moteur
from ..sources import SOURCES, TOUTES_SOURCES, lister_entrees
from ..sources.audio_source import plage_filtre
from ..sources.rtlsdr_source import libelle_cle, lister_cles
from .afficheur import AfficheurFrequence
from .dialogue_modules import DialogueModules
from .panneau import PanneauReglages, texte_plages
from .vue_spectre import VueSpectre

log = logging.getLogger(__name__)


def extensible(widget: QWidget) -> bool:
    """Vrai si le module a de quoi s'allonger en hauteur : lui-même en « Expanding », ou une zone
    défilante (liste, tableau, journal) qui s'étire sans plafond. Une zone plafonnée (texte du
    décodeur CW sur trois lignes) ne compte pas."""
    etire = lambda w: bool(w.sizePolicy().verticalPolicy().value & QSizePolicy.PolicyFlag.ExpandFlag.value)
    if etire(widget):
        return True
    return any(etire(z) and z.maximumHeight() > 2000 for z in widget.findChildren(QAbstractScrollArea)
               if not z.isHidden())


class DockModule(QDockWidget):
    ferme = Signal(str)

    def __init__(self, nom: str, widget: QWidget, parent) -> None:
        super().__init__(nom, parent)
        self.nom = nom
        self.contenu = widget             # widget du module (sa politique de taille guide l'ajustement)
        # Nom propre à la colonne qui défile : les dispositions d'avant (« module_… » dans la fenêtre
        # principale) ne doivent pas les en sortir à la restauration.
        self.setObjectName(f"colonne_module_{nom}")

        cadre = QFrame()
        cadre.setObjectName("cadre_module")
        cadre.setStyleSheet("""
            QFrame#cadre_module {
                background-color: #081020;
                border: 1px solid rgba(80, 163, 255, 77);
                border-radius: 12px;
            }
        """)
        contenu = QVBoxLayout(cadre)
        contenu.setContentsMargins(10, 10, 10, 10)
        contenu.addWidget(widget)
        # Un module qui ne s'allonge pas (S-mètre, CW…) garde un cadre ajusté : la hauteur en trop
        # passe sous le cadre, pas en vide à l'intérieur.
        self.extensible = extensible(widget)
        support = QWidget()
        pile = QVBoxLayout(support)
        pile.setContentsMargins(0, 0, 0, 0)
        pile.addWidget(cadre, 1 if self.extensible else 0)
        if not self.extensible:
            pile.addStretch(1)
        self.setWidget(support)

    def closeEvent(self, ev) -> None:
        self.ferme.emit(self.nom)
        super().closeEvent(ev)


class FenetrePrincipale(QMainWindow):
    _erreur_module = Signal(object, str)
    SILENCE_RADIO = 1.5           # s après un réglage local pendant lesquels on ne relit pas l'IC-7300
    _t_reglage_local = 0.0
    _suivi_en_cours = False       # vrai pendant que l'on recopie ici un réglage lu sur la radio

    def __init__(self, source: str | None = None) -> None:
        super().__init__()
        self.reglages = r = Reglages.charger()
        if source:                       # source imposée (tests automatiques)
            r.source = source
        elif r.source not in SOURCES:    # anciens réglages (source simulée retirée) : retour à la clé
            r.source = "rtlsdr"
        self.bus = Bus()
        self.bus.sur_erreur = lambda rappel, exc: self._erreur_module.emit(rappel, str(exc))
        self.modes = decouvrir()
        if r.mode not in self.modes:
            r.mode = next(iter(self.modes))

        self.infos_materiel: dict = {}
        self.sortie = SortieAudio()
        self.moteur = Moteur(self.bus, self.modes, self.sortie)
        m = self.moteur
        m.centre, m.taux, m.decalage = r.centre, r.taux, r.decalage
        m.convertisseur = r.convertisseur
        m.volume, m.squelch, m.agc_actif = r.volume, r.squelch, r.agc
        m.taille_fft, m.moyennage, m.zoom = r.taille_fft, r.moyennage, r.zoom
        m.zoom_audio = r.zoom_audio

        self._construire_interface()
        self._connecter()
        self._changer_volume(r.volume)

        self.modules = GestionnaireModules(Contexte(self.bus, self))
        self.modules.decouvrir()
        self.docks: dict[str, DockModule] = {}
        for nom in list(r.modules_actifs):
            if nom in self.modules.classes:
                self.activer_module(nom, silencieux=True)

        if r.geometrie:
            self.restoreGeometry(QByteArray.fromBase64(r.geometrie.encode()))
        else:
            self.resize(1280, 800)
        if r.etat_fenetre:
            self.restoreState(QByteArray.fromBase64(r.etat_fenetre.encode()))
        if r.etat_modules:
            self.zone_modules.restoreState(QByteArray.fromBase64(r.etat_modules.encode()))
        for dock in self.docks.values():               # sécurité : tout module reste dans la colonne
            if dock.parent() is not self.zone_modules:
                self.removeDockWidget(dock)
                dock.setParent(self.zone_modules)
                self.zone_modules.addDockWidget(Qt.RightDockWidgetArea, dock)
                dock.show()
        self.dock_modules.setVisible(bool(self.docks))
        self._ajuster_docks_plus_tard()

        self.regler_mode(r.mode)
        self.vue.regler_niveaux(r.niveau_min, r.niveau_max)
        self._maj_vfo()
        if not self.sortie.disponible:
            self.statusBar().showMessage(self.sortie.erreur, 10_000)

    # ================================================================ interface
    def _construire_interface(self) -> None:
        r = self.reglages
        barre = self.addToolBar("Principal")
        barre.setObjectName("barre_principale")
        barre.setMovable(False)

        self.b_marche = QToolButton()
        self.b_marche.setCheckable(True)
        self.b_marche.setText("▶ Démarrer")
        self.b_marche.setMinimumWidth(110)
        barre.addWidget(self.b_marche)
        barre.addSeparator()

        self.afficheur = AfficheurFrequence()
        barre.addWidget(self.afficheur)
        # Canal affiché à côté de la fréquence par un module (ex. scanner de mémoires), vide sinon.
        self.l_canal = QLabel()
        self.l_canal.setStyleSheet("QLabel { color: #ffb300; font: bold 13pt 'DejaVu Sans Mono'; padding: 0 8px; }")
        self.a_canal = barre.addWidget(self.l_canal)       # dans une barre d'outils, on masque l'action
        self.a_canal.setVisible(False)
        barre.addSeparator()

        barre.addWidget(QLabel(" Mode "))
        self.c_mode = QComboBox()
        self.c_mode.addItems(list(self.modes))
        barre.addWidget(self.c_mode)

        barre.addWidget(QLabel("  Pas "))
        self.c_pas = QComboBox()
        for p in PAS_ACCORD:
            self.c_pas.addItem(self._texte_pas(p), p)
        self.c_pas.setCurrentIndex(max(0, self.c_pas.findData(self._pas_actuel())))
        barre.addWidget(self.c_pas)
        barre.addSeparator()

        # Volume du son sur les haut-parleurs, toujours à portée (synchronisé avec le panneau).
        barre.addWidget(QLabel(" Volume "))
        self.s_volume = QSlider(Qt.Horizontal)
        self.s_volume.setRange(0, 100)
        self.s_volume.setValue(int(round(r.volume * 100)))
        self.s_volume.setFixedWidth(130)
        self.s_volume.setToolTip("Volume audio")
        barre.addWidget(self.s_volume)
        self.l_volume = QLabel()
        self.l_volume.setMinimumWidth(44)
        barre.addWidget(self.l_volume)
        self.b_muet = QToolButton()
        self.b_muet.setCheckable(True)
        self.b_muet.setText("Muet")
        self.b_muet.setToolTip("Couper / rétablir le son des haut-parleurs (les modules reçoivent toujours l'audio)")
        barre.addWidget(self.b_muet)

        self.vue = VueSpectre()
        self.setCentralWidget(self.vue)

        self.panneau = PanneauReglages(r)
        defil = QScrollArea()
        defil.setWidget(self.panneau)
        defil.setWidgetResizable(True)
        defil.setMinimumWidth(300)
        dock = QDockWidget("Réglages", self)
        dock.setObjectName("dock_reglages")
        dock.setWidget(defil)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        self.addDockWidget(Qt.LeftDockWidgetArea, dock)

        # Modules : leurs docks vivent dans une fenêtre intérieure placée dans une zone qui défile,
        # pour qu'une longue colonne de modules reste accessible (molette, barre de défilement).
        # On peut toujours détacher, déplacer ou fermer chaque module.
        self.zone_modules = QMainWindow()
        self.zone_modules.setWindowFlags(Qt.Widget)
        self.zone_modules.setDockNestingEnabled(True)
        vide = QWidget()
        vide.setMaximumSize(0, 0)
        self.zone_modules.setCentralWidget(vide)
        self.defil_modules = QScrollArea()
        self.defil_modules.setWidget(self.zone_modules)
        self.defil_modules.setWidgetResizable(True)
        self.defil_modules.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.defil_modules.setFrameShape(QFrame.NoFrame)
        self.dock_modules = QDockWidget("Modules", self)
        self.dock_modules.setObjectName("dock_modules")
        self.dock_modules.setWidget(self.defil_modules)
        self.dock_modules.setTitleBarWidget(QWidget())
        self.dock_modules.setFeatures(QDockWidget.NoDockWidgetFeatures)
        self.addDockWidget(Qt.RightDockWidgetArea, self.dock_modules)
        self.dock_modules.hide()
        self.defil_modules.viewport().installEventFilter(self)   # hauteur visible changée : on réajuste

        # menus
        menu = self.menuBar().addMenu("&Fichier")
        menu.addAction("Quitter", QKeySequence.Quit, self.close)

        self.menu_source = self.menuBar().addMenu("&Source")
        self.menu_source.aboutToShow.connect(self._remplir_menu_source)
        self._groupe_source = None
        self._remplir_menu_source()

        self.menu_modules = self.menuBar().addMenu("&Modules")
        self.menu_modules.aboutToShow.connect(self._remplir_menu_modules)

        menu = self.menuBar().addMenu("&Aide")
        menu.addAction("À propos", self._a_propos)

        self._avertissement = ""
        self.lbl_source = QLabel()
        self.statusBar().addPermanentWidget(self.lbl_source)
        self._maj_statut()

        for touche, n in ((Qt.Key_Up, 1), (Qt.Key_Down, -1), (Qt.Key_PageUp, 10), (Qt.Key_PageDown, -10)):
            QShortcut(QKeySequence(touche), self, activated=lambda n=n: self._pas(n))

    def _connecter(self) -> None:
        m, p = self.moteur, self.panneau
        m.spectre_pret.connect(self.vue.maj)
        m.niveau.connect(p.afficher_niveau)
        m.erreur.connect(self._erreur_moteur)
        m.en_marche.connect(self._etat_marche)
        self._erreur_module.connect(self._sur_erreur_module)

        self.b_marche.clicked.connect(self._basculer_marche)
        self.afficheur.frequence_demandee.connect(self.regler_frequence)
        self.vue.clic_frequence.connect(self._clic_spectre)
        self.vue.molette.connect(self._pas)
        self.c_mode.currentTextChanged.connect(self.regler_mode)
        self.c_pas.currentIndexChanged.connect(lambda _: setattr(self.reglages, self._cle_pas(), self.c_pas.currentData()))

        p.taux_change.connect(self._changer_taux)
        p.gain_change.connect(self._changer_gain)
        p.ppm_change.connect(lambda v: self._source("ppm", "regler_ppm", v))
        p.direct_change.connect(lambda v: self._source("echantillonnage_direct", "regler_echantillonnage_direct", v))
        p.convertisseur_change.connect(self._changer_convertisseur)
        p.bias_t_change.connect(lambda v: self._source("bias_t", "regler_bias_t", v))
        p.largeur_change.connect(self._changer_largeur)
        p.agc_change.connect(lambda v: self._param("agc", "agc_actif", v))
        p.squelch_change.connect(self._changer_squelch)
        p.volume_change.connect(self._changer_volume)
        self.s_volume.valueChanged.connect(lambda v: self._changer_volume(v / 100))
        self.b_muet.toggled.connect(lambda _: self._changer_volume(self.reglages.volume))
        p.fft_change.connect(lambda v: self._param("taille_fft", "taille_fft", v))
        p.moyennage_change.connect(lambda v: self._param("moyennage", "moyennage", v))
        p.zoom_change.connect(self._changer_zoom)
        p.niveaux_change.connect(self._changer_niveaux)
        p.auto_echelle.connect(self._echelle_auto)
        p.ajuster_gain.connect(self._ajuster_gain)
        self._ajustement = None
        self._minuterie_sat = QTimer(self, interval=500, timeout=self._maj_saturation)
        self._minuterie_sat.start()
        self._minuterie_radio = QTimer(self, interval=250, timeout=self._suivre_radio)
        self._minuterie_radio.start()

    @staticmethod
    def _texte_pas(p: int) -> str:
        if p >= 1_000_000:
            return f"{p / 1e6:g} MHz"
        if p >= 1000:
            return f"{p / 1e3:g} kHz"
        return f"{p} Hz"

    # ================================================================ accord
    def _bande(self) -> tuple[float, float]:
        d = self.modes[self.reglages.mode]()
        d.largeur = self.reglages.largeurs.get(self.reglages.mode, d.largeur_defaut)
        return d.bande()

    def regler_frequence(self, f: float) -> None:
        r = self.reglages
        f = max(0.0, float(f))
        if r.source == "ic7300":
            # la fréquence est celle de la radio : envoyée par CI-V, pas de recentrage de clé
            if not 30_000 <= f <= 74_800_000:
                self._maj_vfo()     # hors de la couverture de l'IC-7300 : on garde la fréquence actuelle
                return
            r.centre, r.decalage = f, 0.0
            self.moteur.centre, self.moteur.decalage = f, 0.0
            if not self._suivi_en_cours:
                self._t_reglage_local = time.monotonic()
            self.moteur.commande_source("regler_frequence", f)
            self._maj_vfo()
            return
        bas, haut = self._bande()
        limite = r.taux / 2 * 0.92
        if f + bas < r.centre - limite or f + haut > r.centre + limite:
            # hors de la bande visible : on recentre, VFO légèrement à droite du centre (évite le pic DC)
            centre = max(0.0, f - r.taux * 0.1)
            plages = self._plages()
            if plages and not r.echantillonnage_direct:
                # À la limite d'une bande, le décalage du VFO ne doit pas
                # entraîner le tuner hors de sa plage de fonctionnement.
                candidats = [min(max(f, mini), maxi) for mini, maxi in plages]
                proche = min(candidats, key=lambda candidat: abs(candidat - f))
                mini, maxi = next((lo, hi) for lo, hi in plages if lo <= proche <= hi)
                centre = min(max(centre, mini), maxi)
            if centre != r.centre:
                r.centre = centre
                self.moteur.regler_centre(centre)
            # centre bloqué (bord de la plage du tuner, relecture d'un fichier IQ) : le VFO reste dans la bande
            f = min(max(f, r.centre - limite - bas), r.centre + limite - haut)
        r.decalage = f - r.centre
        self.moteur.decalage = r.decalage
        self._maj_vfo()

    def _clic_spectre(self, f: float) -> None:
        if self.reglages.source in ("son_pc", "ic7300"):
            return              # spectre du son (0–24 kHz), en marche ou non : un clic n'y désigne pas une fréquence radio
        pas = self._pas_actuel()
        self.regler_frequence(round(f / pas) * pas)

    def _cle_pas(self) -> str:
        """Le pas d'accord est gardé à part pour l'IC-7300 (HF : 100 Hz) et pour la clé (VHF : 12,5 kHz)."""
        return "pas_ic7300" if self.reglages.source == "ic7300" else "pas"

    def _pas_actuel(self) -> int:
        return getattr(self.reglages, self._cle_pas())

    def _afficher_pas(self) -> None:
        self.c_pas.blockSignals(True)
        self.c_pas.setCurrentIndex(max(0, self.c_pas.findData(self._pas_actuel())))
        self.c_pas.blockSignals(False)

    def _pas(self, n: int) -> None:
        pas = self._pas_actuel()
        base = round(self.reglages.frequence / pas) * pas
        self.regler_frequence(base + n * pas)

    def regler_mode(self, mode: str) -> None:
        if mode not in self.modes:
            return
        r = self.reglages
        r.mode = mode
        classe = self.modes[mode]
        largeur = r.largeurs.get(mode, classe.largeur_defaut)
        self.panneau.regler_demod(classe.largeur_min, classe.largeur_max, classe.pas_largeur, largeur)
        self.moteur.regler_mode(mode, largeur)
        if self._ic7300():
            self._plage_filtre_radio(mode)
        if r.source == "ic7300":
            if not self._suivi_en_cours:
                self._t_reglage_local = time.monotonic()
            self.moteur.commande_source("regler_mode", mode)
        if self.c_mode.currentText() != mode:
            self.c_mode.blockSignals(True)
            self.c_mode.setCurrentText(mode)
            self.c_mode.blockSignals(False)
        self._maj_vfo()

    def _suivre_radio(self) -> None:
        """Source IC-7300 : la fréquence et le mode changés sur la radio (ou dans IC-7300 Scope) suivent ici."""
        src = self.moteur.source
        if not (self.moteur.actif and self.reglages.source == "ic7300" and hasattr(src, "frequence_radio")):
            return
        # Réglage fait ici il y a peu : la source ne l'a peut-être pas encore pris en compte
        # (il passe par le thread de lecture) ; relire la radio maintenant le défairait.
        if time.monotonic() - self._t_reglage_local < self.SILENCE_RADIO:
            return
        f, mode = src.frequence_radio, src.mode_radio
        self._suivi_en_cours = True
        try:
            if mode and mode != self.reglages.mode:
                self.regler_mode(mode)
            if f and f != round(self.reglages.frequence):
                self.regler_frequence(f)
        finally:
            self._suivi_en_cours = False
        p = self.panneau
        if src.gain_rf_radio is not None:
            p.afficher_gain(src.gain_rf_radio * 100 / 255)
        if src.sql_radio is not None:
            p.afficher_squelch(-120 + src.sql_radio * 120 / 255)
        if src.largeur_radio is not None and p.largeur.isEnabled() and not p.largeur.hasFocus():
            p.afficher_largeur(src.largeur_radio)
        if src.etat_cat != getattr(self, "_etat_cat", None):
            self._etat_cat = src.etat_cat
            self._maj_statut()

    def _plage_filtre_radio(self, mode: str) -> None:
        """Bande passante = filtre de l'IC-7300 : ses crans dans ce mode (fixe en FM)."""
        plage = plage_filtre(mode)
        src = self.moteur.source
        actuelle = getattr(src, "largeur_radio", None)
        if plage is None:
            self.panneau.regler_demod(15_000, 15_000, 1, 15_000)    # FM : filtre fixe
            return
        mini, maxi, pas = plage
        self.panneau.regler_demod(mini, maxi, pas, actuelle if actuelle else min(max(2_400, mini), maxi))

    def _basculer_reglages_radio(self, actif: bool) -> None:
        """Source IC-7300 en marche : squelch, gain RF et bande passante règlent la radio.
        À l'arrêt, le panneau reprend les réglages locaux (squelch en dBFS, gain de la clé)."""
        r, p = self.reglages, self.panneau
        if actif:
            self.moteur.squelch = -120.0        # pas de squelch local : celui de la radio commande
            p.mode_ic7300(True, -120.0)
            self._plage_filtre_radio(r.mode)
        else:
            self.moteur.squelch = r.squelch
            p.mode_ic7300(False, r.squelch)
            p.gain_auto.blockSignals(True)
            p.gain_auto.setChecked(r.gain is None)
            p.gain_auto.blockSignals(False)
            p._maj_libelles()
            self.regler_mode(r.mode)            # bande passante du démodulateur

    def afficher_canal(self, texte: str | None) -> None:
        """Texte affiché à côté de la fréquence (None ou vide : rien)."""
        self.l_canal.setText(texte or "")
        self.a_canal.setVisible(bool(texte))

    def _maj_vfo(self) -> None:
        r = self.reglages
        f = r.frequence
        bas, haut = self._bande()
        plages = self._plages()
        hors = bool(plages) and not any(a <= f <= b for a, b in plages)
        self.afficheur.hors_plage = hors
        self._avertissement = f"⚠ Hors couverture du tuner ({texte_plages(plages)})" if hors else ""
        self._maj_statut()
        self.afficheur.setToolTip(f"Hors couverture : {texte_plages(plages)}" if hors else
                                  "Molette sur un chiffre pour le modifier · clic haut/bas : ± · double-clic : saisie")
        self.afficheur.regler(f)
        self.vue.regler_vfo(f, bas, haut)
        self.setWindowTitle(f"SDR Modulaire — {f / 1e6:.6f} MHz {r.mode}")
        self.bus.publier("vfo", f, r.mode)

    # ================================================================ réglages
    def _param(self, cle: str, attr: str, valeur) -> None:
        setattr(self.reglages, cle, valeur)
        setattr(self.moteur, attr, valeur)

    def _changer_volume(self, v: float) -> None:
        """Volume réglé depuis la barre ou le panneau : les deux curseurs restent d'accord."""
        self.reglages.volume = v
        self.moteur.volume = 0.0 if self.b_muet.isChecked() else v
        pourcent = int(round(v * 100))
        for curseur in (self.s_volume, self.panneau.volume):
            if curseur.value() != pourcent:
                curseur.blockSignals(True)
                curseur.setValue(pourcent)
                curseur.blockSignals(False)
        self.l_volume.setText(f"{pourcent} %")
        self.l_volume.setEnabled(not self.b_muet.isChecked())

    def _changer_zoom(self, v: float) -> None:
        if getattr(self, "_largeurs_audio", False):
            self.reglages.zoom_audio = self.moteur.zoom_audio = v
        else:
            self._param("zoom", "zoom", v)

    def _plages(self) -> list[tuple[float, float]]:
        """Plages du tuner ramenées aux fréquences affichées (décalage du convertisseur HF)."""
        c = self.reglages.convertisseur
        return [(max(0.0, a - c), b - c) for a, b in (self.infos_materiel.get("plages") or []) if b - c > 0]

    def _changer_convertisseur(self, hz: float) -> None:
        r = self.reglages
        if hz == r.convertisseur:
            return
        r.convertisseur = self.moteur.convertisseur = hz
        self.moteur.regler_centre(r.centre)              # la clé est réaccordée avec le nouveau décalage
        self._maj_vfo()

    def _source(self, cle: str, methode: str, valeur) -> None:
        setattr(self.reglages, cle, valeur)
        self.moteur.commande_source(methode, valeur)

    def _ic7300(self) -> bool:
        """Vrai quand la source en marche est l'IC-7300 : les réglages du panneau vont à la radio."""
        return self.moteur.actif and self.reglages.source == "ic7300"

    def _vers_radio(self, methode: str, valeur) -> None:
        self._t_reglage_local = time.monotonic()
        self.moteur.commande_source(methode, valeur)

    def _changer_gain(self, g) -> None:
        if self._ic7300():
            self._vers_radio("regler_gain", g)      # en % ; le gain de la clé (dB) reste gardé
            return
        self.reglages.gain = g
        self.moteur.commande_source("regler_gain", g)

    def _changer_squelch(self, v: float) -> None:
        if self._ic7300():
            self._vers_radio("regler_sql", (v + 120) / 1.2)     # -120…0 du curseur → SQL 0…100 %
            return
        self._param("squelch", "squelch", v)

    def _changer_largeur(self, v: float) -> None:
        if self._ic7300():
            self._vers_radio("regler_largeur_filtre", v)
            return
        self.reglages.largeurs[self.reglages.mode] = v
        self.moteur.regler_largeur(v)
        self._maj_vfo()

    def _ajouter_modules(self) -> None:
        from .dialogue_ajout_modules import DialogueAjoutModules
        DialogueAjoutModules(self).exec()

    def _changer_taux(self, t: int) -> None:
        etait = self.moteur.actif
        if etait:
            self.moteur.arreter()
        self.reglages.taux = self.moteur.taux = t
        self.panneau._zooms_pour(t, self.reglages.zoom)     # largeurs plus petites que la nouvelle bande
        self.regler_frequence(self.reglages.frequence)
        if etait:
            self.demarrer()

    def _changer_niveaux(self, mini: float, maxi: float) -> None:
        self.reglages.niveau_min, self.reglages.niveau_max = mini, maxi
        self.vue.regler_niveaux(mini, maxi)

    # ================================================================ saturation et ajustement du gain
    SEUIL_SATURATION = 1e-4             # au-delà de 0,01 % d'échantillons écrêtés, le gain est trop fort

    def _maj_saturation(self) -> None:
        self.panneau.afficher_saturation(self.moteur.lire_saturation() if self.moteur.actif else None)

    def _ajuster_gain(self) -> None:
        """Cherche par dichotomie, sur les paliers du tuner, le gain le plus fort qui ne fait pas saturer."""
        gains = list(self.panneau._gains)
        if not self.moteur.actif or not gains:
            self.statusBar().showMessage("Démarrez la réception : le gain se règle sur ce que reçoit la clé.", 8000)
            return
        if self._ajustement is not None:
            return
        self.panneau.b_ajuster.setEnabled(False)
        self._ajustement = self._etapes_ajustement(gains)
        self._pas_ajustement()

    def _pas_ajustement(self) -> None:
        """Fait avancer l'ajustement d'une étape ; chaque étape rend le délai avant la suivante (ms)."""
        try:
            delai = next(self._ajustement)
        except StopIteration:
            self._ajustement = None
            self.panneau.b_ajuster.setEnabled(True)
            return
        except Exception as exc:                          # source arrêtée en cours de route…
            log.exception("Ajustement du gain")
            self._ajustement = None
            self.panneau.b_ajuster.setEnabled(True)
            self.statusBar().showMessage(f"Ajustement du gain interrompu : {exc}", 8000)
            return
        QTimer.singleShot(delai, self._pas_ajustement)

    def _etapes_ajustement(self, gains: list[float]):
        mesure = {}

        def essayer(i: int):
            self.panneau.choisir_gain(i)
            self.statusBar().showMessage(f"Ajustement du gain : essai à {gains[i]:.1f} dB…".replace(".", ","))
            yield 300                                    # les échantillons d'avant le changement sont passés
            self.moteur.mesure_sat = [0, 0]
            yield 500
            if not self.moteur.actif:
                raise RuntimeError("la réception s'est arrêtée")
            ecretes, total = self.moteur.mesure_sat
            mesure["taux"] = ecretes / total if total else 0.0

        haut = len(gains) - 1
        note = ""
        yield from essayer(haut)
        if mesure["taux"] <= self.SEUIL_SATURATION:
            choisi, note = haut, " (gain maximal : aucune saturation)"
        else:
            yield from essayer(0)
            if mesure["taux"] > self.SEUIL_SATURATION:
                choisi, note = 0, (" : la clé sature même au gain minimal, un émetteur très proche ou très fort "
                                   "est dans la bande")
            else:
                bas, haut = 0, haut - 1                  # bas : sans saturation ; au-dessus de haut : saturation
                while bas < haut:
                    m = (bas + haut + 1) // 2
                    yield from essayer(m)
                    if mesure["taux"] <= self.SEUIL_SATURATION:
                        bas = m
                    else:
                        haut = m - 1
                choisi = bas
        self.panneau.choisir_gain(choisi)
        yield 900
        self._echelle_auto()
        valeur = f"{gains[choisi]:.1f}".replace(".", ",")
        self.statusBar().showMessage(f"Gain ajusté : {valeur} dB, le plus fort sans saturation{note}. "
                                     "Niveaux du spectre recalés.", 15000)

    def _echelle_auto(self) -> None:
        db = self.vue.dernier_spectre()
        if db is None:
            return
        plancher = float(np.percentile(db, 20))
        mini = round(plancher - 8)
        maxi = round(max(float(np.percentile(db, 99.9)) + 5, plancher + 30))
        self.panneau.regler_niveaux(mini, maxi)
        self._changer_niveaux(mini, maxi)

    # ================================================================ marche / arrêt
    def _basculer_marche(self) -> None:
        if self.moteur.actif:
            self.moteur.arreter()
        else:
            self.demarrer()

    def demarrer(self) -> None:
        r = self.reglages
        m = self.moteur
        m.centre, m.taux, m.decalage = r.centre, r.taux, r.decalage
        m.convertisseur = r.convertisseur
        if r.source == "rtlsdr":
            source = SOURCES["rtlsdr"](index=r.rtlsdr_index, serie=r.rtlsdr_serie)
        elif r.source == "son_pc":
            source = SOURCES["son_pc"](r.son_pc_entree)
        elif r.source == "ic7300":
            source = SOURCES["ic7300"](r.ic7300_hote)
        else:
            source = TOUTES_SOURCES[r.source]()
        problemes = []

        def initialiser(src):
            for nom, valeur, defaut in (("regler_echantillonnage_direct", r.echantillonnage_direct, 0),
                                        ("regler_ppm", r.ppm, 0),
                                        ("regler_bias_t", r.bias_t, False),
                                        ("regler_gain", r.gain, object())):
                if valeur == defaut or (nom == "regler_gain" and r.source == "ic7300"):
                    continue
                try:
                    getattr(src, nom)(valeur)
                except Exception as exc:
                    problemes.append(f"{nom} : {exc}")
            self.panneau.regler_gains(src.gains(), r.gain)
            try:
                self.infos_materiel = src.infos()
            except Exception as exc:
                log.exception("Lecture des infos matériel")
                self.infos_materiel = {"modele": src.nom, "remarque": str(exc)}

        try:
            m.demarrer(source, r.mode, r.largeurs.get(r.mode, 0), initialiser)
        except Exception as exc:
            log.exception("Démarrage")
            self.b_marche.setChecked(False)
            QMessageBox.warning(
                self, "Démarrage impossible",
                f"Impossible d'ouvrir la source « {source.nom} » :\n\n{exc}\n\n"
                + ("Vérifiez que le PC de la radio est allumé et que son serveur son "
                   "(PipeWire-Pulse, TCP 4713) accepte ce PC." if r.source == "ic7300" else
                   "Vérifiez l'entrée son choisie dans le menu Source." if r.source == "son_pc" else
                   "Vérifiez que la clé est branchée et qu'aucun autre programme ne l'utilise "
                   "(SDR Web dans le navigateur, rtl_tcp, Gqrx…)."))
            return
        self.panneau.appliquer_materiel(self.infos_materiel)
        self._maj_statut()
        self._maj_vfo()
        if problemes:
            self.statusBar().showMessage(" · ".join(problemes), 10_000)

    def _etat_marche(self, actif: bool) -> None:
        self.b_marche.setChecked(actif)
        self.b_marche.setText("■ Arrêter" if actif else "▶ Démarrer")
        # source audio : 48 kHz imposés, le taux d'échantillonnage ne s'applique pas,
        # et la largeur affichée est celle du son (0–4 kHz…)
        audio = actif and self.moteur.source_audio
        self.panneau.taux.setEnabled(not audio)
        ic7300 = actif and self.reglages.source == "ic7300"
        if ic7300 != getattr(self, "_reglages_radio", False):
            self._reglages_radio = ic7300
            self._basculer_reglages_radio(ic7300)
        if audio != getattr(self, "_largeurs_audio", False):
            self._largeurs_audio = audio
            if audio:
                self.panneau.zooms_audio(self.reglages.zoom_audio)
            else:
                self.panneau._zooms_pour(self.reglages.taux, self.reglages.zoom)
        self._maj_statut()

    def _erreur_moteur(self, msg: str) -> None:
        self.statusBar().showMessage(msg, 8_000)
        if not self.moteur.actif and self.moteur._threads:
            self.moteur.arreter()

    def _remplir_menu_source(self) -> None:
        """Reconstruit le menu Source à chaque ouverture : les clés branchées à cet instant."""
        r, menu = self.reglages, self.menu_source
        menu.clear()
        if self._groupe_source is not None:
            self._groupe_source.deleteLater()
        groupe = self._groupe_source = QActionGroup(menu)

        def ajouter(texte, coche, rappel):
            a = QAction(texte, menu, checkable=True)
            a.setChecked(coche)
            a.triggered.connect(rappel)
            groupe.addAction(a)
            menu.addAction(a)

        cles = lister_cles()
        for c in cles:
            doublon = sum(x["serie"] == c["serie"] for x in cles) > 1
            coche = (r.source == "rtlsdr"
                     and (c["serie"] == r.rtlsdr_serie or (not r.rtlsdr_serie and c["index"] == 0))
                     and (not doublon or c["index"] == r.rtlsdr_index))
            ajouter(libelle_cle(c, cles), coche,
                    lambda _=False, c=c: self._choisir_source("rtlsdr", c["index"], c["serie"]))
        if not cles:
            a = menu.addAction("RTL-SDR : aucune clé détectée")
            a.setEnabled(False)
        for cle, classe in SOURCES.items():
            if cle not in ("rtlsdr", "son_pc", "ic7300"):
                ajouter(classe.nom, cle == r.source, lambda _=False, c=cle: self._choisir_source(c))

        # Son déjà démodulé : une entrée son de ce PC (liste déroulante), ou l'IC-7300 par son serveur
        menu.addSeparator()
        sous = menu.addMenu("Son du PC")
        if r.source == "son_pc":
            sous.setTitle("✓ Son du PC")
        entrees = [{"nom": "", "description": "Entrée par défaut"}] + lister_entrees()
        for e in entrees:
            if e["description"].startswith("Sortie : ") and not getattr(sous, "_sorties", False):
                sous._sorties = True
                sous.addSection("Ce que joue le PC")
            a = QAction(e["description"], sous, checkable=True)
            a.setChecked(r.source == "son_pc" and r.son_pc_entree == e["nom"])
            a.setToolTip(e["nom"])
            a.triggered.connect(lambda _=False, n=e["nom"]: self._choisir_son_pc(n))
            groupe.addAction(a)
            sous.addAction(a)
        ajouter(f"IC-7300 (serveur {r.ic7300_hote})" if r.ic7300_hote else "IC-7300 (serveur)…",
                r.source == "ic7300",
                lambda _=False: self._choisir_source("ic7300") if r.ic7300_hote else self._demander_hote_ic7300())
        menu.addAction("Adresse du serveur IC-7300…", self._demander_hote_ic7300)
        menu.addSeparator()
        menu.addAction("Informations sur le matériel…", self._afficher_materiel)

    def _choisir_son_pc(self, entree: str) -> None:
        self.reglages.son_pc_entree = entree
        if self.reglages.source == "son_pc" and self.moteur.actif:
            self.moteur.arreter()
            self.demarrer()
        else:
            self._choisir_source("son_pc")

    def _demander_hote_ic7300(self) -> None:
        r = self.reglages
        hote, ok = QInputDialog.getText(
            self, "Serveur IC-7300",
            "Adresse du PC de la radio (IC-7300 Serveur, son PipeWire-Pulse TCP 4713) :",
            text=r.ic7300_hote)
        hote = hote.strip()
        if not ok or not hote:
            return
        r.ic7300_hote = hote
        if r.source == "ic7300" and self.moteur.actif:
            self.moteur.arreter()
            self.demarrer()
        else:
            self._choisir_source("ic7300")

    def _choisir_source(self, cle: str, index: int | None = None, serie: str | None = None) -> None:
        etait = self.moteur.actif
        if etait:
            self.moteur.arreter()
        r = self.reglages
        if cle == "ic7300" and r.source != "ic7300":
            r.frequence_sdr = [r.centre, r.decalage]     # la radio impose sa fréquence : on garde celle de la clé
        elif cle != "ic7300" and r.source == "ic7300" and len(r.frequence_sdr) == 2:
            r.centre, r.decalage = r.frequence_sdr
            self.moteur.centre, self.moteur.decalage = r.centre, r.decalage
            r.frequence_sdr = []
            self._maj_vfo()
        self.reglages.source = cle
        self._afficher_pas()
        if cle == "rtlsdr" and index is not None:
            self.reglages.rtlsdr_index = index
            self.reglages.rtlsdr_serie = serie or ""
        self.infos_materiel = {}
        self._maj_statut()
        if etait:
            self.demarrer()

    def _maj_statut(self) -> None:
        etat = "en marche" if self.moteur.actif else "arrêtée"
        i = self.infos_materiel
        detail = f" — {i.get('modele', '')}, {i.get('tuner', '')}".rstrip(", ") if i else ""
        if i.get("numero_serie"):
            detail += f", n° {i['numero_serie']}"
        texte = f"Source : {TOUTES_SOURCES[self.reglages.source].nom}{detail} ({etat})"
        src = self.moteur.source
        if self.moteur.actif and self.reglages.source == "ic7300" and hasattr(src, "etat_cat"):
            texte += f" · CAT {src.etat_cat}"
        if getattr(self, "_avertissement", ""):
            texte = f"<span style='color:#ff7043;font-weight:bold'>{self._avertissement}</span>&nbsp;&nbsp;&nbsp;{texte}"
        self.lbl_source.setText(texte)

    # ================================================================ modules
    def activer_module(self, nom: str, silencieux: bool = False) -> bool:
        try:
            instance = self.modules.activer(nom)
            widget = instance.creer_widget()
        except Exception as exc:
            log.exception("Activation du module %s", nom)
            self.modules.desactiver(nom)
            if not silencieux:
                QMessageBox.warning(self, "Module", f"Le module « {nom} » n'a pas pu démarrer :\n{exc}")
            return False
        if widget is not None:
            dock = DockModule(nom, widget, self.zone_modules)
            dock.ferme.connect(self.desactiver_module)
            self.zone_modules.addDockWidget(Qt.RightDockWidgetArea, dock)
            self.docks[nom] = dock
            self.dock_modules.show()
            self._ajuster_docks_plus_tard()
        self.statusBar().showMessage(f"Module « {nom} » ajouté", 3_000)
        return True

    def eventFilter(self, objet, ev) -> bool:
        if ev.type() == QEvent.Resize and objet is self.defil_modules.viewport():
            if ev.size().height() != ev.oldSize().height():
                self._ajuster_docks_plus_tard()
        return super().eventFilter(objet, ev)

    def _ajuster_docks_plus_tard(self) -> None:
        """Un seul ajustement après une rafale d'ajouts ou de retraits (démarrage : tous les modules)."""
        if not getattr(self, "_ajustement_prevu", False):
            self._ajustement_prevu = True
            QTimer.singleShot(0, self._ajuster_docks)

    def _ajuster_docks(self) -> None:
        """Colonne des modules à droite à la taille de leur contenu : largeur du module le plus large,
        hauteur de chacun selon ce qu'il demande. Place en plus : aux modules extensibles (listes,
        journaux), sinon sous le dernier cadre. Place insuffisante : chaque module garde sa hauteur
        et la colonne défile."""
        self._ajustement_prevu = False
        zone = self.zone_modules
        docks = [d for d in self.docks.values()
                 if zone.dockWidgetArea(d) == Qt.RightDockWidgetArea and not d.isFloating() and d.isVisible()]
        if not docks:
            zone.setMinimumHeight(0)
            return
        barre = self.defil_modules.verticalScrollBar().sizeHint().width()
        largeur = max(max(d.sizeHint().width(), d.minimumSizeHint().width()) for d in docks)
        largeur = max(260, min(largeur, int(self.width() * 0.4)))
        self.resizeDocks([self.dock_modules], [largeur + barre + 8], Qt.Horizontal)

        # Une colonne par position horizontale : on ne règle les hauteurs que des docks empilés.
        pile = sorted((d for d in docks if abs(d.x() - docks[0].x()) < 4), key=lambda d: d.y())
        separateur = zone.style().pixelMetric(QStyle.PM_DockWidgetSeparatorExtent, None, zone)
        voulu = [d.sizeHint().height() for d in pile]
        total = sum(voulu) + separateur * len(pile)
        zone.setMinimumHeight(total)                  # au-delà de la hauteur visible : la colonne défile
        dispo = max(self.defil_modules.viewport().height(), total)
        reste = dispo - total
        cibles = [i for i, d in enumerate(pile) if d.extensible] or [len(pile) - 1]   # sinon : sous le dernier cadre
        hauteurs = voulu[:]
        for i in cibles:
            hauteurs[i] += reste // len(cibles)
        zone.resizeDocks(pile, hauteurs, Qt.Vertical)

    def desactiver_module(self, nom: str) -> None:
        self.modules.desactiver(nom)
        dock = self.docks.pop(nom, None)
        if dock is not None:
            dock.ferme.disconnect(self.desactiver_module)
            self.zone_modules.removeDockWidget(dock)
            dock.deleteLater()
            if not self.docks:
                self.dock_modules.hide()
            self._ajuster_docks_plus_tard()
        self.statusBar().showMessage(f"Module « {nom} » retiré", 3_000)

    def recharger_module(self, nom: str) -> None:
        actif = nom in self.modules.actifs
        if actif:
            self.desactiver_module(nom)
        self.modules.recharger(nom)
        if actif:
            self.activer_module(nom)

    def _remplir_menu_modules(self) -> None:
        menu = self.menu_modules
        menu.clear()
        menu.addAction("Gérer les modules…", lambda: DialogueModules(self).exec())
        menu.addAction("Ajouter des modules…", self._ajouter_modules)
        menu.addSeparator()
        for nom in sorted(self.modules.classes):
            a = menu.addAction(nom)
            a.setCheckable(True)
            a.setChecked(nom in self.modules.actifs)
            a.toggled.connect(lambda on, n=nom: self.activer_module(n) if on else self.desactiver_module(n))

    def _sur_erreur_module(self, rappel, msg: str) -> None:
        nom = self.modules.module_du_rappel(rappel)
        if nom:
            self.desactiver_module(nom)
            self.statusBar().showMessage(f"Module « {nom} » retiré après une erreur : {msg}", 10_000)

    # ================================================================ divers
    def _afficher_materiel(self) -> None:
        i = self.infos_materiel
        if not i:
            QMessageBox.information(self, "Matériel",
                                    "Démarre la source pour lire les informations de la clé.")
            return

        def oui_non(v):
            return {True: "oui", False: "non"}.get(v, "inconnu")
        gains = i.get("gains") or []
        lignes = [
            ("Fabricant", i.get("fabricant") or "—"),
            ("Modèle", i.get("modele") or "—"),
            ("Puce", i.get("puce") or "—"),
            ("N° de série", i.get("numero_serie") or "—"),
            ("Tuner", i.get("tuner") or "—"),
            ("Couverture", texte_plages(i.get("plages") or []) or "inconnue"),
            ("Gain", f"{min(gains):.1f} à {max(gains):.1f} dB" if gains else "—"),
            ("Paliers de gain", " ".join(f"{g:g}" for g in gains) or "—"),
            ("Taux max stable", f"{i['taux_max'] / 1e6:.3f} MS/s" if i.get("taux_max") else "—"),
            ("Bias-T", oui_non(i.get("bias_t"))),
            ("Échantillonnage direct (HF)", oui_non(i.get("echantillonnage_direct"))),
        ]
        html = "<table cellspacing=4>" + "".join(
            f"<tr><td><b>{k}</b></td><td>{v}</td></tr>" for k, v in lignes) + "</table>"
        if i.get("remarque"):
            html += f"<p>{i['remarque']}</p>"
        QMessageBox.information(self, "Matériel détecté", html)

    def _a_propos(self) -> None:
        QMessageBox.about(self, "SDR Modulaire",
                          f"<b>SDR Modulaire</b> {__version__}<br>Récepteur SDR à modules — F4HXN<br><br>"
                          f"Modes : {', '.join(self.modes)}<br>"
                          f"Modules disponibles : {len(self.modules.classes)}")

    def closeEvent(self, ev) -> None:
        r = self.reglages
        self.moteur.arreter()
        r.modules_actifs = list(self.modules.actifs)
        r.geometrie = bytes(self.saveGeometry().toBase64()).decode()
        r.etat_fenetre = bytes(self.saveState().toBase64()).decode()
        r.etat_modules = bytes(self.zone_modules.saveState().toBase64()).decode()
        for nom in list(self.modules.actifs):
            self.modules.desactiver(nom)
        try:
            r.sauver()
        except Exception:
            log.exception("Sauvegarde des réglages")
        super().closeEvent(ev)
