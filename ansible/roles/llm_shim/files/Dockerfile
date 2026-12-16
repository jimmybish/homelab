FROM python:3.12-slim

# OpenAI-compatible translation shim (see shim.py). Dependencies pinned for
# reproducible rebuilds; bump deliberately.
#   fastapi/uvicorn  - ASGI app + server exposing /v1/chat/completions etc.
#   httpx            - async upstream client (0.28+ keeps the stream()/send()
#                      API this code uses; 0.29 is current stable).
#   jsonschema       - Draft 2020-12 validation of extracted JSON replies.
# Versions chosen for python:3.12 compatibility (fastapi >=0.166 drops 3.12
# wheels resolution churn; stay on the last line tested on 3.12-slim).
RUN pip install --no-cache-dir \
    fastapi==0.115.12 \
    uvicorn==0.34.0 \
    httpx==0.28.1 \
    jsonschema==4.24.0

WORKDIR /app

# shim.py is bind-mounted read-only by the compose template (tronbyt_vllm_thinking
# pattern) so code updates need no rebuild; the COPY keeps the image usable
# standalone and makes uvicorn's module resolution trivial.
COPY shim.py /app/shim.py

# SHIM_PORT is supplied by the compose environment; 4000 is the app default.
ENV SHIM_PORT=4000
EXPOSE 4000

CMD ["sh", "-c", "uvicorn shim:app --host 0.0.0.0 --port ${SHIM_PORT}"]
