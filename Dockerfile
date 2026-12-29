FROM python:3.15-alpine

WORKDIR /app

COPY requirements.txt requirements.txt

RUN apk add --update --no-cache --virtual .tmp-build-deps gcc musl-dev libffi-dev \
    && pip install --no-cache-dir -r requirements.txt \
    && apk del .tmp-build-deps

COPY gardena2mqtt.py gardena_client.py ./

RUN adduser -D -H gardena2mqtt
USER gardena2mqtt

ENTRYPOINT ["python", "/app/gardena2mqtt.py"]