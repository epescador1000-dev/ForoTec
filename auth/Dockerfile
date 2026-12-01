FROM python:3.12-slim
WORKDIR /srv
COPY auth/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY comun/ comun/
COPY app/__init__.py app/__init__.py
COPY app/cliente_datos.py app/cliente_datos.py
COPY auth/ auth/
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "auth.servidor"]
