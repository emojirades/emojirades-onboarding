#!/usr/bin/env python3

import hashlib
import json
import os
import re
import time
import uuid
from argparse import ArgumentParser
from collections import defaultdict
from contextlib import suppress
from urllib.parse import urlencode

import boto3
import requests
from botocore.exceptions import BotoCoreError, ClientError

# Required env vars
environment = os.environ["ENVIRONMENT"]
secret_name = os.environ["SECRET_NAME"]
state_table = os.environ["STATE_TABLE"]
config_bucket = os.environ["CONFIG_BUCKET"]
queue_prefix = os.environ["QUEUE_PREFIX"]
shard_limit = int(os.environ["SHARD_LIMIT"])
alert_queue_url = os.environ["ALERT_QUEUE_URL"]

# Optional env vars
base_auth_url = os.environ.get("BASE_AUTH_URL", "https://slack.com/oauth/v2/authorize")
base_access_url = os.environ.get(
    "BASE_ACCESS_URL", "https://slack.com/api/oauth.v2.access"
)
state_ttl_delta = int(os.environ.get("STATE_TTL_DELTA", "300"))
rate_limit_attempts = int(os.environ.get("INITIATE_RATE_LIMIT", "5"))
rate_limit_window = int(os.environ.get("INITIATE_RATE_WINDOW", "3600"))
rate_limit_ttl_grace = 60

shards_dir = os.environ.get("SHARDS_DIR", "workspaces/shards")
shards_dir_format = re.compile(rf"{re.escape(shards_dir)}/(?P<shard>[0-9]+)/.+")
shard_queue_format = re.compile(rf"^{re.escape(queue_prefix)}(?P<shard>[0-9]+)$")
slack_request_timeout = int(os.environ.get("SLACK_REQUEST_TIMEOUT", "10"))

auth_file_key = os.environ.get(
    "AUTH_BUCKET_KEY", "workspaces/directory/{workspace_id}/auth.json"
)

success_url = os.environ.get("SUCCESS_URL") or "https://emojirades.io/success.html"


def get_slack_config(slack_secret_name):
    secrets = boto3.client("secretsmanager")
    secret = json.loads(
        secrets.get_secret_value(SecretId=slack_secret_name)["SecretString"]
    )

    required_keys = {"CLIENT_ID", "CLIENT_SECRET", "SCOPE", "APP_TOKEN"}
    missing_keys = required_keys - secret.keys()

    if missing_keys:
        raise RuntimeError(
            "Onboarding Slack secret is missing required key(s): "
            + ", ".join(sorted(missing_keys))
        )

    return {
        "client_id": secret["CLIENT_ID"],
        "client_secret": secret["CLIENT_SECRET"],
        "scope": secret["SCOPE"],
        "app_token": secret["APP_TOKEN"],
    }


def build_response(status_code=200, headers=None, body=None):
    response = {
        "isBase64Encoded": False,
        "statusCode": status_code,
    }

    if headers is not None:
        response["headers"] = headers

    if body is not None:
        response["body"] = body

    return response


def build_redirect_response(url, headers=None):
    response_headers = {
        "Location": url,
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }

    if headers:
        response_headers.update(headers)

    return build_response(
        status_code=302,
        headers=response_headers,
    )


def build_message_response(message, **kwargs):
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["Content-Type"] = "application/json"
    headers.setdefault("Cache-Control", "no-store")

    return build_response(
        body=json.dumps({"message": message}),
        headers=headers,
        **kwargs,
    )


def consume_state(dynamo, state_key, epoch_seconds):
    """
    Atomically remove the state key, returning False if it is missing or expired.
    """
    try:
        dynamo.delete_item(
            TableName=state_table,
            Key={
                "StateKey": {"S": state_key},
            },
            ConditionExpression="attribute_exists(#ttl) AND #ttl >= :now",
            ExpressionAttributeNames={"#ttl": "StateTTL"},
            ExpressionAttributeValues={":now": {"N": str(int(epoch_seconds))}},
            ReturnValues="NONE",
            ReturnConsumedCapacity="NONE",
            ReturnItemCollectionMetrics="NONE",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False

        raise

    return True


def consume_rate_limit(dynamo, source_ip, epoch_seconds):
    """
    Atomically count an /initiate attempt for the client IP.

    Returns (remaining, retry_after). retry_after is None when allowed.
    """
    if not source_ip:
        return None, None

    now = int(epoch_seconds)
    window_start = now // rate_limit_window * rate_limit_window
    window_end = window_start + rate_limit_window
    ip_hash = hashlib.sha256(source_ip.encode("utf-8")).hexdigest()
    rate_key = f"rate#{ip_hash}#{window_start}"

    try:
        response = dynamo.update_item(
            TableName=state_table,
            Key={"StateKey": {"S": rate_key}},
            UpdateExpression="ADD Attempts :one SET StateTTL = :ttl",
            ConditionExpression="attribute_not_exists(Attempts) OR Attempts < :limit",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":limit": {"N": str(rate_limit_attempts)},
                ":ttl": {"N": str(window_end + rate_limit_ttl_grace)},
            },
            ReturnValues="UPDATED_NEW",
            ReturnConsumedCapacity="NONE",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return 0, max(1, window_end - now)

        raise

    attempts = int(response["Attributes"]["Attempts"]["N"])

    return max(0, rate_limit_attempts - attempts), None


def send_alert(sqs, message):
    with suppress(BotoCoreError, ClientError):
        sqs.send_message(
            QueueUrl=alert_queue_url,
            MessageBody=json.dumps({"message": message}),
        )


def list_shard_ids(sqs):
    shard_ids = []
    request = {"QueueNamePrefix": queue_prefix}

    while True:
        response = sqs.list_queues(**request)

        for queue_url in response.get("QueueUrls", []):
            queue_name = queue_url.rsplit("/", 1)[-1]
            match = shard_queue_format.match(queue_name)

            if match:
                shard_ids.append(int(match.group("shard")))

        next_token = response.get("NextToken")

        if next_token is None:
            break

        request["NextToken"] = next_token

    return sorted(shard_ids)


def count_workspace_shards(s3, workspace_id):
    paginator = s3.get_paginator("list_objects_v2")
    response_iterator = paginator.paginate(
        Bucket=config_bucket,
        Prefix=f"{shards_dir}/",
    )

    shard_counter = defaultdict(int)
    existing_markers = []
    workspace_key_suffix = f"/{workspace_id}.json"

    for response in response_iterator:
        for content in response.get("Contents", []):
            result = shards_dir_format.match(content["Key"])

            if not result:
                continue

            shard = int(result.group("shard"))
            shard_counter[shard] += 1

            if content["Key"].endswith(workspace_key_suffix):
                existing_markers.append((content["Key"], shard))

    # A workspace being re-onboarded shouldn't count against shard capacity.
    for _, shard in existing_markers:
        shard_counter[shard] -= 1

    return shard_counter, existing_markers


def allocate_shard(sqs, s3, workspace_id):
    shard_ids = list_shard_ids(sqs)
    shard_counter, existing_markers = count_workspace_shards(s3, workspace_id)

    for shard in shard_ids:
        if shard_counter[shard] < shard_limit:
            return shard, existing_markers

    return None, existing_markers


def initiate(epoch_seconds, source_ip=None):
    """
    Creates a redirect response including a persisted state key.
    The state key is used to validate the callback is from us and not someone else.
    """
    dynamo = boto3.client("dynamodb")

    try:
        remaining, retry_after = consume_rate_limit(dynamo, source_ip, epoch_seconds)
    except BotoCoreError, ClientError:
        return build_message_response(
            "Onboarding is temporarily unavailable, please try again later",
            status_code=503,
        )

    if retry_after is not None:
        return build_message_response(
            "Too many onboarding attempts, please try again later",
            status_code=429,
            headers={
                "Retry-After": str(retry_after),
                "X-RateLimit-Limit": str(rate_limit_attempts),
                "X-RateLimit-Remaining": "0",
            },
        )

    state_key = str(uuid.uuid4())
    state_ttl = str(int(epoch_seconds) + state_ttl_delta)

    dynamo.put_item(
        TableName=state_table,
        Item={
            "StateKey": {"S": state_key},
            "StateTTL": {"N": state_ttl},
        },
        ReturnValues="NONE",
        ReturnConsumedCapacity="NONE",
        ReturnItemCollectionMetrics="NONE",
    )

    slack_config = get_slack_config(secret_name)

    response_headers = None

    if remaining is not None:
        response_headers = {
            "X-RateLimit-Limit": str(rate_limit_attempts),
            "X-RateLimit-Remaining": str(remaining),
        }

    return build_redirect_response(
        "{base_auth_url}?client_id={client_id}&scope={scope}&state={state_key}".format(
            base_auth_url=base_auth_url,
            state_key=state_key,
            **slack_config,
        ),
        headers=response_headers,
    )


def onboard(code, state_key, epoch_seconds):
    """
    Callback from Slack API containing the code to swap for Slack API tokens
    """
    dynamo = boto3.client("dynamodb")
    sqs = boto3.client("sqs")
    s3 = boto3.client("s3")

    # Consume the state key atomically so callbacks can't be replayed.
    try:
        state_consumed = consume_state(dynamo, state_key, epoch_seconds)
    except BotoCoreError, ClientError:
        return build_message_response(
            "Onboarding is temporarily unavailable, please try again later",
            status_code=503,
        )

    if not state_consumed:
        return build_message_response(
            "Onboarding flow has timed out, please authenticate again",
            status_code=400,
        )

    slack_config = get_slack_config(secret_name)

    # Use code to retrieve auth creds
    try:
        response = requests.post(
            base_access_url,
            data={
                "client_id": slack_config["client_id"],
                "client_secret": slack_config["client_secret"],
                "code": code,
            },
            timeout=slack_request_timeout,
        )
    except requests.RequestException:
        return build_message_response(
            "Unable to contact Slack, please try again later",
            status_code=503,
        )

    if response.status_code != requests.codes.ok:
        return build_message_response(
            "Unable to verify Slack credentials, please try again later",
            status_code=502,
        )

    try:
        output = response.json()
    except ValueError:
        return build_message_response("Slack response wasn't valid", status_code=502)

    if not isinstance(output, dict) or not output.get("ok"):
        return build_message_response(
            "Provided Slack credentials are invalid", status_code=400
        )

    team = output.get("team")
    if isinstance(team, dict):
        workspace_id = team.get("id")
        team_name = team.get("name")
    else:
        # Backwards compatibility with the legacy oauth.access response.
        workspace_id = output.get("team_id")
        team_name = output.get("team_name")

    if not workspace_id or not team_name:
        return build_message_response("Slack response wasn't valid", status_code=502)

    legacy_bot = output.get("bot")
    if isinstance(legacy_bot, dict):
        bot_user_id = legacy_bot.get("bot_user_id")
        bot_access_token = legacy_bot.get("bot_access_token")
    else:
        bot_user_id = output.get("bot_user_id")
        bot_access_token = output.get("access_token")

    access_token = output.get("access_token")

    if not access_token or not bot_user_id or not bot_access_token:
        return build_message_response(
            "Slack response missing the bot scope", status_code=502
        )

    auth_document = {
        "access_token": access_token,
        "bot_user_id": bot_user_id,
        "bot_access_token": bot_access_token,
        "app_token": slack_config["app_token"],
    }

    try:
        allocated_shard, existing_markers = allocate_shard(sqs, s3, workspace_id)
    except BotoCoreError, ClientError:
        return build_message_response(
            "Onboarding is temporarily unavailable, please try again later",
            status_code=503,
        )

    if allocated_shard is None:
        send_alert(sqs, "Shards are currently oversubscribed")

        return build_message_response(
            "Emojirades is currently oversubscribed, please try again later, sorry!",
            status_code=503,
        )

    workspace_auth_file_key = auth_file_key.format(workspace_id=workspace_id)
    workspace_key = f"{shards_dir}/{allocated_shard}/{workspace_id}.json"

    # Persist auth tokens before registering the workspace so the workspace
    # marker never points at a missing auth document.
    try:
        s3.put_object(
            Body=json.dumps(auth_document),
            Bucket=config_bucket,
            ContentType="application/json",
            Key=workspace_auth_file_key,
        )
    except BotoCoreError, ClientError:
        return build_message_response(
            "Please contact support letting them know "
            f"'{team_name}' failed to write auth.",
            status_code=500,
        )

    workspace_config = {
        "workspace_id": workspace_id,
        "auth_uri": f"s3://{config_bucket}/{workspace_auth_file_key}",
    }

    try:
        s3.put_object(
            Body=json.dumps(workspace_config),
            Bucket=config_bucket,
            ContentType="application/json",
            Key=workspace_key,
        )
    except BotoCoreError, ClientError:
        # Don't leave an orphaned auth document for a brand new workspace.
        if not existing_markers:
            with suppress(BotoCoreError, ClientError):
                s3.delete_object(Bucket=config_bucket, Key=workspace_auth_file_key)

        return build_message_response(
            "Please contact support letting them know "
            f"'{team_name}' failed to write workspace.",
            status_code=500,
        )

    # Remove markers left over from a previous shard allocation.
    stale_keys = [key for key, _ in existing_markers if key != workspace_key]

    if stale_keys:
        try:
            delete_result = s3.delete_objects(
                Bucket=config_bucket,
                Delete={
                    "Objects": [{"Key": key} for key in stale_keys],
                    "Quiet": True,
                },
            )
        except BotoCoreError, ClientError:
            return build_message_response(
                "Please contact support letting them know "
                f"'{team_name}' failed to update workspace.",
                status_code=500,
            )

        if delete_result.get("Errors"):
            return build_message_response(
                "Please contact support letting them know "
                f"'{team_name}' failed to update workspace.",
                status_code=500,
            )

    # Submit SQS event for game bot(s) to reconfigure
    try:
        queue = sqs.get_queue_url(QueueName=f"{queue_prefix}{allocated_shard}")
        sqs.send_message(
            QueueUrl=queue["QueueUrl"],
            MessageBody=json.dumps({"workspace_id": workspace_id}),
        )
    except BotoCoreError, ClientError:
        return build_message_response(
            "Please contact support letting them know "
            f"'{team_name}' failed to reconfigure.",
            status_code=500,
        )

    # Let the user know they're good to go
    separator = "&" if "?" in success_url else "?"

    return build_redirect_response(
        f"{success_url}{separator}{urlencode({'team': team_name})}"
    )


def lambda_handler(event, context):
    http = event["requestContext"]["http"]
    path = http["path"]
    epoch_seconds = event["requestContext"]["timeEpoch"] / 1000

    if path == "/initiate":
        return initiate(epoch_seconds=epoch_seconds, source_ip=http.get("sourceIp"))
    elif path == "/onboard":
        parameters = event.get("queryStringParameters")

        if not parameters:
            return build_message_response(
                "Missing code or state parameters", status_code=400
            )

        code = parameters.get("code")
        state = parameters.get("state")

        if not code or not state:
            return build_message_response(
                "Missing code or state parameters", status_code=400
            )

        return onboard(code, state, epoch_seconds)
    else:
        return build_redirect_response("https://emojirades.io")


def cli_handler():
    parser = ArgumentParser()
    parser.add_argument(
        "-p",
        "--path",
        choices=("/initiate", "/onboard"),
        required=True,
        help="URL Path that would have been called",
    )
    parser.add_argument(
        "-t",
        "--epoch-milliseconds",
        type=int,
        default=int(time.time() * 1000),
        help="Timestamp in epoch milliseconds",
    )
    parser.add_argument(
        "-q",
        "--query-params",
        help="JSON dict of query string params to pass into the /onboard path",
    )
    parser.add_argument(
        "--source-ip",
        default="127.0.0.1",
        help="Source IP to use for /initiate rate limiting",
    )
    args = parser.parse_args()

    event = {
        "requestContext": {
            "http": {
                "path": args.path,
                "sourceIp": args.source_ip,
            },
            "timeEpoch": args.epoch_milliseconds,
        },
    }

    if args.query_params:
        event["queryStringParameters"] = json.loads(args.query_params)

    response = lambda_handler(event, {})
    print(json.dumps(response))
    return response


def main():
    cli_handler()


if __name__ == "__main__":
    main()
