FROM python:3.12-slim
WORKDIR /srv
COPY monitor/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY comun/ comun/
COPY monitor/ monitor/
ENV PYTHONUNBUFFERED=1
EXPOSE 5000
CMD ["python", "-m", "monitor.servidor"]
