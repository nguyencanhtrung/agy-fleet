FROM ubuntu:24.04

ARG UID=1000
ARG GID=1000

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    build-essential \
    ca-certificates \
    curl \
    git \
    jq \
    make \
    openssh-client \
    ripgrep \
    unzip \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://mise.run | MISE_INSTALL_PATH=/usr/local/bin/mise sh

RUN set -eux; \
    existing_group="$(getent group "${GID}" | cut -d: -f1 || true)"; \
    if [ -n "${existing_group}" ]; then \
        if [ "${existing_group}" != "dev" ]; then \
            groupmod -n dev "${existing_group}"; \
        fi; \
    else \
        groupadd -g "${GID}" dev; \
    fi; \
    existing_user="$(getent passwd "${UID}" | cut -d: -f1 || true)"; \
    if [ -n "${existing_user}" ]; then \
        if [ "${existing_user}" != "dev" ]; then \
            usermod -l dev -d /home/dev -m "${existing_user}"; \
        fi; \
        usermod -g "${GID}" dev; \
    else \
        useradd -m -u "${UID}" -g "${GID}" -s /bin/bash dev; \
    fi; \
    mkdir -p /home/dev/.gemini/antigravity-cli /home/dev/.local/share/mise /work; \
    chown -R "${UID}:${GID}" /home/dev /work

ENV GIT_OPTIONAL_LOCKS=0
ENV PATH="/home/dev/.local/share/mise/shims:/usr/local/bin:/usr/bin:/bin"

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY llmyard /usr/local/bin/llmyard
RUN chmod 755 /usr/local/bin/entrypoint.sh /usr/local/bin/llmyard

USER dev
WORKDIR /home/dev
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["sleep", "infinity"]
