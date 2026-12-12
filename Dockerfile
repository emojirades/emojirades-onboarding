FROM python:3.15

RUN apt-get update \
    && apt-get install -y --no-install-recommends zip \
    && rm -rf /var/lib/apt/lists/*

# Build dependencies into zip
WORKDIR /src/package
COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt --target . && rm requirements.txt
RUN zip --quiet -r9 ../function.zip . \
    -x '*/tests/*'

# Build source into zip, excluding local development artifacts
WORKDIR /src/code
COPY src .
RUN zip --quiet -g -r ../function.zip . \
    -x 'tests/*' '*/__pycache__/*' '*.pyc'

WORKDIR /src
CMD ["bash"]
