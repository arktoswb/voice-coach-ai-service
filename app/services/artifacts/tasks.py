"""Tasks that create or remake an artifact with an agent, by the artifact tasks
config.

A request starts a task and answers at once; the client polls the task until
it ends. The request builds the agent's input, so the agent sees the artifacts
as they were when the user asked: the user's artifacts with ai_can_read on and,
for a remake, the artifact itself. A worker thread then runs the agent through
run_agent(), which logs the call and runs any enabled experiment, repairs the
answer with build_document() and saves it. A remake replaces the artifact, or
saves a new one when the agent says the request no longer fits it; either can
be undone (see service.py). A replacing remake is saved only if the
artifact's content has not changed since it was asked for (service.remake()).

Tasks live in memory, in the ArtifactTasks the app keeps: a restart forgets
them. A finished task is kept for finished.keep_seconds. At most one remake
runs per artifact; asking again answers the running task. No streaming.
"""

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import AppConfig, ErrorAnswer
from app.core.errors import ApiError
from app.models import User
from app.services.agents.core import AgentCallError, run_agent
from app.services.agents.create_artifact import CreateArtifactInput
from app.services.agents.providers import Providers
from app.services.agents.remake_artifact import (
    RemakeArtifactInput,
    RemakeArtifactOutput,
)
from app.services.artifacts import service
from app.services.artifacts.document import (
    ArtifactDocument,
    ArtifactDraft,
    ArtifactRules,
)
from app.services.artifacts.service import RemakeSavedAs, Saved
from app.services.users.service import lock_existing

logger = logging.getLogger(__name__)


def _level(name: str) -> int:
    return logging.getLevelNamesMapping()[name]


class TaskKind(StrEnum):
    CREATE = "create"
    REMAKE = "remake"


class TaskStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


_AGENTS = {TaskKind.CREATE: "create_artifact", TaskKind.REMAKE: "remake_artifact"}


@dataclass
class ArtifactTask:
    id: str
    kind: TaskKind
    user_id: int
    prompt: str
    # How many of the user's artifacts with ai_can_read on the agent is given.
    context_artifact_count: int
    # The artifact to remake. None for a create.
    artifact_id: int | None
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    status: TaskStatus = TaskStatus.PENDING
    # The artifact saved, once it is: a new one, or for a remake the remade
    # one replaced.
    saved_artifact_id: int | None = None
    saved_as: RemakeSavedAs | None = None
    # The agent_calls row of the control call, once the agent was called.
    agent_call_id: int | None = None
    # What the repair changed or dropped in the agent's answer.
    repairs: list[str] = field(default_factory=list)
    error: ErrorAnswer | None = None

    @property
    def duration_ms(self) -> int:
        end = self.finished if self.finished is not None else time.monotonic()
        return round((end - self.started) * 1000)


# Called with a new task before its work starts, so its events come in order.
OnStart = Callable[[ArtifactTask], None]
# Called in the worker thread when a task ends, with how it ended and what it
# saved, before the task's status shows it. The router passes callbacks that
# emit the task's telemetry.
OnFinish = Callable[[ArtifactTask, TaskStatus, Saved | None], None]


class ArtifactTasks:
    def __init__(
        self,
        config: AppConfig,
        session_factory: sessionmaker[Session],
        providers: Providers,
    ) -> None:
        self._config = config
        self._factory = session_factory
        self._providers = providers
        self._settings = config.artifact_tasks
        self._executor = ThreadPoolExecutor(
            max_workers=self._settings.running.max_parallel_tasks,
            thread_name_prefix="artifact-task",
        )
        self._lock = threading.Lock()
        self._tasks: dict[str, ArtifactTask] = {}
        # Artifact id -> the task remaking it, while it runs.
        self._remaking: dict[int, str] = {}

    def get(self, user: User, task_id: str) -> ArtifactTask:
        with self._lock:
            self._forget_old()
            task = self._tasks.get(task_id)
        if task is None or task.user_id != user.id:
            raise ApiError(self._settings.answers.task_not_found)
        return task

    def start_create(
        self,
        db: Session,
        user: User,
        prompt: str,
        on_start: OnStart,
        on_finish: OnFinish,
    ) -> ArtifactTask:
        prompt = self._check_prompt(prompt)
        context = self._context(db, user, None)
        agent_input = CreateArtifactInput(
            prompt=prompt, context_artifacts=context, rules=self._rules()
        )
        task = self._new(TaskKind.CREATE, user, prompt, len(context), None)
        with self._lock:
            unfinished = self._unfinished()
            self._tasks[task.id] = task
        self._log_if_waiting(task, unfinished)
        on_start(task)
        self._executor.submit(self._run, task, agent_input, None, on_finish)
        return task

    def start_remake(
        self,
        db: Session,
        user: User,
        artifact_id: int,
        prompt: str,
        on_start: OnStart,
        on_finish: OnFinish,
    ) -> ArtifactTask:
        """The new task, or the task already remaking the artifact, for which
        on_start is not called."""
        prompt = self._check_prompt(prompt)
        artifact = service.get_artifact(db, self._config, user, artifact_id)
        with self._lock:
            running = self._remaking.get(artifact_id)
            if running is not None:
                return self._tasks[running]
        document = service.document_of(artifact)
        context = self._context(db, user, artifact_id)
        agent_input = RemakeArtifactInput(
            prompt=prompt,
            artifact=ArtifactDraft.of(document),
            context_artifacts=context,
            rules=self._rules(),
        )
        task = self._new(TaskKind.REMAKE, user, prompt, len(context), artifact_id)
        with self._lock:
            # Checked again: another request may have started one meanwhile.
            running = self._remaking.get(artifact_id)
            if running is not None:
                return self._tasks[running]
            unfinished = self._unfinished()
            self._tasks[task.id] = task
            self._remaking[artifact_id] = task.id
        self._log_if_waiting(task, unfinished)
        on_start(task)
        self._executor.submit(self._run, task, agent_input, document, on_finish)
        return task

    def shutdown(self) -> None:
        """Stop taking tasks. Tasks not started yet are dropped; running ones
        end on their own."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    # Starting

    def _check_prompt(self, prompt: str) -> str:
        text = prompt.strip()
        too_long = len(text) > self._settings.user_request.max_length
        if too_long:
            logger.log(
                _level(self._settings.user_request.max_length_reached_log_level),
                "Artifact task user request of %d characters is over the limit of %d",
                len(text),
                self._settings.user_request.max_length,
            )
        if not text or too_long:
            raise ApiError(
                self._settings.answers.prompt_invalid,
                max_length=self._settings.user_request.max_length,
            )
        return text

    def _context(
        self, db: Session, user: User, exclude_id: int | None
    ) -> list[ArtifactDraft]:
        settings = self._settings.context
        # One more than the limit, to tell whether the limit cut the list.
        readable = service.ai_readable(
            db, user, exclude_id, limit=settings.max_artifacts + 1
        )
        if len(readable) > settings.max_artifacts:
            logger.log(
                _level(settings.max_artifacts_reached_log_level),
                "User %s has more than %d artifacts the agent can read; "
                "it reads the newest %d",
                user.id,
                settings.max_artifacts,
                settings.max_artifacts,
            )
        return [
            ArtifactDraft.of(document)
            for _, document in readable[: settings.max_artifacts]
        ]

    def _rules(self) -> ArtifactRules:
        return ArtifactRules.of(self._config.artifacts)

    def _new(
        self,
        kind: TaskKind,
        user: User,
        prompt: str,
        context_count: int,
        artifact_id: int | None,
    ) -> ArtifactTask:
        return ArtifactTask(
            id=f"t_{uuid.uuid4().hex}",
            kind=kind,
            user_id=user.id,
            prompt=prompt,
            context_artifact_count=context_count,
            artifact_id=artifact_id,
        )

    def _log_if_waiting(self, task: ArtifactTask, unfinished: int) -> None:
        """Log a new task that waits for a free worker. unfinished is how many
        tasks were running or waiting before it."""
        running = self._settings.running
        if unfinished >= running.max_parallel_tasks:
            logger.log(
                running.reached_max_parallel_tasks_log_level.number,
                "Artifact task %s waits: %s tasks unfinished, at most %s run at once",
                task.id,
                unfinished,
                running.max_parallel_tasks,
            )

    def _unfinished(self) -> int:
        """How many tasks run or wait. Call with the lock held."""
        return sum(t.status is TaskStatus.PENDING for t in self._tasks.values())

    def _forget_old(self) -> None:
        """Drop finished tasks older than finished.keep_seconds. Call with the
        lock held."""
        now = time.monotonic()
        keep = self._settings.finished.keep_seconds
        old = [
            task_id
            for task_id, task in self._tasks.items()
            if task.status is not TaskStatus.PENDING
            and task.finished is not None
            and now - task.finished > keep
        ]
        for task_id in old:
            del self._tasks[task_id]

    # Running, in a worker thread

    def _run(
        self,
        task: ArtifactTask,
        agent_input: BaseModel,
        based_on: ArtifactDocument | None,
        on_finish: OnFinish,
    ) -> None:
        saved: Saved | None = None
        status = TaskStatus.FAILED
        try:
            with self._factory() as db:
                saved = self._write(db, task, agent_input, based_on)
            status = TaskStatus.SUCCEEDED
        except ApiError as error:
            task.error = error.answer
            task.repairs = error.details.get("repairs", task.repairs)
            logger.log(
                logging.getLevelNamesMapping()[
                    self._settings.finished.failure_log_level
                ],
                "Artifact %s task %s failed: %s %s",
                task.kind,
                task.id,
                error.answer.code,
                task.repairs,
            )
        except Exception:
            # ERROR: expected failures are ApiErrors, so this is a bug.
            # Lowering the level would hide it from the error tracker.
            logger.exception("Artifact %s task %s crashed", task.kind, task.id)
            task.error = self._settings.answers.task_crashed
        task.finished = time.monotonic()
        # Before the status changes, so a client that sees the task end can
        # find its events.
        try:
            on_finish(task, status, saved)
        except Exception:
            # ERROR: on_finish only emits telemetry, which fails only on a bug.
            logger.exception(
                "Artifact %s task %s: on_finish failed", task.kind, task.id
            )
        with self._lock:
            task.status = status
            if task.kind is TaskKind.REMAKE and task.artifact_id is not None:
                self._remaking.pop(task.artifact_id, None)
            self._forget_old()

    def _write(
        self,
        db: Session,
        task: ArtifactTask,
        agent_input: BaseModel,
        based_on: ArtifactDocument | None,
    ) -> Saved:
        """Run the agent and save its answer. Raises ApiError for a failure
        the task reports."""
        user = db.get(User, task.user_id)
        if user is None:
            raise ApiError(self._config.users.answers.user_not_found)
        try:
            result = run_agent(
                db,
                self._config,
                self._providers,
                _AGENTS[task.kind],
                agent_input,
                user_id=user.id,
            )
        except AgentCallError as error:
            task.agent_call_id = error.call_id
            raise ApiError(self._settings.answers.agent_failed) from error
        task.agent_call_id = result.call_id
        # The user may have been deleted while the agent ran. If not, the lock
        # keeps a delete waiting until the artifact is saved.
        if not lock_existing(db, task.user_id):
            raise ApiError(self._config.users.answers.user_not_found)
        output = result.output
        assert isinstance(output, ArtifactDraft)  # both agents' output
        content = output.to_content()
        if task.kind is TaskKind.CREATE:
            saved = service.create(db, self._config, user, content)
        elif isinstance(output, RemakeArtifactOutput) and output.new_artifact:
            saved = service.remake_as_new(db, self._config, user, content, task.id)
        else:
            assert task.artifact_id is not None and based_on is not None
            saved = service.remake(
                db, self._config, user, task.artifact_id, content, based_on, task.id
            )
        task.saved_artifact_id = saved.artifact.id
        task.saved_as = (
            RemakeSavedAs.REPLACED if saved.before is not None else RemakeSavedAs.NEW
        )
        task.repairs = saved.repairs
        return saved
