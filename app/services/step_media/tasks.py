"""Tasks that draw an image or video for one step with an agent, by the step
media config.

They work like the tasks that create and remake artifacts (see
artifacts/tasks.py), in their own worker threads, so slow drawings never hold
those up: a request starts a task and answers at once, the client polls it,
and tasks live in memory. The request picks the reference image, so the agent
draws from what the user saw when asking. The worker runs the agent, which
saves the image, and puts it on the step, wherever the step is by then. At most
one task runs per step; asking again answers the running one, also when the step
has moved since.
"""

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import AppConfig, ErrorAnswer, MediaKind
from app.core.errors import ApiError
from app.models import User
from app.services.agents.core import AgentCallError, run_agent
from app.services.agents.generate_step_media import (
    AGENT_OF_KIND,
    GenerateStepMediaInput,
)
from app.services.agents.providers import Providers
from app.services.agents.spec import GeneratedMedia
from app.services.artifacts import service
from app.services.artifacts.document import StepMedia
from app.services.artifacts.service import Saved, StepPlace
from app.services.artifacts.tasks import TaskStatus
from app.services.media.store import (
    ImageReference,
    UnknownReferenceError,
    delete_unused,
)
from app.services.step_media.references import OfferedReference, pick
from app.services.users.service import lock_existing

logger = logging.getLogger(__name__)


@dataclass
class StepMediaTask:
    id: str
    user_id: int
    artifact_id: int
    # The step when the user asked, which finds it again if it moved.
    place: StepPlace
    kind: MediaKind
    reference: OfferedReference
    # Whether the client named the reference.
    reference_chosen: bool
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    status: TaskStatus = TaskStatus.PENDING
    # The image, once drawn, and the step's position it was saved at.
    media: StepMedia | None = None
    saved_step_index: int | None = None
    # The agent_calls row of the control call, once the agent was called.
    agent_call_id: int | None = None
    error: ErrorAnswer | None = None

    @property
    def step_index(self) -> int:
        return self.place.index

    @property
    def step_text(self) -> str:
        return self.place.text

    @property
    def duration_ms(self) -> int:
        end = self.finished if self.finished is not None else time.monotonic()
        return round((end - self.started) * 1000)


# Called with a new task before its work starts, and in the worker thread when
# it ends, before its status shows it. The router emits telemetry with them.
OnStart = Callable[[StepMediaTask], None]
OnFinish = Callable[[StepMediaTask, TaskStatus, Saved | None], None]


class StepMediaTasks:
    def __init__(
        self,
        config: AppConfig,
        session_factory: sessionmaker[Session],
        providers: Providers,
    ) -> None:
        self._config = config
        self._factory = session_factory
        self._providers = providers
        self._settings = config.step_media
        self._executor = ThreadPoolExecutor(
            max_workers=self._settings.running.max_parallel_tasks,
            thread_name_prefix="step-media-task",
        )
        self._lock = threading.Lock()
        self._tasks: dict[str, StepMediaTask] = {}

    def get(self, user: User, task_id: str) -> StepMediaTask:
        with self._lock:
            self._forget_old()
            task = self._tasks.get(task_id)
        if task is None or task.user_id != user.id:
            raise ApiError(self._settings.answers.task_not_found)
        return task

    def start(
        self,
        db: Session,
        user: User,
        artifact_id: int,
        step_index: int,
        step_text: str,
        kind: MediaKind,
        chosen: ImageReference | None,
        on_start: OnStart,
        on_finish: OnFinish,
    ) -> StepMediaTask:
        """The new task, or the one already drawing the step, for which
        on_start is not called. Raises ApiError when the artifact, the step or
        the chosen reference is not there."""
        artifact = service.get_artifact(db, self._config, user, artifact_id)
        document = service.document_of(artifact)
        steps = document.steps
        if not 0 <= step_index < len(steps) or steps[step_index].text != step_text:
            raise ApiError(self._settings.answers.step_not_found)
        reference = pick(db, self._config, user, artifact, step_index, chosen)
        task = StepMediaTask(
            id=f"t_{uuid.uuid4().hex}",
            user_id=user.id,
            artifact_id=artifact_id,
            place=service.step_place(document, step_index),
            kind=kind,
            reference=reference,
            reference_chosen=chosen is not None,
        )
        agent_input = GenerateStepMediaInput(
            artifact_title=document.title,
            artifact_description=document.description,
            step_text=step_text,
            reference=reference.reference,
        )
        with self._lock:
            for running in self._tasks.values():
                if (
                    running.status is TaskStatus.PENDING
                    and running.artifact_id == artifact_id
                    and running.step_text == step_text
                    # Where its image would go now: the step may have moved.
                    and service.find_step(document, running.place) == step_index
                ):
                    return running
            unfinished = self._unfinished()
            self._tasks[task.id] = task
        self._log_if_waiting(task, unfinished)
        on_start(task)
        self._executor.submit(self._run, task, agent_input, on_finish)
        return task

    def shutdown(self) -> None:
        """Stop taking tasks. Tasks not started yet are dropped; running ones
        end on their own."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _log_if_waiting(self, task: StepMediaTask, unfinished: int) -> None:
        """Log a new task that waits for a free worker. unfinished is how many
        tasks were running or waiting before it."""
        running = self._settings.running
        if unfinished >= running.max_parallel_tasks:
            logger.log(
                running.reached_max_parallel_tasks_log_level.number,
                "Step media task %s waits: %s tasks unfinished, at most %s run at once",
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
        self._tasks = {
            task_id: task
            for task_id, task in self._tasks.items()
            if task.status is TaskStatus.PENDING
            or task.finished is None
            or now - task.finished <= keep
        }

    # Running, in a worker thread

    def _run(
        self,
        task: StepMediaTask,
        agent_input: GenerateStepMediaInput,
        on_finish: OnFinish,
    ) -> None:
        saved: Saved | None = None
        status = TaskStatus.FAILED
        try:
            with self._factory() as db:
                saved = self._draw(db, task, agent_input)
            status = TaskStatus.SUCCEEDED
        except ApiError as error:
            task.error = error.answer
            logger.log(
                self._settings.finished.failure_log_level.number,
                "Step media task %s failed: %s",
                task.id,
                error.answer.code,
            )
        except Exception:
            # ERROR: expected failures are ApiErrors, so this is a bug.
            # Lowering the level would hide it from the error tracker.
            logger.exception("Step media task %s crashed", task.id)
            task.error = self._settings.answers.task_crashed
        task.finished = time.monotonic()
        # Before the status changes, so a client that sees the task end can
        # find its events.
        try:
            on_finish(task, status, saved)
        except Exception:
            # ERROR: on_finish only emits telemetry, which fails only on a bug.
            logger.exception("Step media task %s: on_finish failed", task.id)
        with self._lock:
            task.status = status
            self._forget_old()
        if saved is not None:
            self._clean_up(task)

    def _draw(
        self, db: Session, task: StepMediaTask, agent_input: GenerateStepMediaInput
    ) -> Saved:
        """Run the agent and put its image on the step. Raises ApiError for a
        failure the task reports."""
        user = db.get(User, task.user_id)
        if user is None:
            raise ApiError(self._config.users.answers.user_not_found)
        try:
            result = run_agent(
                db,
                self._config,
                self._providers,
                AGENT_OF_KIND[task.kind],
                agent_input,
                user_id=user.id,
            )
        except UnknownReferenceError as error:
            raise ApiError(self._settings.answers.reference_not_found) from error
        except AgentCallError as error:
            task.agent_call_id = error.call_id
            if not lock_existing(db, task.user_id):
                raise ApiError(self._config.users.answers.user_not_found) from error
            raise ApiError(self._settings.answers.agent_failed) from error
        task.agent_call_id = result.call_id
        drawn = result.output
        assert isinstance(drawn, GeneratedMedia)  # both agents' output
        media = StepMedia(id=drawn.media_id, kind=drawn.kind)
        task.media = media
        # The user may have been deleted while the agent ran. If not, the lock
        # keeps a delete waiting until the artifact is saved.
        if not lock_existing(db, task.user_id):
            raise ApiError(self._config.users.answers.user_not_found)
        saved, task.saved_step_index = service.set_step_media(
            db,
            self._config,
            user,
            task.artifact_id,
            task.place,
            media,
            task.id,
        )
        return saved

    def _clean_up(self, task: StepMediaTask) -> None:
        """Delete the user's old unused images. The task has ended by now, so
        a failure here does not fail it."""
        try:
            with self._factory() as db:
                user = db.get(User, task.user_id)
                if user is not None:
                    delete_unused(db, self._config, user)
        except Exception:
            # ERROR: nothing here is expected to fail, so this is a bug.
            logger.exception("Deleting unused images of user %s failed", task.user_id)
