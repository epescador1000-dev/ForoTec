FROM nginx:1.27-alpine
# El certificado no va dentro de la imagen: al arrancar, 15-dominio.envsh usa el de gateway/tls/
# o genera uno autofirmado (para eso hace falta openssl).
RUN apk add --no-cache openssl
COPY gateway/15-dominio.envsh /docker-entrypoint.d/15-dominio.envsh
RUN chmod +x /docker-entrypoint.d/15-dominio.envsh
# La plantilla se llena al arrancar; solo se reemplazan DOMINIO, PUERTO_HTTPS y SUFIJO_PUERTO.
COPY gateway/nginx.conf.template /etc/nginx/templates/nginx.conf.template
# Este no es plantilla, se copia tal cual.
COPY gateway/proxy-apps.conf /etc/nginx/proxy-apps.conf
ENV NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx \
    NGINX_ENVSUBST_FILTER="^(DOMINIO|PUERTO_HTTPS|SUFIJO_PUERTO)$"
COPY gateway/413.html /usr/share/nginx/html/413.html
EXPOSE 80 443
