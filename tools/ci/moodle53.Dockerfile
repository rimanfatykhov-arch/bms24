FROM php:8.3.38-cli-bookworm@sha256:ce9d5d5e168cd2cc8348ae9d784e075bfe2a106f1755f0bb91064a22dd98db0a

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      locales unzip libicu-dev libpng-dev libjpeg62-turbo-dev libfreetype6-dev libxml2-dev libzip-dev \
    && echo 'en_AU.UTF-8 UTF-8' >> /etc/locale.gen && locale-gen \
    && docker-php-ext-configure gd --with-jpeg --with-freetype \
    && docker-php-ext-install -j2 gd intl mysqli soap zip exif bcmath \
    && printf '%s\n' 'max_input_vars=5000' 'memory_limit=1024M' 'date.timezone=UTC' \
      > "$PHP_INI_DIR/conf.d/moodle.ini"
ENV LANG=en_AU.UTF-8
WORKDIR /work/moodle
