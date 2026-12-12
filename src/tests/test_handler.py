import json
import os
import time
import uuid
from unittest.mock import patch

import boto3
import pytest
import requests
from botocore.exceptions import ClientError
from moto import mock_aws

environment = "dev"
region = "ap-southeast-2"
account_id = "123456789012"
shard_count = 1

state_table = f"emo-{environment}-onboarding"
secret_name = f"emo-{environment}-onboarding"
bucket_name = f"emojirades-{environment}"
queue_prefix = f"emo-{environment}-onboarding-service-"
alert_queue = f"emo-{environment}-onboarding-service-alerts"

slack_config = {
    "CLIENT_ID": 123,
    "CLIENT_SECRET": "abc",
    "SCOPE": "bot",
    "APP_TOKEN": "xapp-123",
}

environment_config = {
    "ENVIRONMENT": environment,
    "SECRET_NAME": secret_name,
    "STATE_TABLE": state_table,
    "CONFIG_BUCKET": bucket_name,
    "QUEUE_PREFIX": queue_prefix,
    "SHARD_LIMIT": "5",
    "ALERT_QUEUE_URL": f"https://sqs.{region}.amazonaws.com/{account_id}/{alert_queue}",
    "INITIATE_RATE_LIMIT": "5",
    "INITIATE_RATE_WINDOW": "3600",
    "AWS_DEFAULT_REGION": region,
}


@mock_aws
def setup_environment(state_key=None, state_ttl=None, shards=shard_count):
    os.environ.update(environment_config)

    dynamo = boto3.client("dynamodb")
    dynamo.create_table(
        TableName=state_table,
        AttributeDefinitions=[
            {
                "AttributeName": "StateKey",
                "AttributeType": "S",
            },
        ],
        KeySchema=[
            {
                "AttributeName": "StateKey",
                "KeyType": "HASH",
            },
        ],
        BillingMode="PROVISIONED",
        ProvisionedThroughput={
            "ReadCapacityUnits": 1,
            "WriteCapacityUnits": 1,
        },
        StreamSpecification={
            "StreamEnabled": False,
        },
    )
    dynamo.update_time_to_live(
        TableName=state_table,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": "StateTTL"},
    )

    if state_key is not None and state_ttl is not None:
        dynamo.put_item(
            TableName=state_table,
            Item={
                "StateKey": {"S": state_key},
                "StateTTL": {"N": str(state_ttl)},
            },
        )

    secrets = boto3.client("secretsmanager")
    secrets.create_secret(Name=secret_name, SecretString=json.dumps(slack_config))

    s3 = boto3.client("s3")
    s3.create_bucket(
        Bucket=bucket_name, CreateBucketConfiguration={"LocationConstraint": region}
    )

    sqs = boto3.client("sqs")

    for shard_id in range(shards):
        sqs.create_queue(QueueName=f"{queue_prefix}{shard_id}")

    sqs.create_queue(QueueName=alert_queue)


def put_state(state_key, state_ttl):
    boto3.client("dynamodb").put_item(
        TableName=state_table,
        Item={
            "StateKey": {"S": state_key},
            "StateTTL": {"N": str(state_ttl)},
        },
    )


def make_slack_response(data):
    class FakeSlackResponse:
        status_code = requests.codes.ok

        @staticmethod
        def json():
            return data

    return FakeSlackResponse()


def build_slack_data(workspace_id="ABC123", team_name="Team ABC123"):
    return {
        "ok": True,
        "access_token": f"xoxb-{workspace_id}",
        "token_type": "bot",
        "scope": "channels:history,chat:write,groups:history,im:history,im:write,"
        "mpim:history,reactions:write,users:read",
        "bot_user_id": f"B{workspace_id}",
        "app_id": "A123",
        "team": {
            "id": workspace_id,
            "name": team_name,
        },
    }


def list_keys(s3, prefix=""):
    response = s3.list_objects_v2(Bucket=bucket_name, Prefix=prefix)
    return [item["Key"] for item in response.get("Contents", [])]


def list_shard_keys(s3):
    return list_keys(s3, prefix="workspaces/shards/")


def fail_s3_put_on(monkeypatch, key_prefix):
    real_client = boto3.client

    def fake_client(service_name, *args, **kwargs):
        client = real_client(service_name, *args, **kwargs)

        if service_name == "s3":
            original_put_object = client.put_object

            def put_object(**kwargs):
                if kwargs["Key"].startswith(key_prefix):
                    raise ClientError(
                        {"Error": {"Code": "InternalError", "Message": "boom"}},
                        "PutObject",
                    )

                return original_put_object(**kwargs)

            client.put_object = put_object

        return client

    monkeypatch.setattr("handler.boto3.client", fake_client)


@mock_aws
def test_initiate():
    setup_environment()

    epoch_seconds = int(time.time())

    import handler

    # Create a state item
    response = handler.initiate(epoch_seconds)

    # Get the state item from persistence
    dynamo = boto3.client("dynamodb")
    items = dynamo.scan(TableName=state_table).get("Items", [])
    assert len(items) == 1

    state = items[0]
    state_key = state["StateKey"]["S"]

    # Assert the handler response is valid
    assert not response["isBase64Encoded"]
    assert response["statusCode"] == 302
    assert (
        response["headers"]["Location"]
        == f"https://slack.com/oauth/v2/authorize?client_id={slack_config['CLIENT_ID']}&scope={slack_config['SCOPE']}&state={state_key}"
    )
    assert response["headers"]["Referrer-Policy"] == "no-referrer"
    assert response["headers"]["Cache-Control"] == "no-store"


@mock_aws
def test_initiate_missing_app_token():
    setup_environment()

    secrets = boto3.client("secretsmanager")
    secret = slack_config.copy()
    secret.pop("APP_TOKEN")
    secrets.put_secret_value(SecretId=secret_name, SecretString=json.dumps(secret))

    import handler

    with pytest.raises(RuntimeError, match="APP_TOKEN"):
        handler.initiate(int(time.time()))


@mock_aws
def test_initiate_rate_limit():
    setup_environment()

    import handler

    epoch_seconds = (int(time.time()) // 3600) * 3600 + 60
    source_ip = "203.0.113.10"
    event = {
        "requestContext": {
            "http": {"path": "/initiate", "sourceIp": source_ip},
            "timeEpoch": epoch_seconds * 1000,
        },
    }

    for attempt in range(1, 6):
        response = handler.lambda_handler(event, {})
        assert response["statusCode"] == 302
        assert response["headers"]["X-RateLimit-Limit"] == "5"
        assert response["headers"]["X-RateLimit-Remaining"] == str(5 - attempt)

    blocked = handler.lambda_handler(event, {})

    assert blocked["statusCode"] == 429
    assert blocked["headers"]["Retry-After"] == "3540"
    assert blocked["headers"]["X-RateLimit-Limit"] == "5"
    assert blocked["headers"]["X-RateLimit-Remaining"] == "0"
    assert blocked["headers"]["Cache-Control"] == "no-store"

    items = boto3.client("dynamodb").scan(TableName=state_table).get("Items", [])
    state_items = [i for i in items if not i["StateKey"]["S"].startswith("rate#")]
    rate_items = [i for i in items if i["StateKey"]["S"].startswith("rate#")]

    assert len(state_items) == 5
    assert len(rate_items) == 1
    assert rate_items[0]["Attempts"]["N"] == "5"

    event["requestContext"]["http"]["sourceIp"] = "203.0.113.11"

    other_ip = handler.lambda_handler(event, {})

    assert other_ip["statusCode"] == 302


@mock_aws
def test_onboard():
    state_key = str(uuid.uuid4())
    epoch_seconds = int(time.time())
    state_ttl = str(epoch_seconds + 60)

    allocated_shard = 0

    setup_environment(state_key=state_key, state_ttl=state_ttl)

    code = "abc123"

    slack_data = build_slack_data()

    class FakeSlackResponse:
        status_code = requests.codes.ok

        @staticmethod
        def json():
            return slack_data

    import handler

    with patch("handler.requests.post") as patched:
        patched.return_value = FakeSlackResponse()

        # Kick off the onboard 30 seconds later (within the 60 second TTL)
        response = handler.onboard(code, state_key, epoch_seconds + 30)

    patched.assert_called_once()
    assert patched.call_args.args[0] == "https://slack.com/api/oauth.v2.access"

    # Validate the response
    assert not response["isBase64Encoded"]
    assert response["statusCode"] == 200
    assert response["headers"]["Content-Type"] == "application/json"
    assert response["headers"]["Cache-Control"] == "no-store"
    assert json.loads(response["body"]) == {
        "message": (
            f"Successfully onboarded '{slack_data['team']['name']}' to Emojirades, "
            "please review the onboarding documentation."
        )
    }

    # Validate team was allocated to the correct shard
    s3 = boto3.client("s3")
    response = s3.get_object(
        Bucket=bucket_name,
        Key=f"workspaces/shards/{allocated_shard}/{slack_data['team']['id']}.json",
    )
    body = json.load(response["Body"])

    assert body["workspace_id"] == slack_data["team"]["id"]
    assert (
        body["auth_uri"]
        == f"s3://{bucket_name}/workspaces/directory/{slack_data['team']['id']}/auth.json"
    )

    # Validate the auth.json file was created
    response = s3.get_object(
        Bucket=bucket_name,
        Key=f"workspaces/directory/{slack_data['team']['id']}/auth.json",
    )
    body = json.load(response["Body"])

    assert body["access_token"] == slack_data["access_token"]
    assert body["bot_user_id"] == slack_data["bot_user_id"]
    assert body["bot_access_token"] == slack_data["access_token"]
    assert body["app_token"] == slack_config["APP_TOKEN"]

    # Validate the SQS message
    sqs = boto3.client("sqs")

    response = sqs.get_queue_url(
        QueueName=f"{environment_config['QUEUE_PREFIX']}{allocated_shard}"
    )

    response = sqs.receive_message(QueueUrl=response["QueueUrl"], MaxNumberOfMessages=1)

    messages = response.get("Messages", [])

    assert len(messages) == 1
    message = messages[0]

    body = json.loads(message["Body"])
    assert body["workspace_id"] == slack_data["team"]["id"]


@mock_aws
def test_cli_handler(monkeypatch, capsys):
    setup_environment()

    import handler

    monkeypatch.setattr("sys.argv", ["emojirades-onboarding", "--path", "/onboard"])

    response = handler.cli_handler()

    assert response["statusCode"] == 400
    assert json.loads(capsys.readouterr().out) == response


@mock_aws
def test_onboard_expired_state():
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds - 1)

    import handler

    with patch("handler.requests.post") as patched:
        response = handler.onboard("abc123", state_key, epoch_seconds)

    assert response["statusCode"] == 400
    patched.assert_not_called()


@mock_aws
def test_onboard_replay():
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60)

    import handler

    slack_data = build_slack_data()

    with patch(
        "handler.requests.post", return_value=make_slack_response(slack_data)
    ) as patched:
        first = handler.onboard("abc123", state_key, epoch_seconds)
        second = handler.onboard("abc123", state_key, epoch_seconds)

    assert first["statusCode"] == 200
    assert second["statusCode"] == 400
    assert patched.call_count == 1

    items = boto3.client("dynamodb").scan(TableName=state_table).get("Items", [])
    assert items == []


@mock_aws
def test_onboard_allocates_empty_shard(monkeypatch):
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60, shards=2)

    import handler

    monkeypatch.setattr(handler, "shard_limit", 1)

    s3 = boto3.client("s3")
    s3.put_object(
        Bucket=bucket_name,
        Key="workspaces/shards/0/existing.json",
        Body=json.dumps({"workspace_id": "existing"}),
    )

    slack_data = build_slack_data(workspace_id="NEW123", team_name="New Team")

    with patch("handler.requests.post", return_value=make_slack_response(slack_data)):
        response = handler.onboard("abc123", state_key, epoch_seconds)

    assert response["statusCode"] == 200

    keys = list_shard_keys(s3)
    assert "workspaces/shards/0/NEW123.json" not in keys
    assert "workspaces/shards/1/NEW123.json" in keys


@mock_aws
def test_onboard_reonboard_removes_stale_shard():
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60, shards=2)

    import handler

    slack_data = build_slack_data(workspace_id="REON123", team_name="Reon Team")

    with patch("handler.requests.post", return_value=make_slack_response(slack_data)):
        first = handler.onboard("code1", state_key, epoch_seconds)

    assert first["statusCode"] == 200

    s3 = boto3.client("s3")
    s3.put_object(
        Bucket=bucket_name,
        Key="workspaces/shards/1/REON123.json",
        Body=json.dumps({"workspace_id": "REON123"}),
    )

    state_key_2 = str(uuid.uuid4())
    put_state(state_key_2, epoch_seconds + 60)

    with patch("handler.requests.post", return_value=make_slack_response(slack_data)):
        second = handler.onboard("code2", state_key_2, epoch_seconds)

    assert second["statusCode"] == 200

    keys = list_shard_keys(s3)
    assert keys.count("workspaces/shards/0/REON123.json") == 1
    assert "workspaces/shards/1/REON123.json" not in keys


@mock_aws
def test_onboard_slack_timeout():
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60)

    import handler

    with patch("handler.requests.post", side_effect=requests.Timeout):
        response = handler.onboard("abc123", state_key, epoch_seconds)

    assert response["statusCode"] == 503
    assert response["headers"]["Cache-Control"] == "no-store"


@mock_aws
def test_onboard_auth_write_failure(monkeypatch):
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60)

    import handler

    fail_s3_put_on(monkeypatch, "workspaces/directory/")

    with patch(
        "handler.requests.post", return_value=make_slack_response(build_slack_data())
    ):
        response = handler.onboard("abc123", state_key, epoch_seconds)

    assert response["statusCode"] == 500
    assert "failed to write auth" in json.loads(response["body"])["message"]

    s3 = boto3.client("s3")
    assert list_keys(s3) == []


@mock_aws
def test_onboard_workspace_write_failure_cleans_auth(monkeypatch):
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60)

    import handler

    fail_s3_put_on(monkeypatch, "workspaces/shards/")

    with patch(
        "handler.requests.post", return_value=make_slack_response(build_slack_data())
    ):
        response = handler.onboard("abc123", state_key, epoch_seconds)

    assert response["statusCode"] == 500
    assert "failed to write workspace" in json.loads(response["body"])["message"]

    s3 = boto3.client("s3")
    assert list_keys(s3) == []


@mock_aws
def test_onboard_oversubscribed(monkeypatch):
    epoch_seconds = int(time.time())
    state_key = str(uuid.uuid4())

    setup_environment(state_key=state_key, state_ttl=epoch_seconds + 60)

    import handler

    monkeypatch.setattr(handler, "shard_limit", 0)

    with patch(
        "handler.requests.post", return_value=make_slack_response(build_slack_data())
    ):
        response = handler.onboard("abc123", state_key, epoch_seconds)

    assert response["statusCode"] == 503

    sqs = boto3.client("sqs")
    alert_url = sqs.get_queue_url(QueueName=alert_queue)["QueueUrl"]
    messages = sqs.receive_message(QueueUrl=alert_url, MaxNumberOfMessages=1).get(
        "Messages", []
    )

    assert len(messages) == 1
    assert json.loads(messages[0]["Body"]) == {
        "message": "Shards are currently oversubscribed"
    }


@mock_aws
def test_lambda_handler_missing_params():
    setup_environment()

    import handler

    event = {"requestContext": {"http": {"path": "/onboard"}, "timeEpoch": 0}}

    response = handler.lambda_handler(event, {})
    assert response["statusCode"] == 400

    event["queryStringParameters"] = {"code": "abc123"}
    response = handler.lambda_handler(event, {})
    assert response["statusCode"] == 400
