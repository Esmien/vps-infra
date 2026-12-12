FROM ghcr.io/open-webui/open-terminal@sha256:b3d522abeb4cf62a4cdbdc63575bb8631205b361bcfab9052131b1f951f7ba19
USER root
RUN set -eu; \
    curl -fsSL --retry 3 -o /tmp/ipatool.tar.gz https://github.com/majd/ipatool/releases/download/v2.8.1/ipatool-2.8.1-linux-amd64.tar.gz; \
    echo 'c5a7d35d98a0ac41fbb9d21c19437c3e6006c6e32556f484d09ed26872f9c283  /tmp/ipatool.tar.gz' | sha256sum -c -; \
    tar -xzf /tmp/ipatool.tar.gz -C /tmp bin/ipatool-2.8.1-linux-amd64; \
    install -m 0755 /tmp/bin/ipatool-2.8.1-linux-amd64 /usr/local/bin/ipatool; \
    rm -rf /tmp/ipatool.tar.gz /tmp/bin
USER user
