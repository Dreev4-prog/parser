from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

from models import AIEarlyWinnerObservation, Listing, RadarSnapshot
from radar import _cleanup_ids_match


@pytest.mark.parametrize(
    "model, field, build, value_type",
    [
        (Listing, Listing.external_id, select, str),
        (RadarSnapshot, RadarSnapshot.external_id, delete, str),
        (AIEarlyWinnerObservation, AIEarlyWinnerObservation.candidate_id, delete, int),
    ],
)
def test_cleanup_binds_a_large_postgres_id_list_as_one_argument(model, field, build, value_type):
    dialect = PGDialect_asyncpg()
    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=dialect))
    ids = [value_type(i) for i in range(36_575)]
    statement = build(model).where(_cleanup_ids_match(session, field, ids))
    compiled = statement.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})

    assert " = ANY (" in str(compiled)
    assert compiled.positiontup is not None
    assert len(compiled.positiontup) == 1
    assert list(compiled.params.values()) == [ids]
    expected_array = f"{field.type.compile(dialect=dialect)}[]"
    assert f"::{expected_array}" in str(compiled)
