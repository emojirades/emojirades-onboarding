# emojirades-onboarding
Emojirades Slack Bot onboarding service, manages the OAuth flow with Slack to obtain workspace secrets.

## Usage
Works over CLI or through AWS Lambda

```bash
# Install for local development
pip install -r requirements-dev.txt
pip install -e .

# Running over CLI (with the required environment variables exported)
emojirades-onboarding --path /initiate
emojirades-onboarding --path /onboard --query-params '{"code": "...", "state": "..."}'

# Running tests
pytest

# Running linters
black --check .
ruff check .
```

Install the git hooks with `pre-commit install` to run the linters automatically.

## Building Lambda
```bash
docker build -t emojirades_onboarding:latest .

# Copy the package out to your system
docker run -v "${PWD}/release:/opt/mount" --rm --entrypoint cp emojirades_onboarding:latest /src/function.zip /opt/mount/onboarding-service-$(date +%Y-%m-%d).zip

# Copy the package into S3 or similar to run
aws s3 cp release/onboarding-service-$(date +%Y-%m-%d).zip s3://bucket/path/to/function.zip
```


## How it works

The service uses Slack's OAuth v2 flow:

- `/initiate` redirects the browser to `https://slack.com/oauth/v2/authorize` with a short-lived `state` value persisted in DynamoDB.
- `/onboard` validates and consumes the state, exchanges the `code` at
  `https://slack.com/api/oauth.v2.access`, writes the workspace auth document to S3,
  allocates a shard, and sends an SQS message so the bot reconfigures.
- On success, `/onboard` redirects to `https://emojirades.io/success.html` with the
  workspace name, where the website shows a confirmation and the next steps in
  Slack. Set `SUCCESS_URL` to override the redirect target.

The Slack app secret in Secrets Manager must contain:

```json
{
  "CLIENT_ID": "...",
  "CLIENT_SECRET": "...",
  "SCOPE": "channels:history,chat:write,groups:history,im:history,im:write,mpim:history,reactions:write,users:read",
  "APP_TOKEN": "xapp-..."
}
```

`APP_TOKEN` is the app-level token with the `connections:write` scope. It is written
into every workspace auth document because the bot requires it for Socket Mode.

DynamoDB is used to persist the OAuth `state` values and per-IP initiate rate limits.
S3 stores the workspace shard markers and per-workspace auth documents. SQS notifies
the game bot when a workspace needs to be configured or reconfigured.

Before using the service, configure the Slack app with the matching redirect URL:

```text
https://onboarding.emojirades.io/onboard
```

## Socket Mode migration

The bot now requires both `bot_access_token` and `app_token` in each workspace auth
document. Replacing a legacy RTM Slack app with a new Slack App also changes the bot
user and bot token, so existing workspaces must be re-onboarded through this OAuth
flow. Re-onboarding overwrites the auth document and enqueues an SQS reconfigure
message for the bot.
