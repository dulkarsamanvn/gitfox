"""Review storage without a configured database fails with a stable code."""

from uuid import uuid4

import pytest

from app.services.review_store import ReviewStore, ReviewStoreError


@pytest.mark.parametrize(
    "action",
    [
        lambda store: store.create("https://github.com/example/project/pull/1"),
        lambda store: store.mark_running(uuid4()),
        lambda store: store.fail(uuid4(), "github_timeout"),
    ],
)
def test_missing_database_is_reported(action) -> None:
    with pytest.raises(ReviewStoreError) as error:
        action(ReviewStore(None))
    assert error.value.code == "database_not_configured"
