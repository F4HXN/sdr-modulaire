import sys

from .audio_source import SourceSonPC, lister_entrees
from .autres_sources import SourceFichierAudio, SourceRtlTcp, SourceSonReseau
from .base import Source
from .rtlsdr_source import SourceRtlSdr
from .simulation import SourceSimulation

# Sources proposées à l'utilisateur (menu Source).
SOURCES: dict[str, type[Source]] = {
    "rtlsdr": SourceRtlSdr,
    "son_pc": SourceSonPC,
    "rtl_tcp": SourceRtlTcp,
    "son_reseau": SourceSonReseau,
    "fichier_audio": SourceFichierAudio,
}

if sys.platform == "win32":         # son lu par PipeWire-Pulse (parec) : pas encore porté sous Windows
    del SOURCES["son_reseau"]

# Source simulée : réservée aux tests automatiques (tests/), jamais proposée dans l'application.
SOURCES_ESSAI: dict[str, type[Source]] = {
    "simulation": SourceSimulation,
}
TOUTES_SOURCES = {**SOURCES, **SOURCES_ESSAI}

__all__ = ["Source", "SOURCES", "SOURCES_ESSAI", "TOUTES_SOURCES", "SourceRtlSdr", "SourceSimulation",
           "SourceSonPC", "SourceRtlTcp", "SourceSonReseau",
           "SourceFichierAudio", "lister_entrees"]
