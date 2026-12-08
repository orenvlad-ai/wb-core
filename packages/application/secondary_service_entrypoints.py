"""Narrow secondary processes: no HTTP application boot, migrations or recovery.

The canonical HTTP owner keeps its existing lifecycle. These services construct
only their own blocks and read live user grants without initializing schemas.
"""

from pathlib import Path
import sqlite3

from packages.application.storage_registry import StoreRegistry


class RuntimeUserReadEntrypoint:
    def __init__(self, runtime_dir):
        self.runtime = StoreRegistry(Path(runtime_dir))

    def load_sheet_vitrina_runtime_user_by_username(self, username):
        from packages.application.registry_upload_db_backed_runtime import (
            _normalize_username_storage_value,
            _sheet_vitrina_user_row_to_dict,
        )

        normalized = _normalize_username_storage_value(username)
        if not normalized or not self.runtime.resolve("operational").is_file():
            return None
        with self.runtime.session(
            "operational", mode="ro", operation="secondary_user_authority"
        ) as conn:
            conn.row_factory = sqlite3.Row
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sheet_vitrina_v1_users'"
            ).fetchone():
                return None
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_users WHERE username=?", (normalized,)
            ).fetchone()
            return (
                _sheet_vitrina_user_row_to_dict(row, include_password_hash=True)
                if row
                else None
            )


def cleaner_service_entrypoint(runtime_dir):
    from packages.application.search_cluster_cleaner_web import CleanerWeb

    app = RuntimeUserReadEntrypoint(runtime_dir)
    app.cleaner_web = CleanerWeb.from_env(Path(runtime_dir))
    app.cleaner_web.service_owner = True
    return app


def complaints_service_entrypoint(runtime_dir, *, require_isolated=True):
    """Build only complaint owners; the compatible due-timer also serves legacy.

    Neither caller represents a restart of the HTTP process. Native recovery
    is deliberately disabled here; the isolated worker resumes accepted IDs.
    """
    from packages.application.feedback_complaints_dispatch import (
        isolated,
        bind_entrypoint,
    )

    if require_isolated and not isolated(runtime_dir):
        return None
    from packages.application.sheet_vitrina_v1_feedbacks import (
        SheetVitrinaV1FeedbacksBlock,
    )
    from packages.application.sheet_vitrina_v1_feedbacks_ai import (
        SheetVitrinaV1FeedbacksAiBlock,
    )
    from packages.application.sheet_vitrina_v1_feedbacks_complaints import (
        SheetVitrinaV1FeedbacksComplaintsBlock,
        JsonFileFeedbacksComplaintJournal,
        JsonFileFeedbacksComplaintsStatusSyncJobStore,
        JsonFileFeedbacksComplaintsSubmitJobStore,
    )
    from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
        SheetVitrinaV1FeedbacksAutoComplaintsBlock,
        JsonFileFeedbacksAutoComplaintsStore,
    )

    runtime_dir = Path(runtime_dir)
    app = RuntimeUserReadEntrypoint(runtime_dir)
    journal = JsonFileFeedbacksComplaintJournal(runtime_dir)
    # Never infer a native HTTP restart from a secondary process start. This
    # remains safe even if ownership changes after the initial read above.
    app.feedbacks_complaints_block = SheetVitrinaV1FeedbacksComplaintsBlock(
        runtime_dir=runtime_dir,
        journal=journal,
        status_sync_jobs=JsonFileFeedbacksComplaintsStatusSyncJobStore(
            runtime_dir, journal=journal, recover_interrupted=False
        ),
        submit_jobs=JsonFileFeedbacksComplaintsSubmitJobStore(
            runtime_dir, journal=journal, recover_interrupted=False
        ),
    )
    app.feedbacks_auto_complaints_block = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
        runtime_dir=runtime_dir,
        feedbacks_block=SheetVitrinaV1FeedbacksBlock(),
        feedbacks_ai_block=SheetVitrinaV1FeedbacksAiBlock(runtime_dir=runtime_dir),
        complaints_block=app.feedbacks_complaints_block,
        store=JsonFileFeedbacksAutoComplaintsStore(
            runtime_dir, recover_interrupted=False
        ),
    )
    bind_entrypoint(app)
    return app
