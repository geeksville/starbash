import logging
import os
import shutil
import sys

_symlink_warning_logged = False

symlinks_supported = True  # assume yes

simulate_broken_symlinks = False  # for testing purposes


def make_output_encoding_safe() -> None:
    """Stop an unrepresentable character in our output from crashing the command.

    A console whose code page is not UTF-8 (most Windows ``cmd.exe`` windows use
    cp1252/cp437; a POSIX shell under ``LC_ALL=C`` is the same) gets a text stream
    with the ``strict`` error handler, so writing *any* character it cannot
    represent raises ``UnicodeEncodeError``.  Starbash's output is full of them --
    the startup banner's rocket, the ``✅``/``❌`` of ``sb user setup``, the run
    tree's ``✓``/``⊘``/``✕`` and its ``…``/``→`` -- so ``sb repo add`` died before
    it did anything at all (Sentry STARBASH-4G).

    ``errors="replace"`` keeps each stream's *encoding* (a modern terminal is
    unaffected, and nothing turns into mojibake) and renders an unrepresentable
    character as ``?`` instead of raising.  Best-effort: a stream that cannot be
    reconfigured -- a test double, a closed pipe, ``None`` under ``pythonw`` -- is
    left exactly as it is.
    """
    for stream in (sys.stdout, sys.stderr):
        # Duck-typed on purpose: ``sys.stdout`` is typed ``TextIO``, but what we
        # actually have is a ``TextIOWrapper`` -- or a test double / ``None``.
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (TypeError, ValueError, OSError):
            pass  # already closed, or not the stream we took it for


def symlink_or_copy(src: str, dest: str) -> bool:
    """Create a symbolic link from src to dest, or copy if symlink fails.

    Returns True if a symlink was created, False if a copy was made."""
    global _symlink_warning_logged
    try:
        if simulate_broken_symlinks:
            raise OSError("Simulated broken symlinks for testing")
        os.symlink(src, dest)
        return True
    except OSError:
        if not _symlink_warning_logged:
            logging.warning(
                "Symlinks are not enabled on your Windows install, falling back to file copies.\n"
                "We recommend enabling symlinks for better performance:\n"
                "Enable Developer Mode in Windows 11 settings.\n"
                "This allows for the creation of symbolic links without requiring elevated administrator privileges.\n"
                "• Navigate to Settings > System > Advanced > For developers.\n"
                '• Toggle the "Developer Mode" option to On.'
            )
            _symlink_warning_logged = True
        shutil.copy2(src, dest)
        global symlinks_supported
        symlinks_supported = False
    return False
