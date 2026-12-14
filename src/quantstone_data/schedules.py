"""单进程内的持久化增量采集定时器，复用普通采集任务和执行器。"""

import calendar
import threading
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .collection import (
    build_collection_job,
    enqueue_collection_job,
    has_completed_initial_collection,
)
from .collection_schemas import CollectionJobCreate
from .collector_registry import get_operation
from .database import get_session
from .logging_config import log_event
from .models import CollectionJob, CollectionSchedule, Dataset, MaintenanceJob

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEDULE_LOCK = threading.RLock()
BUSY = {"queued", "running", "cancelling", "scanning", "importing"}
router = APIRouter(prefix="/collection-schedules", tags=["collection schedules"])
SessionDep = Annotated[Session, Depends(get_session)]


class ScheduleInput(BaseModel):
    dataset_id: str = Field(min_length=1, max_length=255)
    enabled: bool = True
    frequency: Literal["daily", "weekly", "monthly"] = "daily"
    time_of_day: str = Field(default="18:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    day_of_month: int = Field(default=1, ge=1, le=31)
    end_date_offset_days: int = Field(default=0, ge=0, le=30)

    @model_validator(mode="after")
    def validate_weekdays(self):
        if any(day < 0 or day > 6 for day in self.weekdays):
            raise ValueError("星期必须在周一至周日之间")
        self.weekdays = sorted(set(self.weekdays))
        if self.frequency == "weekly" and not self.weekdays:
            raise ValueError("请至少选择一个星期")
        return self


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def next_run(config, after: datetime) -> datetime:
    """严格晚于 after；每月 29–31 日在短月按月末执行。"""
    local = as_utc(after).astimezone(SHANGHAI)
    hour, minute = map(int, config.time_of_day.split(":"))
    for offset in range(63):
        day = local.date() + timedelta(days=offset)
        if config.frequency == "weekly" and day.weekday() not in config.weekdays:
            continue
        if config.frequency == "monthly":
            target = min(config.day_of_month, calendar.monthrange(day.year, day.month)[1])
            if day.day != target:
                continue
        candidate = datetime.combine(day, time(hour, minute), SHANGHAI)
        if candidate > local:
            return candidate.astimezone(UTC)
    raise ValueError("无法计算下次运行时间")


def build_incremental(config, state, session: Session, now: datetime) -> CollectionJob:
    dataset = session.get(Dataset, config.dataset_id)
    if dataset is None:
        raise HTTPException(404, "数据集不存在")
    policy = dataset.storage_policy or {}
    parameters = {}
    if policy.get("logical_partition_field"):
        end = as_utc(now).astimezone(SHANGHAI).date() - timedelta(days=config.end_date_offset_days)
        parameters["end_date"] = end.isoformat()
    elif config.end_date_offset_days:
        raise HTTPException(422, "快照数据集不支持采集截止日期偏移")
    # 日期必须随每次触发计算，不能继承契约里意外固定的历史起止日期。
    binding = next(
        (item for item in dataset.collection_bindings if item["purpose"] == "incremental"),
        None,
    )
    if binding and any(key in binding.get("parameters", {}) for key in ("start_date", "end_date")):
        raise HTTPException(409, "增量绑定包含固定日期参数，无法自动定时；请先检查采集绑定")
    job = build_collection_job(
        CollectionJobCreate(
            dataset_id=config.dataset_id,
            operation="incremental",
            input_method="collector",
            parameters=parameters,
        ),
        state.data_root,
        session,
    )

    for dataset_id in outputs_for(job):
        if not has_completed_initial_collection(session, dataset_id):
            raise HTTPException(409, f"请先完成联合输出数据集的首次采集：{dataset_id}")
    return job


def outputs_for(job: CollectionJob) -> set[str]:
    operation = get_operation(job.collector_key or "", job.collector_operation or "")
    return set(operation.datasets) if operation else {job.dataset_id}


def serialize_schedule(item: CollectionSchedule, session: Session) -> dict:
    result = {column.name: getattr(item, column.name) for column in item.__table__.columns}
    for name in ("created_at", "next_run_at", "last_triggered_at"):
        if result[name] is not None:
            result[name] = as_utc(result[name]).isoformat()
    job = session.get(CollectionJob, item.last_job_id) if item.last_job_id else None
    result["last_job_status"] = job.status if job else None
    result["last_job_error"] = job.error if job else None
    result["timezone"] = "Asia/Shanghai"
    return result


@router.get("")
def list_schedules(session: SessionDep) -> list[dict]:
    return [
        serialize_schedule(item, session)
        for item in session.scalars(
            select(CollectionSchedule).order_by(CollectionSchedule.created_at.desc())
        )
    ]


def save_schedule(payload, state, session, existing=None):
    now = datetime.now(UTC)
    if existing and existing.dataset_id != payload.dataset_id:
        raise HTTPException(422, "定时任务不能更换数据集，请新建")
    job = build_incremental(payload, state, session, now)
    outputs = outputs_for(job)
    for other in session.scalars(select(CollectionSchedule)):
        if existing and other.id == existing.id:
            continue
        if outputs.intersection(other.output_dataset_ids):
            raise HTTPException(409, "该数据集或联合输出已配置定时任务，请修改现有定时任务")
    item = existing or CollectionSchedule(id=str(uuid4()))
    for key, value in payload.model_dump().items():
        setattr(item, key, value)
    item.output_dataset_ids = sorted(outputs)
    item.next_run_at = next_run(payload, now) if payload.enabled else None
    session.add(item)
    session.commit()
    return serialize_schedule(item, session)


@router.post("", status_code=201)
def create_schedule(payload: ScheduleInput, request: Request, session: SessionDep):
    with SCHEDULE_LOCK:
        return save_schedule(payload, request.app.state, session)


@router.put("/{schedule_id}")
def update_schedule(
    schedule_id: str, payload: ScheduleInput, request: Request, session: SessionDep
):
    with SCHEDULE_LOCK:
        item = session.get(CollectionSchedule, schedule_id)
        if item is None:
            raise HTTPException(404, "定时任务不存在")
        return save_schedule(payload, request.app.state, session, item)


class ScheduleToggle(BaseModel):
    enabled: bool


@router.patch("/{schedule_id}")
def toggle_schedule(
    schedule_id: str, payload: ScheduleToggle, request: Request, session: SessionDep
):
    with SCHEDULE_LOCK:
        item = session.get(CollectionSchedule, schedule_id)
        if item is None:
            raise HTTPException(404, "定时任务不存在")
        now = datetime.now(UTC)
        if payload.enabled:
            build_incremental(item, request.app.state, session, now)
        item.enabled = payload.enabled
        item.next_run_at = next_run(item, now) if payload.enabled else None
        session.commit()
        return serialize_schedule(item, session)


@router.delete("/{schedule_id}", status_code=204)
def delete_schedule(schedule_id: str, session: SessionDep):
    with SCHEDULE_LOCK:
        item = session.get(CollectionSchedule, schedule_id)
        if item is None:
            raise HTTPException(404, "定时任务不存在")
        session.delete(item)
        session.commit()
    return Response(status_code=204)


def has_busy_output(session: Session, outputs: set[str]) -> bool:
    jobs = session.scalars(
        select(CollectionJob).where(
            (CollectionJob.status.in_(BUSY))
            | ((CollectionJob.status == "created") & CollectionJob.schedule_id.is_not(None))
        )
    )
    if any(outputs.intersection(outputs_for(job)) for job in jobs):
        return True
    return (
        session.scalar(
            select(MaintenanceJob.id)
            .where(MaintenanceJob.dataset_id.in_(outputs), MaintenanceJob.status.in_(BUSY))
            .limit(1)
        )
        is not None
    )


class CollectionScheduler:
    def __init__(self, state):
        self.state = state
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="collection-scheduler", daemon=True)

    def start(self):
        # 进程在事务提交和线程提交之间退出时，不遗留永远不会执行的 created 记录。
        with self.state.session_factory() as session:
            for job in session.scalars(
                select(CollectionJob).where(
                    CollectionJob.schedule_id.is_not(None), CollectionJob.status == "created"
                )
            ):
                job.status = "failed"
                job.error = "应用重启时定时任务尚未提交执行；下一周期将按当前覆盖继续增量更新"
            session.commit()
        self.thread.start()

    def shutdown(self):
        self.stop_event.set()
        self.thread.join()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                log_event("collection_scheduler_error", level=40, exc_info=True)
            self.stop_event.wait(10)

    def tick(self, now: datetime | None = None):
        now = as_utc(now or datetime.now(UTC))
        with self.state.session_factory() as session:
            ids = list(
                session.scalars(
                    select(CollectionSchedule.id).where(
                        CollectionSchedule.enabled.is_(True), CollectionSchedule.next_run_at <= now
                    )
                )
            )
        for schedule_id in ids:
            if self.stop_event.is_set():
                break
            with SCHEDULE_LOCK, self.state.session_factory() as session:
                item = session.get(CollectionSchedule, schedule_id)
                if (
                    item is None
                    or not item.enabled
                    or item.next_run_at is None
                    or as_utc(item.next_run_at) > now
                ):
                    continue
                due = item.next_run_at
                job = None
                try:
                    candidate = build_incremental(item, self.state, session, now)
                    if has_busy_output(session, outputs_for(candidate)):
                        item.last_status = "skipped"
                        item.last_message = "相关数据集已有排队或执行中的任务，本次跳过"
                    else:
                        candidate.schedule_id = item.id
                        candidate.scheduled_for = due
                        session.add(candidate)
                        job = candidate
                        item.last_job_id = job.id
                        item.last_status = "submitted"
                        item.last_message = None
                except (HTTPException, ValueError) as error:
                    item.last_status = "failed"
                    item.last_message = str(
                        error.detail if isinstance(error, HTTPException) else error
                    )
                item.last_triggered_at = now
                item.next_run_at = next_run(item, now)
                # 触发游标和普通任务在同一事务持久化，重启不会重复提交同一触发。
                session.commit()
                if job:
                    try:
                        enqueue_collection_job(job.id, self.state, session)
                    except Exception as error:
                        session.rollback()
                        job = session.get(CollectionJob, job.id)
                        job.status = "failed"
                        job.error = str(error.detail if isinstance(error, HTTPException) else error)
                        item = session.get(CollectionSchedule, schedule_id)
                        item.last_status = "failed"
                        item.last_message = job.error
                        session.commit()
                log_event(
                    "collection_schedule_triggered",
                    schedule_id=item.id,
                    job_id=job.id if job else None,
                    status=item.last_status,
                )
