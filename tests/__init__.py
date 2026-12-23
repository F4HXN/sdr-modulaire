"""Essais. Lancés sans HOME à part, ils prennent un profil temporaire : jamais les vrais réglages."""
import os
import pwd
import tempfile

if os.path.realpath(os.path.expanduser("~")) == os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir):
    os.environ["HOME"] = tempfile.mkdtemp(prefix="sdrmod-essai-")
    os.environ.pop("XDG_CONFIG_HOME", None)
