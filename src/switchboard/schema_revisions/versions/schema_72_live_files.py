"""Live runs: schema 72 (DESIGN.md §65).

Revision schema_72, after schema_71. A command's output can be streamed into a room while it runs:

- ``files.live``: the file is the log of a run, which the page shows as it arrives. 0 for every file there.
- ``file_grants.kind``'s CHECK gains ``stream``: the one-time link that carries the run's output. No row is
  touched.

On SQLite the column is one ``ALTER TABLE ... ADD COLUMN`` with its CHECK. The CHECK is changed by editing
the schema text, the same way schema 67 changed ``participants``: the list is replaced in ``file_grants``'
text alone and checked afterwards (otherwise the revision fails and rolls back), and the schema cookie is
moved. Both steps are skipped where they are already done, as on Postgres. A table copy is not needed, so
every row, index and foreign key stays. On Postgres the baseline creates the tables from today's
``schema.METADATA``, which already has both changes. A database made by an older baseline gets the column
(``IF NOT EXISTS``), and its CHECK is replaced only if it lacks ``stream``.
``set_version`` runs last: it moves the version an older switchboard checks, so that release refuses this
database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard import db
from switchboard.schema_revisions import set_version

revision = "schema_72"
down_revision = "schema_71"
branch_labels = None
depends_on = None

OLD = "'upload','download')"
NEW = "'upload','download','stream')"

SQLITE_COLUMN = "ALTER TABLE files ADD COLUMN live INTEGER NOT NULL DEFAULT 0 CHECK(live IN (0, 1))"
POSTGRES_COLUMN = (
    "ALTER TABLE files ADD COLUMN IF NOT EXISTS live BIGINT NOT NULL DEFAULT 0 CHECK (live IN (0, 1))"
)


def _sqlite(bind: object) -> None:
    run = bind.exec_driver_sql  # type: ignore[attr-defined]
    if "live" not in {r[1] for r in run("PRAGMA table_info(files)").all()}:
        run(SQLITE_COLUMN)
    cookie = int(run("PRAGMA schema_version").scalar())
    run("PRAGMA writable_schema=ON")
    try:
        run(
            "UPDATE sqlite_master SET sql=replace(sql, ?, ?) WHERE type='table' AND name='file_grants'",
            (OLD, NEW),
        )
        text = run("SELECT sql FROM sqlite_master WHERE type='table' AND name='file_grants'").scalar()
        if not isinstance(text, str) or NEW not in text:
            raise db.SchemaError("schema edit of file_grants did not add the stream kind")
        run(f"PRAGMA schema_version={cookie + 1}")
    finally:
        run("PRAGMA writable_schema=RESET")


def _postgres(bind: object) -> None:
    run = bind.exec_driver_sql  # type: ignore[attr-defined]
    run(POSTGRES_COLUMN)
    rows = run(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = 'file_grants'::regclass AND contype = 'c'"
    ).all()
    kind = [(name, text) for name, text in rows if "kind" in text]
    if len(kind) != 1:
        raise db.SchemaError(f"file_grants has {len(kind)} CHECKs on kind, not one")
    name, text = kind[0]
    if "'stream'" not in text:
        run(f'ALTER TABLE file_grants DROP CONSTRAINT "{name}"')
        run(
            f'ALTER TABLE file_grants ADD CONSTRAINT "{name}"'
            " CHECK (kind IN ('upload','download','stream'))"
        )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _sqlite(bind)
    else:
        _postgres(bind)
    set_version(72)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
