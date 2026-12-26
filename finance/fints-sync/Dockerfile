FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY sync.py /app/
WORKDIR /app

# uid matches the owner ansible gives /data (banks.json holds bank PINs, mode 0600)
USER 10001
CMD ["python", "sync.py"]
