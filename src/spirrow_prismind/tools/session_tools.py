"""Session management tools for Spirrow-Prismind."""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from ..integrations import (
    GoogleSheetsClient,
    INDEPENDENCE_CLASS_VALUES,
    Identity,
    MemoryClient,
    RAGClient,
    SessionState,
)
from ..models import (
    ContextAuthor,
    ContextAuthorsResult,
    DeleteSessionResult,
    DocReference,
    EndSessionResult,
    GetIdentityResult,
    ListIdentitiesResult,
    IdentityInfo,
    ListSessionsResult,
    SaveSessionResult,
    SessionContext,
    SessionInfo,
    SessionPartition,
    UpdateSummaryResult,
    UpsertIdentityResult,
)
from ..integrations.memory_client import (
    IdentityListingError,
    MemoryBackendError,
    _identity_to_response_dict,
    validate_embodiment,
    validate_session_partition,
)
from ..partition_resolver import (
    PartitionNotFoundError,
    check_identity_set,
    normalize_author,
    resolve_in,
    resolve_partition,
)
from ..models.session import (
    THREAD_STATE_FOUND,
    THREAD_STATE_NONE,
    THREAD_STATE_UNREAD,
)
from .project_tools import ProjectTools

logger = logging.getLogger(__name__)


def _identity_info_from_response_dict(ident_raw: dict[str, Any]) -> IdentityInfo:
    """Map an identity response dict (``_identity_to_response_dict``) to
    ``IdentityInfo``: the one mapping ``list_context_authors`` uses."""
    return IdentityInfo(
        identity_name=ident_raw.get("identity_name", ""),
        user=ident_raw.get("user", ""),
        allowed_roles=list(ident_raw.get("allowed_roles") or []),
        independence_class=ident_raw.get("independence_class", ""),
        persona_description=ident_raw.get("persona_description", ""),
        created_at=ident_raw.get("created_at", ""),
        updated_at=ident_raw.get("updated_at", ""),
    )


class SessionPartitionError(ValueError):
    """A session call named a ``(author, thread)`` pair that is not allowed.

    Raised by ``SessionTools._resolve_partition`` before the store is touched;
    the server dispatch turns it into ``success: False`` with ``error``.
    """


def validate_explicit_user(value: object) -> str:
    """Check a ``user`` the caller stated explicitly (T-prismind-forward-caller-user).

    An explicit user is never swapped for the server default, so a value that
    cannot name a partition is refused rather than ignored: anything that is
    not a string (JSON ``null`` included), ``""``, whitespace only, or a value
    containing ``:`` (the session-key separator) raises
    ``SessionPartitionError``. A valid value is returned unchanged -- no
    trimming or case folding. Pinned by
    ``tests/test_session_forward_user.py::TestU3StartSessionRejectsInvalidUser``
    and ``::TestU8WriteToolsRefuseOnlyMismatch::test_e_invalid_user_rejected``.
    """
    if not isinstance(value, str) or not value.strip() or ":" in value:
        raise SessionPartitionError(
            f"user must be a non-empty string without ':' (got {value!r})"
        )
    return value


class SessionTools:
    """Tools for managing sessions."""

    def __init__(
        self,
        rag_client: RAGClient,
        memory_client: MemoryClient,
        sheets_client: GoogleSheetsClient,
        project_tools: ProjectTools,
        user_name: str = "default",
    ):
        """Initialize session tools.
        
        Args:
            rag_client: RAG client for document lookup
            memory_client: Memory client for session state
            sheets_client: Google Sheets client for progress
            project_tools: Project tools for config access
            user_name: Default user ID
        """
        self.rag = rag_client
        self.memory = memory_client
        self.sheets = sheets_client
        self.project_tools = project_tools
        self.user_name = user_name
        
        # Track session start time
        self._session_start: Optional[datetime] = None
        self._current_project: Optional[str] = None
        self._current_user: Optional[str] = None

    def _get_current_project(self, user: str) -> Optional[str]:
        """Get current project, preferring Memory Server over local state.

        This ensures switch_project changes are properly reflected.

        Args:
            user: User ID

        Returns:
            Current project ID or None
        """
        # MemoryServerを優先参照（switch_projectの変更を反映）
        current = self.memory.get_current_project(user)
        if current and current.project_id:
            # ローカル状態も同期
            self._current_project = current.project_id
            return current.project_id

        # フォールバック: ローカル状態
        return self._current_project

    def _resolve_partition(
        self,
        user: Optional[str],
        author: Optional[str],
        thread: Optional[str],
        *,
        for_start: bool,
        require_user: Optional[str] = None,
    ) -> SessionPartition:
        """Fill in the defaults for ``(user, author, thread)`` in one place.

        The user default is the one each tool used before threads existed:
        ``start_session`` / ``delete_session`` take ``user or user_name``;
        the save-type tools take ``user or current user or user_name``.
        The store key and the ``partition`` echo are both built from the
        returned value. Raises ``SessionPartitionError`` (before any store
        access) for an author-less thread, a whitespace-only thread, or a
        thread containing ``:`` -- pinned by
        ``tests/test_session_thread_partition.py::TestT14RejectedThreadInputs``.

        ``require_user`` is a constraint, never a selector: the user is
        resolved exactly as without it, and if ``require_user`` is set and
        differs from that result, ``SessionPartitionError`` is raised before
        any store access. The returned partition is the one that was compared,
        so the caller writes under the user it checked. The write tools pass
        ``require_user`` and never ``user`` (T-prismind-forward-caller-user,
        msg-362) -- pinned by
        ``tests/test_session_forward_user.py::TestU8WriteToolsRefuseOnlyMismatch``.
        """
        if for_start:
            resolved_user = user or self.user_name
        else:
            resolved_user = user or self._current_user or self.user_name
        if require_user is not None:
            validate_explicit_user(require_user)
            if require_user != resolved_user:
                # The resolved user is not named: an unauthenticated caller
                # must not learn the configured or active user from a
                # refusal. Pinned by
                # tests/test_session_forward_user.py::TestU8WriteToolsRefuseOnlyMismatch
                # (test_b / test_d assert it is absent).
                raise SessionPartitionError(
                    f"user {require_user!r} does not match the user this "
                    "write acts for; the write tools do not select a user "
                    "partition from the argument"
                )
        resolved_author = author or ""
        resolved_thread = thread or ""
        try:
            validate_session_partition(resolved_author, resolved_thread)
        except ValueError as e:
            raise SessionPartitionError(str(e)) from e
        return SessionPartition(
            user=resolved_user, author=resolved_author, thread=resolved_thread
        )

    def _canonicalize_author(self, part: SessionPartition) -> SessionPartition:
        """Resolve the call's author to its canonical identity name.

        Second stage of partition resolution (design revision 4, msg-201 §2;
        extended to the legacy namespace by thread
        T-prismind-adr11-resolver-remaining-paths rev3 §1, msg-554): it runs
        after the input checks and the early exits (no project / no project
        config), and before any session key is read or written. The key and
        the ``partition`` echo are both built from what it returns.

        A call with an empty author returns ``part`` unchanged: the default
        partition, with no identity read
        (``tests/test_session_thread_partition.py::TestLegacyDefaultPartition``).
        A non-empty author, with or without a thread, that does not resolve
        raises ``partition_resolver.PartitionNotFoundError`` before any
        session key is touched (``TestT16UnknownAuthorRejected``,
        ``TestLegacyAuthorResolution``). There is no fallback to a key built
        from the raw author.
        """
        if not part.author:
            return part
        canonical = resolve_partition(self.memory, part.user, part.author)
        return SessionPartition(user=part.user, author=canonical, thread=part.thread)

    def start_session(
        self,
        project: Optional[str] = None,
        user: Optional[str] = None,
        author: Optional[str] = None,
        thread: Optional[str] = None,
        *,
        user_from_caller: bool = False,
    ) -> SessionContext:
        """Start a session and load saved state.

        Args:
            project: Project ID (None to use current)
            user: User ID (uses default if None)
            author: Context author/role partition (empty = default context)
            thread: Thread partition under the author (empty = the
                author-level record). With a thread the result carries
                ``thread_state``; an unwritten thread answers ``none`` with an
                empty state and is not filled from the author-level record.

            user_from_caller: ``True`` when ``user`` came from an MCP caller
                (the dispatcher sets it). Direct Python callers leave it
                ``False`` and keep the behaviour they had before F1.

        With ``user_from_caller`` set, a non-``None`` ``user`` is checked by
        ``validate_explicit_user`` before any store access. If it differs from
        the user a start without ``user`` resolves (the configured
        ``user_name``), the call is a read only: it neither records that user
        as the server's current user, nor the project or start time, nor
        writes that user's current-project pointer, so a later save without
        ``user`` still lands under the server-resolved user
        (``tests/test_session_forward_user.py::TestU4ExplicitUserNotSticky``).
        A caller-sent user equal to ``user_name`` tracks the session exactly
        as an omitted one does
        (``tests/test_session_forward_user.py::TestU4bMatchingUserKeepsTracking``).

        Returns:
            SessionContext with loaded state and recommendations
        """
        if user_from_caller and user is not None:
            validate_explicit_user(user)
        part = self._resolve_partition(user, author, thread, for_start=True)
        track = not (user_from_caller and part.user != self.user_name)
        user = part.user
        author = part.author
        threaded = bool(part.thread)

        # Get project (from parameter or current)
        if project is None:
            current = self.memory.get_current_project(user)
            if current:
                project = current.project_id

        if not project:
            if threaded:
                return SessionContext(
                    project="",
                    project_name="",
                    user=user,
                    author=author,
                    started_at=datetime.now(),
                    current_phase="",
                    current_task="",
                    last_completed="",
                    blockers=[],
                    recommended_docs=[],
                    notes="プロジェクトが指定されていません。switch_project でプロジェクトを選択してください。",
                    thread=part.thread,
                    thread_state=THREAD_STATE_UNREAD,
                    unread_reason="no_project",
                    resolved={},
                )
            return SessionContext(
                project="",
                project_name="",
                user=user,
                author=author,
                started_at=datetime.now(),
                current_phase="",
                current_task="",
                last_completed="",
                blockers=[],
                recommended_docs=[],
                notes="プロジェクトが指定されていません。switch_project でプロジェクトを選択してください。",
            )
        
        # Get project config
        config = self.project_tools.get_project_config(project, user)
        if not config:
            unread = (
                dict(
                    thread=part.thread,
                    thread_state=THREAD_STATE_UNREAD,
                    unread_reason="project_config_not_found",
                    resolved={"project": project},
                )
                if threaded
                else {}
            )
            return SessionContext(
                project=project,
                project_name="",
                user=user,
                author=author,
                started_at=datetime.now(),
                current_phase="",
                current_task="",
                last_completed="",
                blockers=[],
                recommended_docs=[],
                notes=f"プロジェクト '{project}' の設定が見つかりません。",
                **unread,
            )

        part = self._canonicalize_author(part)
        author = part.author

        # Load session state from Memory
        session_state = self.memory.get_session_state(
            project, user, author, part.thread
        )
        
        started_at = datetime.now()
        if track:
            # Track session
            self._session_start = started_at
            self._current_project = project
            self._current_user = user

            # Set as current project
            self.memory.set_current_project(user, project)
        
        # Build context
        if session_state:
            current_phase = session_state.current_phase
            current_task = session_state.current_task
            last_completed = session_state.last_completed
            blockers = session_state.blockers
            notes = session_state.notes
            last_summary = session_state.last_summary
            next_action = session_state.next_action
        else:
            current_phase = ""
            current_task = ""
            last_completed = ""
            blockers = []
            notes = "新しいセッションです。"
            last_summary = ""
            next_action = ""
        
        # Get recommended documents
        recommended_docs = self._get_recommended_docs(
            project=project,
            current_phase=current_phase,
            current_task=current_task,
        )
        
        return SessionContext(
            project=project,
            project_name=config.name,
            user=user,
            author=author,
            started_at=started_at,
            current_phase=current_phase,
            current_task=current_task,
            last_completed=last_completed,
            blockers=blockers,
            recommended_docs=recommended_docs,
            notes=notes,
            last_summary=last_summary,
            next_action=next_action,
            thread=part.thread,
            thread_state=(
                (THREAD_STATE_FOUND if session_state else THREAD_STATE_NONE)
                if threaded
                else None
            ),
            partition=part,
        )

    def end_session(
        self,
        summary: Optional[str] = None,
        next_action: Optional[str] = None,
        blockers: Optional[list[str]] = None,
        notes: Optional[str] = None,
        project: Optional[str] = None,
        user: Optional[str] = None,
        author: Optional[str] = None,
        thread: Optional[str] = None,
        embodiment: Optional[str] = None,
        *,
        require_user: Optional[str] = None,
    ) -> EndSessionResult:
        """End the session and save state.

        Args:
            summary: Work summary for this session
            next_action: What to do next
            blockers: Updated blockers list
            notes: Notes for next session
            project: Project ID (uses current if None)
            user: User ID (uses default if None)
            thread: Thread partition under ``author`` ("" = author-level record).
            embodiment: Self-declared runtime form (ADR-2026-05-29-12).
                ``None`` preserves the existing SessionState.embodiment.
            require_user: The user the caller stated. It never selects the
                partition; a value different from the server-resolved user
                raises ``SessionPartitionError`` before any store access.

        Returns:
            EndSessionResult
        """
        part = self._resolve_partition(
            user, author, thread, for_start=False, require_user=require_user
        )
        # Before any session write; raises EmbodimentValueError (pinned by
        # tests/test_session_embodiment_values.py::TestUnknownValuesRefused).
        validate_embodiment(embodiment)
        user = part.user
        author = part.author
        if project is None or project == "":
            project = self._get_current_project(user)

        if not project:
            return EndSessionResult(
                success=False,
                session_duration=timedelta(0),
                saved_to=[],
                message="アクティブなセッションがありません。",
            )

        part = self._canonicalize_author(part)
        author = part.author

        # Calculate duration
        if self._session_start:
            duration = datetime.now() - self._session_start
        else:
            duration = timedelta(0)

        # Load existing state
        existing_state = self.memory.get_session_state(
            project, user, author, part.thread
        )

        # Build updated state
        state = SessionState(
            project=project,
            user=user,
            author=author,
            thread=part.thread,
            current_phase=existing_state.current_phase if existing_state else "",
            current_task=existing_state.current_task if existing_state else "",
            last_completed=existing_state.last_completed if existing_state else "",
            blockers=blockers if blockers is not None else (existing_state.blockers if existing_state else []),
            notes=notes if notes is not None else "",
            last_summary=summary or "",
            next_action=next_action or "",
            embodiment=(
                embodiment
                if embodiment is not None
                else (existing_state.embodiment if existing_state else None)
            ),
        )
        
        # Save to Memory
        saved_to = []
        result = self.memory.save_session_state(state)
        if result.success:
            saved_to.append("MCP Memory Server")
        else:
            logger.warning(f"Memory Server save failed: {result.message}")

        # Clear session tracking
        self._session_start = None
        self._current_project = None
        self._current_user = None

        duration_str = self._format_duration(duration)
        if saved_to:
            message = f"セッション状態を保存しました。（所要時間: {duration_str}）"
        else:
            message = f"セッションを終了しました。（所要時間: {duration_str}）（状態は永続化されていません）"

        return EndSessionResult(
            success=True,
            session_duration=duration,
            saved_to=saved_to,
            message=message,
            partition=part,
        )

    def save_session(
        self,
        summary: Optional[str] = None,
        next_action: Optional[str] = None,
        blockers: Optional[list[str]] = None,
        notes: Optional[str] = None,
        current_phase: Optional[str] = None,
        current_task: Optional[str] = None,
        project: Optional[str] = None,
        user: Optional[str] = None,
        author: Optional[str] = None,
        thread: Optional[str] = None,
        embodiment: Optional[str] = None,
        *,
        require_user: Optional[str] = None,
    ) -> SaveSessionResult:
        """Save session state without ending.

        Args:
            summary: Work summary
            next_action: What to do next
            blockers: Updated blockers list
            notes: Notes
            current_phase: Update current phase
            current_task: Update current task
            project: Project ID (uses current if None)
            user: User ID (uses default if None)
            thread: Thread partition under ``author`` ("" = author-level record).
            embodiment: Self-declared runtime form (ADR-2026-05-29-12).
                ``None`` preserves the existing SessionState.embodiment.
            require_user: The user the caller stated. It never selects the
                partition; a value different from the server-resolved user
                raises ``SessionPartitionError`` before any store access.

        Returns:
            SaveSessionResult
        """
        part = self._resolve_partition(
            user, author, thread, for_start=False, require_user=require_user
        )
        # Before any session write; raises EmbodimentValueError (pinned by
        # tests/test_session_embodiment_values.py::TestUnknownValuesRefused).
        validate_embodiment(embodiment)
        user = part.user
        author = part.author
        if project is None or project == "":
            project = self._get_current_project(user)

        if not project:
            return SaveSessionResult(
                success=False,
                saved_to=[],
                message="アクティブなプロジェクトがありません。",
            )

        part = self._canonicalize_author(part)
        author = part.author

        # Load existing state
        existing_state = self.memory.get_session_state(
            project, user, author, part.thread
        )

        # Build updated state
        state = SessionState(
            project=project,
            user=user,
            author=author,
            thread=part.thread,
            current_phase=current_phase if current_phase is not None else (existing_state.current_phase if existing_state else ""),
            current_task=current_task if current_task is not None else (existing_state.current_task if existing_state else ""),
            last_completed=existing_state.last_completed if existing_state else "",
            blockers=blockers if blockers is not None else (existing_state.blockers if existing_state else []),
            notes=notes if notes is not None else (existing_state.notes if existing_state else ""),
            last_summary=summary if summary is not None else (existing_state.last_summary if existing_state else ""),
            next_action=next_action if next_action is not None else (existing_state.next_action if existing_state else ""),
            embodiment=(
                embodiment
                if embodiment is not None
                else (existing_state.embodiment if existing_state else None)
            ),
        )
        
        # Save to Memory
        saved_to = []
        result = self.memory.save_session_state(state)
        if result.success:
            saved_to.append("MCP Memory Server")
        else:
            logger.warning(f"Memory Server save failed: {result.message}")

        if saved_to:
            message = "セッション状態を保存しました。"
        else:
            message = "セッション状態を更新しました。（永続化されていません - Memory Serverの接続を確認してください）"

        return SaveSessionResult(
            success=True,
            saved_to=saved_to,
            message=message,
            partition=part,
        )

    def update_progress(
        self,
        current_phase: Optional[str] = None,
        current_task: Optional[str] = None,
        completed_task: Optional[str] = None,
        blockers: Optional[list[str]] = None,
        project: Optional[str] = None,
        user: Optional[str] = None,
        author: Optional[str] = None,
        thread: Optional[str] = None,
        embodiment: Optional[str] = None,
        *,
        require_user: Optional[str] = None,
    ) -> SaveSessionResult:
        """Update progress in the session.

        Args:
            current_phase: New current phase
            current_task: New current task
            completed_task: Task that was just completed
            blockers: Updated blockers
            project: Project ID (uses current if None)
            user: User ID
            thread: Thread partition under ``author`` ("" = author-level record).
            embodiment: Self-declared runtime form (ADR-2026-05-29-12).
                ``None`` preserves the existing SessionState.embodiment.
            require_user: The user the caller stated. It never selects the
                partition; a value different from the server-resolved user
                raises ``SessionPartitionError`` before any store access.

        Returns:
            SaveSessionResult
        """
        part = self._resolve_partition(
            user, author, thread, for_start=False, require_user=require_user
        )
        # Before any session write; raises EmbodimentValueError (pinned by
        # tests/test_session_embodiment_values.py::TestUnknownValuesRefused).
        validate_embodiment(embodiment)
        user = part.user
        author = part.author
        if project is None or project == "":
            project = self._get_current_project(user)

        if not project:
            return SaveSessionResult(
                success=False,
                saved_to=[],
                message="アクティブなプロジェクトがありません。",
            )

        part = self._canonicalize_author(part)
        author = part.author

        # Load existing state
        existing_state = self.memory.get_session_state(
            project, user, author, part.thread
        )

        # Build updated state
        last_completed = completed_task if completed_task else (existing_state.last_completed if existing_state else "")

        state = SessionState(
            project=project,
            user=user,
            author=author,
            thread=part.thread,
            current_phase=current_phase if current_phase is not None else (existing_state.current_phase if existing_state else ""),
            current_task=current_task if current_task is not None else (existing_state.current_task if existing_state else ""),
            last_completed=last_completed,
            blockers=blockers if blockers is not None else (existing_state.blockers if existing_state else []),
            notes=existing_state.notes if existing_state else "",
            last_summary=existing_state.last_summary if existing_state else "",
            next_action=existing_state.next_action if existing_state else "",
            embodiment=(
                embodiment
                if embodiment is not None
                else (existing_state.embodiment if existing_state else None)
            ),
        )
        
        # Save
        saved_to = []
        result = self.memory.save_session_state(state)
        if result.success:
            saved_to.append("MCP Memory Server")
        else:
            logger.warning(f"Memory Server save failed: {result.message}")

        if saved_to:
            message = "進捗を更新しました。"
        else:
            message = "進捗を更新しました。（永続化されていません）"

        return SaveSessionResult(
            success=True,
            saved_to=saved_to,
            message=message,
            partition=part,
        )

    def update_summary(
        self,
        project: Optional[str] = None,
        description: Optional[str] = None,
        current_phase: Optional[str] = None,
        completed_tasks: Optional[int] = None,
        total_tasks: Optional[int] = None,
        custom_fields: Optional[dict[str, str]] = None,
        user: Optional[str] = None,
    ) -> UpdateSummaryResult:
        """Update the summary sheet with project information.

        Args:
            project: Project ID (None for current)
            description: Project description to update
            current_phase: Current phase name
            completed_tasks: Number of completed tasks
            total_tasks: Total number of tasks
            custom_fields: Additional key-value pairs to add/update
            user: User ID

        Returns:
            UpdateSummaryResult
        """
        user = user or self.user_name

        # Get project config
        if project is None:
            project = self.project_tools.get_current_project_id(user)

        if not project:
            return UpdateSummaryResult(
                success=False,
                message="プロジェクトが選択されていません。",
            )

        config = self.project_tools.get_project_config(project, user)
        if not config:
            return UpdateSummaryResult(
                success=False,
                project=project,
                message=f"プロジェクト '{project}' の設定が見つかりません。",
            )

        try:
            # Check if summary sheet exists
            if not self.sheets.sheet_exists(config.spreadsheet_id, config.sheets.summary):
                return UpdateSummaryResult(
                    success=False,
                    project=project,
                    message=f"サマリシート '{config.sheets.summary}' が見つかりません。",
                )

            # Read current summary data
            range_name = f"{config.sheets.summary}!A:B"
            result = self.sheets.read_range(
                spreadsheet_id=config.spreadsheet_id,
                range_name=range_name,
            )

            rows = result.get("values", [])
            updated_fields = []

            # Build a map of key -> row index
            key_to_row: dict[str, int] = {}
            for idx, row in enumerate(rows):
                if row and len(row) >= 1:
                    key_to_row[row[0]] = idx

            # Update specific fields
            updates_to_make: list[tuple[int, str, str]] = []

            if description is not None and "説明" in key_to_row:
                row_idx = key_to_row["説明"]
                updates_to_make.append((row_idx, "説明", description))
                updated_fields.append("説明")

            if current_phase is not None and "現在のフェーズ" in key_to_row:
                row_idx = key_to_row["現在のフェーズ"]
                updates_to_make.append((row_idx, "現在のフェーズ", current_phase))
                updated_fields.append("現在のフェーズ")

            if completed_tasks is not None and "完了タスク" in key_to_row:
                row_idx = key_to_row["完了タスク"]
                updates_to_make.append((row_idx, "完了タスク", str(completed_tasks)))
                updated_fields.append("完了タスク")

            if total_tasks is not None and "全タスク" in key_to_row:
                row_idx = key_to_row["全タスク"]
                updates_to_make.append((row_idx, "全タスク", str(total_tasks)))
                updated_fields.append("全タスク")

            # Always update 最終更新
            if "最終更新" in key_to_row:
                row_idx = key_to_row["最終更新"]
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                updates_to_make.append((row_idx, "最終更新", now_str))
                updated_fields.append("最終更新")

            # Handle custom fields - append to the end if not exists
            if custom_fields:
                max_row = len(rows)
                for key, value in custom_fields.items():
                    if key in key_to_row:
                        row_idx = key_to_row[key]
                        updates_to_make.append((row_idx, key, value))
                    else:
                        # Append new row
                        updates_to_make.append((max_row, key, value))
                        max_row += 1
                    updated_fields.append(key)

            # Apply updates
            for row_idx, key, value in updates_to_make:
                update_range = f"{config.sheets.summary}!A{row_idx + 1}:B{row_idx + 1}"
                self.sheets.update_range(
                    spreadsheet_id=config.spreadsheet_id,
                    range_name=update_range,
                    values=[[key, value]],
                )

            return UpdateSummaryResult(
                success=True,
                project=project,
                updated_fields=updated_fields,
                message=f"サマリシートを更新しました。更新項目: {', '.join(updated_fields)}",
            )

        except Exception as e:
            logger.error(f"Failed to update summary: {e}")
            return UpdateSummaryResult(
                success=False,
                project=project,
                message=f"サマリシートの更新に失敗しました: {e}",
            )

    def _get_recommended_docs(
        self,
        project: str,
        current_phase: str,
        current_task: str,
    ) -> list[DocReference]:
        """Get recommended documents based on current state.
        
        Args:
            project: Project ID
            current_phase: Current phase
            current_task: Current task
            
        Returns:
            List of recommended DocReference
        """
        recommended = []
        
        # Build phase-task identifier
        phase_task = ""
        if current_phase and current_task:
            # Extract phase number and task number
            # e.g., "Phase 4", "T01" -> "P4-T01"
            phase_num = "".join(c for c in current_phase if c.isdigit())
            task_num = current_task.split(":")[0].strip() if ":" in current_task else current_task
            if phase_num and task_num:
                phase_task = f"P{phase_num}-{task_num}"
        
        # Search catalog for relevant documents
        if phase_task:
            result = self.rag.search_catalog(
                query=phase_task,
                project=project,
                phase_task=phase_task,
                n_results=5,
            )
            
            if result.success:
                for doc in result.documents:
                    meta = doc.metadata
                    recommended.append(DocReference(
                        name=meta.get("name", ""),
                        doc_id=meta.get("doc_id", ""),
                        reason=f"現在タスク ({phase_task}) の関連ドキュメント",
                    ))
        
        # Also search by current task name
        if current_task and len(recommended) < 5:
            task_name = current_task.split(":")[-1].strip() if ":" in current_task else current_task
            
            result = self.rag.search_catalog(
                query=task_name,
                project=project,
                n_results=5 - len(recommended),
            )
            
            if result.success:
                existing_ids = {d.doc_id for d in recommended}
                for doc in result.documents:
                    meta = doc.metadata
                    doc_id = meta.get("doc_id", "")
                    if doc_id not in existing_ids:
                        recommended.append(DocReference(
                            name=meta.get("name", ""),
                            doc_id=doc_id,
                            reason=f"'{task_name}' に関連",
                        ))
        
        return recommended

    def _format_duration(self, duration: timedelta) -> str:
        """Format duration as human-readable string.
        
        Args:
            duration: Time duration
            
        Returns:
            Formatted string
        """
        total_seconds = int(duration.total_seconds())
        
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        
        parts = []
        if hours > 0:
            parts.append(f"{hours}時間")
        if minutes > 0:
            parts.append(f"{minutes}分")
        if seconds > 0 or not parts:
            parts.append(f"{seconds}秒")
        
        return "".join(parts)

    @property
    def is_session_active(self) -> bool:
        """Check if a session is currently active."""
        return self._session_start is not None

    @property
    def current_session_duration(self) -> Optional[timedelta]:
        """Get current session duration."""
        if self._session_start:
            return datetime.now() - self._session_start
        return None

    def list_sessions(
        self,
        project: Optional[str] = None,
        user: Optional[str] = None,
    ) -> ListSessionsResult:
        """List all saved sessions.

        Args:
            project: Filter by project (None for all projects)
            user: Filter by user (None for current user)

        Returns:
            ListSessionsResult with list of sessions
        """
        user = user or self.user_name

        try:
            if project:
                # Get sessions for specific project
                states = self.memory.get_all_sessions_for_project(project)
                # Filter by user if specified
                if user:
                    states = [s for s in states if s.user == user]
            else:
                # Get all sessions for user
                states = self.memory.get_all_sessions_for_user(user)

            sessions = []
            for state in states:
                # Parse updated_at
                updated_at = None
                if state.updated_at:
                    if isinstance(state.updated_at, str):
                        try:
                            updated_at = datetime.fromisoformat(state.updated_at)
                        except ValueError:
                            pass
                    elif isinstance(state.updated_at, datetime):
                        updated_at = state.updated_at

                sessions.append(SessionInfo(
                    project=state.project,
                    user=state.user,
                    author=state.author,
                    current_phase=state.current_phase,
                    current_task=state.current_task,
                    last_completed=state.last_completed,
                    blockers=state.blockers,
                    last_summary=state.last_summary,
                    next_action=state.next_action,
                    updated_at=updated_at,
                    thread=state.thread,
                ))

            # Sort by updated_at descending (most recent first)
            sessions.sort(
                key=lambda s: s.updated_at or datetime.min,
                reverse=True,
            )

            return ListSessionsResult(
                success=True,
                sessions=sessions,
                total_count=len(sessions),
                message=f"{len(sessions)}件のセッションが見つかりました。",
            )

        except Exception as e:
            logger.error(f"Failed to list sessions: {e}")
            return ListSessionsResult(
                success=False,
                message=f"セッション一覧の取得に失敗しました: {e}",
            )

    def delete_session(
        self,
        project: str,
        user: Optional[str] = None,
        author: Optional[str] = None,
        thread: Optional[str] = None,
    ) -> DeleteSessionResult:
        """Delete a saved session.

        Args:
            project: Project ID of the session to delete
            user: User ID (uses default if None)
            author: Context author/role partition (empty = default context)
            thread: Thread partition. With a thread only that thread's key is
                deleted; without one only the author-level (legacy) key is.
                There is no bulk delete of an author's thread keys.

        Returns:
            DeleteSessionResult
        """
        part = self._resolve_partition(user, author, thread, for_start=True)
        user = part.user
        author = part.author
        thread_note = f", thread={part.thread}" if part.thread else ""

        if not project:
            return DeleteSessionResult(
                success=False,
                message="プロジェクトIDが指定されていません。",
            )

        part = self._canonicalize_author(part)
        author = part.author

        try:
            # Check if session exists
            existing = self.memory.get_session_state(
                project, user, author, part.thread
            )
            if not existing:
                return DeleteSessionResult(
                    success=False,
                    project=project,
                    user=user,
                    message=f"セッションが見つかりません: project={project}, user={user}, author={author or '(default)'}{thread_note}",
                )

            # Delete the session
            result = self.memory.delete_session_state(
                project, user, author, part.thread
            )

            if result.success:
                return DeleteSessionResult(
                    success=True,
                    project=project,
                    user=user,
                    message=f"セッションを削除しました: project={project}, user={user}{thread_note}",
                )
            else:
                return DeleteSessionResult(
                    success=False,
                    project=project,
                    user=user,
                    message=f"セッションの削除に失敗しました: {result.message}",
                )

        except Exception as e:
            logger.error(f"Failed to delete session: {e}")
            return DeleteSessionResult(
                success=False,
                project=project,
                user=user,
                message=f"セッションの削除に失敗しました: {e}",
            )

    def list_context_authors(
        self,
        project: str,
        user: Optional[str] = None,
    ) -> ContextAuthorsResult:
        """List the distinct context authors saved for a project.

        Surfaces which authors/roles already have a persisted context so the
        caller can avoid duplicates from naming variations and can verify
        whether their own author's context exists.

        One entry per raw ``(user, author)`` pair, as stored: spelling
        variants are not merged, so the variation itself stays visible
        (rev3 §3, msg-554). Each non-empty author is resolved once with the
        ADR-11 resolver (``partition_resolver.resolve_in``) against its
        user's identity set, which is read once per user per call.
        ``canonical_author`` and the ``identity`` join both come from that one
        result. An author that does not resolve is not an error here (the
        listing is read-only): it gets ``canonical_author=None``,
        ``identity=None`` and ``unresolved_reason`` ``"not_found"`` or
        ``"collision"``. Pinned by
        ``tests/test_session_thread_partition.py::TestListContextAuthorsResolution``.

        Args:
            project: Project to inspect.
            user: Optional user filter (None = all users for the project).

        Returns:
            ContextAuthorsResult sorted most-recently-updated first.
        """
        if not project:
            return ContextAuthorsResult(
                success=False,
                message="プロジェクトIDが指定されていません。",
            )

        try:
            raw = self.memory.list_context_authors(
                project, user or "", join_identity=False,
            )
            identities_by_user: dict[str, dict[str, Any]] = {}
            authors = []
            for entry in raw:
                updated_at = None
                value = entry.get("updated_at")
                if isinstance(value, str) and value:
                    try:
                        updated_at = datetime.fromisoformat(value)
                    except ValueError:
                        pass
                elif isinstance(value, datetime):
                    updated_at = value

                entry_author = entry.get("author", "")
                entry_user = entry.get("user", "")
                canonical: Optional[str] = None
                reason: Optional[str] = None
                identity_info = None
                if entry_author:
                    if entry_user not in identities_by_user:
                        identities_by_user[entry_user] = (
                            {
                                i.identity_name: i
                                for i in self.memory.list_identities(entry_user)
                                if i.identity_name
                            }
                            if entry_user
                            else {}
                        )
                    by_name = identities_by_user[entry_user]
                    try:
                        canonical = resolve_in(by_name, entry_author)
                    except PartitionNotFoundError as e:
                        reason = "collision" if e.collisions else "not_found"
                    else:
                        # The same conversion boundary the low-level join
                        # uses (``_identity_to_response_dict``), then the
                        # one dict -> IdentityInfo mapping below.
                        identity_info = _identity_info_from_response_dict(
                            _identity_to_response_dict(by_name[canonical])
                        )
                authors.append(ContextAuthor(
                    author=entry_author,
                    user=entry_user,
                    current_phase=entry.get("current_phase", ""),
                    current_task=entry.get("current_task", ""),
                    updated_at=updated_at,
                    identity=identity_info,
                    canonical_author=canonical,
                    unresolved_reason=reason,
                ))

            return ContextAuthorsResult(
                success=True,
                project=project,
                authors=authors,
                total_count=len(authors),
                message=f"{len(authors)}件のコンテキストauthorが見つかりました。",
            )
        except Exception as e:
            logger.error(f"Failed to list context authors: {e}")
            return ContextAuthorsResult(
                success=False,
                project=project,
                message=f"コンテキストauthor一覧の取得に失敗しました: {e}",
            )

    def list_identities(self) -> ListIdentitiesResult:
        """The identity names saved under the configured ``user_name``.

        Takes no owner: the caller cannot choose whose names are listed
        (T-prismind-list-identities-for-conclair-sync v0.2, Obj-1-1). Any
        detected failure, including a record without a usable name, gives
        ``success=False`` and no names, never a partial list
        (``MemoryClient.list_identities_strict``, which also states what
        cannot be detected: a truncated backend listing, concurrent writes). The message names the
        failure only, never a record's content.
        Pinned by ``tests/test_list_identities.py::TestSessionToolsListIdentities``.
        """
        if not self.user_name:
            return ListIdentitiesResult(
                success=False, message="user_name が設定されていません。",
            )
        try:
            names = self.memory.list_identities_strict(self.user_name)
        except Exception as e:
            # Neither the log nor the reply carries the exception text: a
            # backend error may quote record content. Only a fixed category
            # goes out. Pinned by
            # tests/test_list_identities.py::TestListIdentitiesDispatch::test_backend_exception_text_is_not_disclosed.
            category = _identity_listing_failure_category(e)
            logger.error(f"Failed to list identities: {category}")
            return ListIdentitiesResult(
                success=False,
                message=f"identity一覧の取得に失敗しました: {category}",
            )
        return ListIdentitiesResult(
            success=True,
            identity_names=names,
            message=f"{len(names)} 件のidentityがあります。",
        )

    def get_identity(
        self,
        identity_name: str,
        user: Optional[str] = None,
    ) -> GetIdentityResult:
        """Look up a single identity record by name (cross-project).

        Exists because ``list_context_authors`` cannot answer this question:
        that call is *project-scoped* and enumerates SessionState partitions,
        so an identity that is registered but has no saved session state in
        the queried project is simply absent from its output. Magickit's
        role × allowed_roles gate (T-magickit-identity-extension msg-002
        §2.3 / msg-017 I-2) must resolve ``allowed_roles`` for **any**
        author, including one that has never checkpointed in that project --
        e.g. ``Einstein`` in ``spirrow-magickit``. Resolving via
        ``list_context_authors`` would report such an actor as "unregistered"
        and silently skip the check, which is exactly the failure mode the
        gate exists to prevent.

        Reads only; identity records are written by ``upsert_identity``.

        Args:
            identity_name: Stable identity slug (e.g. "Einstein"). Same value
                ``SessionState.author`` / ``upsert_identity`` use.
            user: Owner. Defaults to the configured ``user_name`` -- the same
                fallback ``upsert_identity`` applies, so a record written
                without an explicit user is readable without one.

        Returns:
            GetIdentityResult. A missing record is ``success=True,
            found=False`` (a well-formed negative answer), NOT a failure.
            ``success=False`` is reserved for a lookup that could not be
            performed, so callers can fail closed on it.
        """
        if not identity_name:
            return GetIdentityResult(
                success=False, message="identity_name が指定されていません。",
            )

        owner = user or self.user_name
        try:
            identity = self.memory.get_identity(owner, identity_name)
        except Exception as e:
            logger.error(f"Failed to get identity: {e}")
            return GetIdentityResult(
                success=False, message=f"identityの取得に失敗しました: {e}",
            )

        if identity is None:
            return GetIdentityResult(
                success=True,
                found=False,
                message=f"identity '{identity_name}' は未登録です。",
            )

        return GetIdentityResult(
            success=True,
            found=True,
            identity=IdentityInfo(
                identity_name=identity.identity_name,
                user=identity.user,
                allowed_roles=list(identity.allowed_roles),
                independence_class=identity.independence_class,
                persona_description=identity.persona_description,
                created_at=identity.created_at,
                updated_at=identity.updated_at,
            ),
            message=f"identity '{identity_name}' を取得しました。",
        )

    def upsert_identity(
        self,
        identity_name: str,
        independence_class: str,
        allowed_roles: Optional[list[str]] = None,
        keep_allowed_roles: bool = False,
        persona_description: Optional[str] = None,
        user: Optional[str] = None,
    ) -> UpsertIdentityResult:
        """Create or update an identity record (cross-project actor declaration).

        Identity records live in a separate key space from session state
        (``prismind:identity:{user}:{identity_name}``), so the actor's static
        attributes (allowed_roles / independence_class / persona_description)
        survive across projects and contexts. ``identity_name`` is the same
        value ``SessionState.author`` uses, which lets ``list_context_authors``
        join the identity record onto each author entry.

        Required-field semantics realize ADR-2026-05-27-09 D-3's
        persona-continuity gate at the API level (msg-001 §C-4
        "書き忘れ不能" guarantee, locked by msg-005 D-5 (α)):

        - ``independence_class`` is required on every upsert (re-declared,
          not preserved).
        - ``allowed_roles`` is required unless ``keep_allowed_roles=True``,
          which explicitly preserves the existing list. Passing both
          ``allowed_roles`` and ``keep_allowed_roles=True`` is a conflict.
          ``allowed_roles=[]`` is a legal explicit declaration meaning
          "this actor may assume no roles" (distinct from "preserve" --
          use ``keep_allowed_roles=True`` for that). It is unusual but
          legal; once role checks are live (P2), every role-bearing post
          from such an actor will be rejected.
        - ``persona_description`` is optional; pass ``None`` (or omit) to
          preserve the existing value.

        ``embodiment`` is not a parameter: it was removed from the identity
        record in G1 of ADR-2026-05-29-12 step (iii) (spirrow-prismind
        T-adr12-g1-identity-embodiment-removal). The runtime form is
        self-declared on session state instead. The MCP dispatch refuses a
        non-null ``embodiment`` argument before this method is reached.

        Enum validation: ``independence_class`` ∈ ``INDEPENDENCE_CLASS_VALUES``.
        Empty strings and unknown values are rejected.

        Args:
            identity_name: Stable identity slug (e.g. "Heisenberg").
            independence_class: Actor's gating class for D-3. Required.
            allowed_roles: Roles this identity may assume (e.g.
                ["proposer", "reviewer"]). Required unless
                ``keep_allowed_roles=True``.
            keep_allowed_roles: If True, preserve the existing list.
                Mutually exclusive with ``allowed_roles``.
            persona_description: Optional human-readable persona note.
                ``None`` preserves the existing value.
            user: Owner. Defaults to the configured user_name.

        Returns:
            UpsertIdentityResult with the persisted record and a ``created``
            flag indicating whether a new record was written. Validation
            failures return ``success=False`` with a descriptive message
            (no record is written).
        """
        if not identity_name:
            return UpsertIdentityResult(
                success=False, message="identity_name が指定されていません。",
            )

        if independence_class not in INDEPENDENCE_CLASS_VALUES:
            return UpsertIdentityResult(
                success=False,
                message=(
                    f"independence_class は {list(INDEPENDENCE_CLASS_VALUES)} のいずれかが必須です "
                    f"(指定値: {independence_class!r})。"
                ),
            )

        if allowed_roles is not None and keep_allowed_roles:
            return UpsertIdentityResult(
                success=False,
                message=(
                    "allowed_roles と keep_allowed_roles=True は同時に指定できません。"
                ),
            )

        # PR-1b of T-prismind-session-user-from-authenticated-principal (r10
        # §2 msg-600, r11 §2 msg-602), on every transport. A supplied
        # ``allowed_roles`` must be a list of strings: a bare string would
        # otherwise pass the membership test below and be split into
        # characters by ``list()``. Omitted and ``None`` stay the existing
        # "not supplied" branch (keep, or refused below). Then B31, ADR-25
        # D-6: role ``human`` is granted only to the identity whose ADR-11
        # key is ``human``. Both run before any store access. Pinned by
        # tests/test_identity_network_dispatch.py::TestStdioAllowedRolesInput
        # and ::TestHumanRoleGrant.
        if allowed_roles is not None:
            if not isinstance(allowed_roles, list) or not all(
                isinstance(r, str) for r in allowed_roles
            ):
                return UpsertIdentityResult(
                    success=False,
                    error="invalid_allowed_roles",
                    message="allowed_roles は文字列のリストで指定してください。",
                )
            if "human" in allowed_roles and not (
                isinstance(identity_name, str)
                and normalize_author(identity_name) == "human"
            ):
                return UpsertIdentityResult(
                    success=False,
                    error="human_role_grant_not_allowed",
                    message=(
                        f"role 'human' は identity 'human' にだけ付与できます "
                        f"({identity_name!r} には付与できません、ADR-2026-11-28-25 D-6)。"
                    ),
                )

        owner = user or self.user_name

        # ADR-11 injectivity before any write (rev3 §2 msg-554, as amended by
        # rev3.1 Obj-3-1 msg-556): judge the identity set as it would be after
        # this write, with the resolver's own rule (``check_identity_set``),
        # so the order of registration does not matter. A collision that
        # involves ``identity_name`` refuses the write; a different spelling
        # is never treated as an update of the existing record. A set that
        # cannot be read refuses too (fail-closed). The check and the write
        # are not atomic (best-effort); atomic identity creation is tracked
        # on T-prismind-identity-create-atomic. Pinned by
        # ``tests/test_session_thread_partition.py::TestUpsertIdentityInjectivity``.
        try:
            registered = [
                i.identity_name for i in self.memory.list_identities(owner)
                if i.identity_name
            ]
        except Exception as e:
            logger.error(f"Failed to list identities: {e}")
            return UpsertIdentityResult(
                success=False,
                message=f"identity一覧を読めないため保存しませんでした: {e}",
            )
        collisions = [
            c for c in check_identity_set(set(registered) | {identity_name})
            if identity_name in c.names
        ]
        if collisions:
            names = sorted({n for c in collisions for n in c.names})
            return UpsertIdentityResult(
                success=False,
                message=(
                    f"identity '{identity_name}' は既存の identity と正規化後の名前が衝突するため"
                    f"保存しませんでした (衝突: {', '.join(names)})。"
                ),
            )

        existing = self.memory.get_identity(owner, identity_name)

        if keep_allowed_roles:
            if existing is None:
                return UpsertIdentityResult(
                    success=False,
                    message=(
                        "keep_allowed_roles=True は既存 identity の更新時のみ使用できます "
                        f"(identity '{identity_name}' は未登録)。"
                    ),
                )
            roles = list(existing.allowed_roles)
        else:
            if allowed_roles is None:
                return UpsertIdentityResult(
                    success=False,
                    message=(
                        "allowed_roles は必須です (preserve したい場合は "
                        "keep_allowed_roles=True を指定してください)。"
                    ),
                )
            roles = list(allowed_roles)

        identity = Identity(
            identity_name=identity_name,
            user=owner,
            allowed_roles=roles,
            independence_class=independence_class,
            persona_description=(
                persona_description
                if persona_description is not None
                else (existing.persona_description if existing else "")
            ),
            created_at=(existing.created_at if existing else ""),
        )

        try:
            result = self.memory.save_identity(identity)
        except Exception as e:
            logger.error(f"Failed to save identity: {e}")
            return UpsertIdentityResult(
                success=False, message=f"identityの保存に失敗しました: {e}",
            )

        if not result.success:
            return UpsertIdentityResult(
                success=False, message=result.message or "identityの保存に失敗しました。",
            )

        info = IdentityInfo(
            identity_name=identity.identity_name,
            user=identity.user,
            allowed_roles=list(identity.allowed_roles),
            independence_class=identity.independence_class,
            persona_description=identity.persona_description,
            created_at=identity.created_at,
            updated_at=identity.updated_at,
        )
        created = existing is None
        return UpsertIdentityResult(
            success=True,
            identity=info,
            created=created,
            message=(
                f"identity '{identity_name}' を作成しました。"
                if created
                else f"identity '{identity_name}' を更新しました。"
            ),
        )


def _identity_listing_failure_category(error: Exception) -> str:
    """A fixed category for a listing failure; never the exception's text."""
    if isinstance(error, IdentityListingError):
        return "invalid_record"
    if isinstance(error, MemoryBackendError):
        return "backend_error"
    return "unexpected_error"
