"""Account's optional device for new experiment runs. Existing run pins are independent."""

from sqlalchemy import delete, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .errors import ConflictError
from .orm import ExecutorDeviceRow as Device
from .orm import ExperimentDeviceDefaultRow as Default


def default_experiment_device(db: Session, owner: str) -> Default | None:
    return db.scalar(
        select(Default)
        .join(Device, Device.id == Default.device_id)
        .where(
            Default.owner == owner,
            Device.owner == owner,
            Device.token_hash.is_not(None),
        )
        .execution_options(populate_existing=True)
    )


def default_experiment_device_id(db: Session, owner: str) -> str | None:
    default = default_experiment_device(db, owner)
    return default.device_id if default else None


def set_experiment_device_default(
    db: Session, owner: str, device_id: str, *, requires_cuda: bool = False
) -> None:
    # The route holds the paired device row lock. Checking again in the insert
    # also fences revocations on SQLite, where SELECT FOR UPDATE is a plain read.
    target = select(Device.owner, Device.id, literal(requires_cuda)).where(
        Device.id == device_id, Device.owner == owner, Device.token_hash.is_not(None)
    )
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(Default.__table__).from_select(
        ["owner", "device_id", "requires_cuda"], target
    )
    selected = db.scalar(
        statement.on_conflict_do_update(
            index_elements=["owner"],
            set_={
                "device_id": statement.excluded.device_id,
                "requires_cuda": statement.excluded.requires_cuda,
            },
        ).returning(Default.device_id)
    )
    if selected is None:
        raise ConflictError("请先完成设备配对再设为默认实验设备")


def clear_experiment_device_default(db: Session, owner: str, device_id: str) -> None:
    # A delayed clear or revocation of the old device must preserve a newer choice.
    db.execute(delete(Default).where(Default.owner == owner, Default.device_id == device_id))
