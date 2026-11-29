"""Publishing: upload order, manifest, pointer, retention and failure cleanup."""

from pathlib import Path

import pytest

from tests.conftest import Built
from tpm_analytics.silver.build import BuildStats
from tpm_analytics.silver.manifest import BuildFile, BuildManifest, Pointer, manifest_key, pointer_key
from tpm_analytics.silver.publish import build_ids, publish, retain
from tpm_analytics.silver.storage import LocalObjectStore, ObjectStore


def stats_for(rows: int = 6, *, verified: bool = True) -> BuildStats:
    return BuildStats(
        source="/data/prices/**/*.parquet",
        source_files=("prices/a.parquet",),
        target="/tmp/silver",
        rows_in=rows,
        rows_out=rows,
        duplicates_removed=0,
        quarantined_rows=0,
        partitions=2,
        duration_seconds=1.5,
        verified=verified,
    )


def publish_one(store: LocalObjectStore, built: Built, build_id: str, *, keep: int = 2) -> str:
    result = publish(
        store,
        build_id=build_id,
        local_dir=built.target,
        stats=built.stats,
        source=built.stats.source,
        source_files=("prices/a.parquet", "prices/b.parquet"),
        prefix="silver",
        transform_version="test",
        duckdb_version="2.0.0",
        keep=keep,
    )
    return result.manifest.build_id


def test_publish_writes_files_manifest_and_pointer(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    build_id = "20260101T000000Z-abcdef01"
    publish_one(store, built, build_id)

    keys = store.list_keys("silver/builds/")
    parquet_keys = [key for key in keys if key.endswith(".parquet")]
    assert len(parquet_keys) == built.stats.partitions
    assert all(key.startswith(f"silver/builds/{build_id}/departure_year=") for key in parquet_keys)
    assert manifest_key("silver", build_id) in keys

    manifest = BuildManifest.from_json(store.get_bytes(manifest_key("silver", build_id)))
    assert manifest.build_id == build_id
    assert manifest.rows_in == built.stats.rows_in
    assert manifest.duplicates_removed == 0
    assert manifest.partitions == built.stats.partitions
    assert manifest.source_files == ("prices/a.parquet", "prices/b.parquet")
    assert len(manifest.sql_sha256) == 64
    assert len(manifest.stations_sha256) == 64
    assert manifest.total_bytes == sum(file.bytes for file in manifest.files)
    assert all(store.size(file.key) == file.bytes for file in manifest.files)

    pointer = Pointer.from_json(store.get_bytes(pointer_key("silver")))
    assert pointer.build_id == build_id
    assert pointer.manifest == manifest_key("silver", build_id)


def test_manifest_records_quarantined_rows(build, tmp_path: Path) -> None:
    from dataclasses import replace

    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    publish_one(
        store,
        Built(stats=replace(built.stats, rows_in=8, rows_out=6, quarantined_rows=2), target=built.target),
        "20260101T000000Z-abcdef01",
    )

    manifest = BuildManifest.from_json(store.get_bytes(manifest_key("silver", "20260101T000000Z-abcdef01")))
    assert manifest.manifest_version == 3
    assert manifest.quarantined_rows == 2


def test_quarantine_growth_is_recorded(build, tmp_path: Path) -> None:
    from dataclasses import replace

    built = build()
    store = LocalObjectStore(tmp_path / "bucket")

    def publish_with(build_id: str, quarantined: int):
        return publish(
            store,
            build_id=build_id,
            local_dir=built.target,
            stats=replace(built.stats, quarantined_rows=quarantined),
            source=built.stats.source,
            source_files=(),
            prefix="silver",
            transform_version="test",
            duckdb_version="2.0.0",
        )

    first = publish_with("20260101T000000Z-aaaaaaaa", 0)
    second = publish_with("20260102T000000Z-bbbbbbbb", 2)

    assert not any("quarantined rows grew" in warning for warning in first.warnings)
    assert any("quarantined rows grew 0 -> 2" in warning for warning in second.warnings)
    manifest = BuildManifest.from_json(store.get_bytes(manifest_key("silver", "20260102T000000Z-bbbbbbbb")))
    assert any("quarantined rows grew 0 -> 2" in warning for warning in manifest.warnings)


def test_pointer_only_moves_after_the_build_is_readable(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    publish_one(store, built, "20260101T000000Z-aaaaaaaa")
    before = store.get_bytes(pointer_key("silver"))

    class BrokenStore(LocalObjectStore):
        def size(self, key: str) -> int:
            raise FileNotFoundError(key)

    with pytest.raises(FileNotFoundError):
        publish_one(BrokenStore(store._root), built, "20260102T000000Z-bbbbbbbb")

    assert store.get_bytes(pointer_key("silver")) == before
    assert build_ids(store, "silver") == ["20260101T000000Z-aaaaaaaa"]


def test_malformed_pointer_still_blocks_a_backwards_publish(build, tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "bucket")
    built = build()
    publish_one(store, Built(stats=stats_for(rows=100), target=built.target), "20260102T000000Z-bbbbbbbb")
    store.put_bytes(b"{not json", pointer_key("silver"))

    with pytest.raises(ValueError, match="already newer"):
        publish_one(store, Built(stats=stats_for(rows=100), target=built.target), "20260101T000000Z-aaaaaaaa")


def test_malformed_pointer_still_blocks_a_corpus_shrink(build, tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "bucket")
    built = build()
    publish_one(store, Built(stats=stats_for(rows=100), target=built.target), "20260102T000000Z-bbbbbbbb")
    store.put_bytes(b"{not json", pointer_key("silver"))

    with pytest.raises(ValueError, match="corpus shrank"):
        publish_one(store, Built(stats=stats_for(rows=50), target=built.target), "20260103T000000Z-cccccccc")


def test_failed_upload_removes_the_half_written_build(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")

    class FailingStore(LocalObjectStore):
        calls = 0

        def put_file(self, local_path: Path, key: str) -> int:
            FailingStore.calls += 1
            if FailingStore.calls == 2:
                raise OSError("network went away")
            return super().put_file(local_path, key)

    with pytest.raises(OSError, match="network went away"):
        publish_one(FailingStore(store._root), built, "20260103T000000Z-cccccccc")

    assert build_ids(store, "silver") == []


def test_a_pointer_write_that_errors_does_not_delete_the_build(build, tmp_path: Path) -> None:
    """The PUT may have landed; deleting the build would leave a dangling pointer."""
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")

    class AmbiguousStore(LocalObjectStore):
        def put_bytes(self, data: bytes, key: str, *, content_type: str = "application/octet-stream") -> None:
            super().put_bytes(data, key, content_type=content_type)
            if key.endswith("_latest.json"):
                raise TimeoutError("connection reset after the PUT")

    with pytest.raises(TimeoutError):
        publish_one(AmbiguousStore(store._root), built, "20260104T000000Z-dddddddd")

    pointer = Pointer.from_json(store.get_bytes(pointer_key("silver")))
    assert pointer.build_id == "20260104T000000Z-dddddddd"
    assert build_ids(store, "silver") == ["20260104T000000Z-dddddddd"]
    assert manifest_key("silver", "20260104T000000Z-dddddddd") in store.list_keys("silver/builds/")


def test_retention_keeps_the_newest_builds_and_the_pointer(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    for build_id in (
        "20260101T000000Z-aaaaaaaa",
        "20260102T000000Z-bbbbbbbb",
        "20260103T000000Z-cccccccc",
    ):
        publish_one(store, built, build_id)

    assert build_ids(store, "silver") == ["20260103T000000Z-cccccccc", "20260102T000000Z-bbbbbbbb"]
    pointer = Pointer.from_json(store.get_bytes(pointer_key("silver")))
    assert pointer.build_id in build_ids(store, "silver")


def test_retention_never_deletes_the_pointed_at_build(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    ids = [f"2026010{index}T000000Z-{index:08x}" for index in range(1, 5)]
    for build_id in ids:
        publish_one(store, built, build_id, keep=4)

    # A reader pinned to the oldest build must keep working: point at it, then retain.
    store.put_bytes(
        Pointer(build_id=ids[0], manifest=manifest_key("silver", ids[0]), updated_at="2026-01-01T00:00:00Z").to_json(),
        pointer_key("silver"),
    )
    deleted = retain(store, prefix="silver", keep=2)

    assert ids[0] in build_ids(store, "silver")
    assert deleted == (ids[1],)


def test_foreign_or_incomplete_prefixes_are_not_builds(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    # A stray id with a manifest that names no files, and an id that does not match the format.
    store.put_bytes(
        BuildManifest(
            manifest_version=1,
            build_id="zzz",
            created_at="2026-01-01T00:00:00Z",
            source="x",
            source_files=(),
            bucket="b",
            prefix="silver",
            rows_in=0,
            rows_out=0,
            duplicates_removed=0,
            partitions=0,
            duration_seconds=0.0,
            transform_version="t",
            duckdb_version="2.0.0",
            sql_sha256="0" * 64,
            stations_sha256="0" * 64,
            constants_sha256="0" * 64,
            warnings=(),
            files=(),
        ).to_json(),
        "silver/builds/zzz/_manifest.json",
    )
    publish_one(store, built, "20260101T000000Z-aaaaaaaa")
    publish_one(store, built, "20260102T000000Z-bbbbbbbb")
    publish_one(store, built, "20260103T000000Z-cccccccc")

    assert build_ids(store, "silver") == ["20260103T000000Z-cccccccc", "20260102T000000Z-bbbbbbbb"]


def test_abandoned_prefixes_do_not_count_as_builds(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    store.put_bytes(b"partial", "silver/builds/20260109T000000Z-ffffffff/data_0.parquet")
    publish_one(store, built, "20260101T000000Z-aaaaaaaa")
    publish_one(store, built, "20260102T000000Z-bbbbbbbb")
    publish_one(store, built, "20260103T000000Z-cccccccc")

    assert build_ids(store, "silver") == ["20260103T000000Z-cccccccc", "20260102T000000Z-bbbbbbbb"]


def test_publish_refuses_an_existing_build_prefix(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    build_id = "20260101T000000Z-aaaaaaaa"
    publish_one(store, built, build_id)
    with pytest.raises(ValueError, match="already exists"):
        publish_one(store, built, build_id)


def test_publish_refuses_an_unverified_build(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    with pytest.raises(ValueError, match="quality gate"):
        publish(
            store,
            build_id="20260101T000000Z-aaaaaaaa",
            local_dir=built.target,
            stats=stats_for(verified=False),
            source="s3://bucket/prices/**/*.parquet",
            source_files=(),
            prefix="silver",
            transform_version="test",
            duckdb_version="2.0.0",
        )


def test_publish_refuses_an_invalid_build_id(build, tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "bucket")
    with pytest.raises(ValueError, match="invalid build id"):
        publish(
            store,
            build_id="../escape",
            local_dir=build().target,
            stats=stats_for(),
            source="s3://bucket/prices/**/*.parquet",
            source_files=(),
            prefix="silver",
            transform_version="test",
            duckdb_version="2.0.0",
        )


def test_prefix_is_normalised(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    publish(
        store,
        build_id="20260101T000000Z-aaaaaaaa",
        local_dir=built.target,
        stats=built.stats,
        source="s3://bucket/prices/**/*.parquet",
        source_files=(),
        prefix="/silver/",
        transform_version="test",
        duckdb_version="2.0.0",
    )
    assert build_ids(store, "silver") == ["20260101T000000Z-aaaaaaaa"]


def test_retain_is_idempotent(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    publish_one(store, built, "20260101T000000Z-aaaaaaaa")
    assert retain(store, prefix="silver", keep=2) == ()


def test_publish_rejects_an_empty_directory(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "bucket")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="no parquet files"):
        publish(
            store,
            build_id="20260101T000000Z-aaaaaaaa",
            local_dir=empty,
            stats=stats_for(),
            source="s3://bucket/prices/**/*.parquet",
            source_files=(),
            prefix="silver",
            transform_version="test",
            duckdb_version="2.0.0",
        )


def test_local_store_cannot_escape_its_root(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "bucket")
    with pytest.raises(ValueError, match="escapes"):
        store.put_bytes(b"x", "../../etc/passwd")


def test_store_protocol_can_be_satisfied_by_the_local_store(tmp_path: Path) -> None:
    store: ObjectStore = LocalObjectStore(tmp_path / "bucket")
    store.put_bytes(b"hello", "a/b.txt")
    assert store.size("a/b.txt") == 5
    assert store.get_bytes("a/b.txt") == b"hello"
    assert store.list_keys("a/") == ["a/b.txt"]
    store.delete(["a/b.txt"])
    assert store.list_keys("a/") == []


def test_warnings_from_the_caller_are_preserved(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    result = publish(
        store,
        build_id="20260101T000000Z-aaaaaaaa",
        local_dir=built.target,
        stats=built.stats,
        source="s3://bucket/prices/**/*.parquet",
        source_files=(),
        prefix="silver",
        transform_version="test",
        duckdb_version="2.0.0",
        warnings=("bronze changed during the build",),
    )
    assert "bronze changed during the build" in result.warnings


def test_a_newer_build_during_upload_blocks_the_pointer(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    newer = "20260102T000000Z-bbbbbbbb"
    pointer_written = {"done": False}

    class RacingStore(LocalObjectStore):
        def put_file(self, local_path: Path, key: str) -> int:
            size = super().put_file(local_path, key)
            if not pointer_written["done"]:
                super().put_bytes(
                    BuildManifest(
                        manifest_version=2,
                        build_id=newer,
                        created_at="2026-01-02T00:00:00Z",
                        source="s3://bucket/prices/**/*.parquet",
                        source_files=(),
                        bucket="local",
                        prefix="silver",
                        rows_in=1,
                        rows_out=1,
                        duplicates_removed=0,
                        partitions=1,
                        duration_seconds=0.0,
                        transform_version="t",
                        duckdb_version="2.0.0",
                        sql_sha256="0" * 64,
                        stations_sha256="0" * 64,
                        constants_sha256="0" * 64,
                        warnings=(),
                        files=(BuildFile(key=f"silver/builds/{newer}/data.parquet", bytes=1),),
                    ).to_json(),
                    manifest_key("silver", newer),
                )
                super().put_bytes(
                    Pointer(
                        build_id=newer, manifest=manifest_key("silver", newer), updated_at="2026-01-02T00:00:00Z"
                    ).to_json(),
                    pointer_key("silver"),
                )
                pointer_written["done"] = True
            return size

    with pytest.raises(ValueError, match="newer build"):
        publish(
            RacingStore(store._root),
            build_id="20260101T000000Z-aaaaaaaa",
            local_dir=built.target,
            stats=built.stats,
            source="s3://bucket/prices/**/*.parquet",
            source_files=(),
            prefix="silver",
            transform_version="test",
            duckdb_version="2.0.0",
        )

    pointer = Pointer.from_json(store.get_bytes(pointer_key("silver")))
    assert pointer.build_id == newer
    # Our build was deleted; the newer one is a valid build.
    assert build_ids(store, "silver") == [newer]


def test_old_manifestless_prefixes_are_reclaimed(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    old = "20200101T000000Z-deadbeef"
    store.put_bytes(b"partial", f"silver/builds/{old}/data_0.parquet")
    publish_one(store, built, "20260101T000000Z-aaaaaaaa")
    publish_one(store, built, "20260102T000000Z-bbbbbbbb")

    assert store.list_keys(f"silver/builds/{old}/") == []
    assert build_ids(store, "silver") == ["20260102T000000Z-bbbbbbbb", "20260101T000000Z-aaaaaaaa"]


def test_fresh_manifestless_prefix_is_left_alone(build, tmp_path: Path) -> None:
    """An upload in flight is younger than the grace period and must survive retention."""
    from tpm_analytics.silver.manifest import build_id_for, utc_now

    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    in_flight = build_id_for(utc_now())
    store.put_bytes(b"partial", f"silver/builds/{in_flight}/data_0.parquet")
    publish_one(store, built, "20260101T000000Z-aaaaaaaa")

    assert store.list_keys(f"silver/builds/{in_flight}/") != []


def test_malformed_pointer_is_ignored(build, tmp_path: Path) -> None:
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    store.put_bytes(
        b'{"build_id": "zzz", "manifest": "x", "updated_at": "y"}',
        pointer_key("silver"),
    )

    publish_one(store, built, "20260101T000000Z-aaaaaaaa")

    pointer = Pointer.from_json(store.get_bytes(pointer_key("silver")))
    assert pointer.build_id == "20260101T000000Z-aaaaaaaa"


def test_corpus_shrink_is_refused(build, tmp_path: Path) -> None:
    from dataclasses import replace

    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    publish(
        store,
        build_id="20260101T000000Z-aaaaaaaa",
        local_dir=built.target,
        stats=replace(built.stats, rows_in=200, rows_out=200),
        source="s3://bucket/prices/**/*.parquet",
        source_files=(),
        prefix="silver",
        transform_version="test",
        duckdb_version="2.0.0",
    )
    with pytest.raises(ValueError, match="corpus shrank"):
        publish(
            store,
            build_id="20260102T000000Z-bbbbbbbb",
            local_dir=built.target,
            stats=replace(built.stats, rows_in=100, rows_out=100),
            source="s3://bucket/prices/**/*.parquet",
            source_files=(),
            prefix="silver",
            transform_version="test",
            duckdb_version="2.0.0",
        )


def test_complete_builds_are_kept_for_a_day(build, tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime

    from tpm_analytics.silver import publish as publish_module

    fixed = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(publish_module, "utc_now", lambda: fixed)
    built = build()
    store = LocalObjectStore(tmp_path / "bucket")
    for build_id in (
        "20261113T120000Z-dddddddd",  # two days old
        "20261115T095959Z-cccccccc",  # two hours and a second old
        "20261115T100000Z-bbbbbbbb",  # two hours old
        "20261115T120000Z-aaaaaaaa",  # now
    ):
        publish_one(store, built, build_id)

    # The two-day-old build is past the age window and outside keep=2.
    assert "20261113T120000Z-dddddddd" not in build_ids(store, "silver")
    # The two-hour-old build is outside keep=2 but younger than a day: a reader may still be on it.
    assert "20261115T095959Z-cccccccc" in build_ids(store, "silver")
