FROM python:3.12-slim
WORKDIR /srv
COPY nodo/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY comun/ comun/
COPY nodo/ nodo/
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "nodo.servidor"]
