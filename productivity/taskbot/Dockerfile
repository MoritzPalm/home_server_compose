FROM python:3.13-slim

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY taskbot.py /app/
WORKDIR /app

# uid matches the owner ansible gives /data (sent-mail examples, mode 0700)
USER 10001
CMD ["python", "taskbot.py"]
