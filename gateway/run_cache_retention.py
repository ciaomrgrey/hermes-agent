"""Native scratch/spillover retention for long-lived, multi-profile gateways."""
import logging

logger = logging.getLogger(__name__)


def cleanup_profile_caches() -> None:
    """Called hourly inside the owning profile scope, not through boot-only latches.

    Keep the native rules: spillover expires after 24h since modification;
    scratch entries expire only after 24h with no write anywhere in the tree.
    Other cache classes retain their existing scheduling and scope.
    """
    from gateway.run import _housekeeping_chore
    from hermes_constants import get_hermes_home, prune_scratch_dir
    from tools.tool_result_storage import cleanup_spillover_cache

    for name, cleanup in (("Spillover", cleanup_spillover_cache), ("Scratch", prune_scratch_dir)):
        def sweep(label=name, fn=cleanup):
            removed = fn()
            if removed:
                logger.info("%s cache cleanup (%s): removed %d stale entries",
                            label, get_hermes_home(), removed)
        _housekeeping_chore(f"{name} cache cleanup", sweep)
