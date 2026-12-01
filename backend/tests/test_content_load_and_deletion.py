"""Rehearsal of 'load content; test deletion' against moto (no AWS account, no Docker)."""

import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from app import dynamo_load, seed  # noqa: E402
from app.recordings import S3RecordingStore  # noqa: E402

REGION = "ca-central-1"
BUCKET = "learner-audio"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.delenv("DYNAMODB_ENDPOINT_URL", raising=False)
    with moto.mock_aws():
        yield


def test_load_all_datasets_is_insert_only_and_keeps_reviewer_fixes(aws):
    table = dynamo_load.create_table(boto3.resource("dynamodb", region_name=REGION))
    first = dynamo_load.load(seed.DEFAULT_DATASETS, table)
    assert first.written == 150 and first.skipped == 0

    second = dynamo_load.load(seed.DEFAULT_DATASETS, table)
    assert second.written == 0 and second.skipped == 150

    entry = next(i for i in table.scan()["Items"] if i["pk"].startswith("ENTRY#"))
    key = {"pk": entry["pk"], "sk": "META"}
    table.update_item(
        Key=key,
        UpdateExpression="SET english_text=:v",
        ExpressionAttributeValues={":v": "REVIEWER FIX"},
    )
    dynamo_load.load(seed.DEFAULT_DATASETS, table)
    assert table.get_item(Key=key)["Item"]["english_text"] == "REVIEWER FIX"


def test_s3_delete_removes_every_version_and_marker_only_for_that_key(aws):
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    for body in (b"v1", b"v2", b"v3"):
        s3.put_object(Bucket=BUCKET, Key="S007/rec1.webm", Body=body)
    s3.put_object(Bucket=BUCKET, Key="S007/rec1.webm.keep", Body=b"neighbour")
    s3.put_object(Bucket=BUCKET, Key="S008/rec1.webm", Body=b"other speaker")
    s3.delete_object(Bucket=BUCKET, Key="S007/rec1.webm")  # adds a delete marker

    store = S3RecordingStore(BUCKET, s3)
    store.delete("S007/rec1.webm")
    store.delete("S007/rec1.webm")  # safe to repeat

    listing = s3.list_object_versions(Bucket=BUCKET)
    assert not listing.get("DeleteMarkers")
    assert sorted(v["Key"] for v in listing["Versions"]) == [
        "S007/rec1.webm.keep",
        "S008/rec1.webm",
    ]
