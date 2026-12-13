"""Optional reduced scheduling priority for transcription workers."""
import osdeps


def apply_background_priority(enabled):
    """Apply the platform-specific background scheduling policy."""
    return osdeps.apply_background_priority(enabled)
