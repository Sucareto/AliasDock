# AliasDock manager（hub 也复用本镜像）。sing-box / Xray 仅用于检测代理，版本须与 tools/engines.py 一致
FROM ghcr.io/sagernet/sing-box:v1.14.8 AS singbox
FROM ghcr.io/xtls/xray-core:26.12.22 AS xray

FROM python:3.15-alpine
RUN apk add --no-cache docker-cli docker-cli-buildx docker-cli-compose tar ca-certificates \
 && printf '#!/bin/sh\nexec python -I /app/tools/cli.py "$@"\n' > /usr/local/bin/aliasdock \
 && chmod +x /usr/local/bin/aliasdock
COPY --from=singbox /usr/local/bin/sing-box /usr/local/bin/sing-box
COPY --from=xray /usr/local/bin/xray /usr/local/bin/xray
COPY tools /app/tools
COPY hub /app/hub
COPY manager /app/manager
COPY docker/browser /app/docker/browser
# Windows 上检出可能变成 CRLF，转回 LF
RUN find /app/docker/browser -name '*.sh' -exec sed -i 's/\r$//' {} +
# 由 CI 传入（标签构建为 X.Y.Z，main 为 edge）；本机构建为 dev
ARG VERSION=dev
ARG REVISION=
ENV ALIASDOCK_APP=/app PYTHONUNBUFFERED=1 ALIASDOCK_BUILD_VERSION=$VERSION ALIASDOCK_BUILD_REVISION=$REVISION
# 以 root 运行是有意的：manager 要访问 docker.sock（hub 以 1000:1000 运行）
EXPOSE 8080
CMD ["python", "-I", "/app/manager/server.py"]
