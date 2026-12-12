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
Short explaination about slack OAuth process

How we use DynamoDB for the state persistence
How we use SNS for the game bot reconfiguration
