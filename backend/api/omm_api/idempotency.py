"""写操作与幂等回执在同一事务落库，重试返回首次响应。"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .errors import IdempotencyKeyReusedError, NotFoundError
from .orm import IdempotencyRecord, ProjectRow
from .serialize import utcnow


def _signature(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def with_idempotency(
    session: Session,
    key: str | None,
    signature_payload: dict[str, Any],
    produce: Callable[[Session], dict[str, Any]],
    *,
    owner: str,
    status_code: int,
) -> tuple[int, dict[str, Any]]:
    # 复用鉴权事务，防止并发请求各拿一条连接再排队申请第二条。
    if not key:
        body = produce(session)
    else:
        # 项目创建尚无项目 ID，用账户隔离。已有运行和导出沿用历史键与签名。
        creating_project = signature_payload["op"] == "create_project"
        if creating_project:
            key = "project:" + _signature([owner, key])
        signature = _signature(signature_payload)
        # 先争用唯一键，再执行业务。并发者等待持有者提交或回滚，
        # 占位记录不会单独提交，业务失败时同一键可以再次尝试。
        insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
        claim = insert(IdempotencyRecord).values(
            key=key, signature=signature, status_code=status_code, response={}, created_at=utcnow()
        ).on_conflict_do_nothing(index_elements=["key"]).returning(IdempotencyRecord.key)
        claimed = session.scalar(claim) is not None
        record = session.get_one(IdempotencyRecord, key)
        if claimed:
            record.response = produce(session)
        else:
            if record.signature != signature:
                raise IdempotencyKeyReusedError()
            # 重放也要检查当前归属，包含旧回执和已删除的项目。
            project_id = record.response.get("id" if creating_project else "project_id")
            if not project_id:
                raise NotFoundError("原请求对应的资源已删除")
            project = session.get(ProjectRow, project_id)
            if project is None or project.owner != owner:
                raise NotFoundError(f"项目不存在：{project_id}")
        status_code, body = record.status_code, record.response
    # 在响应发出前确认持久化，异常由 get_session 统一回滚。
    session.commit()
    return status_code, body
