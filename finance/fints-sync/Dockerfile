FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY sync.py /app/
WORKDIR /app

# uid matches the owner ansible gives /data (banks.json holds bank PINs, mode 0600)
USER 10001
CMD ["python", "sync.py"]
