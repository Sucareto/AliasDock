# AliasDock 浏览器镜像：linuxserver/chromium（网页远程桌面 + 持久化 /config）+ fingerprint-chromium（按种子生成独立指纹）
ARG FPC_VERSION=150.0.7871.186
ARG FPC_SHA256=48eff860053efd9ad498d51370f0a1f59f983df39c02a72ad2a8682cdead4055

FROM debian:trixie-slim AS fetch
ARG FPC_VERSION
ARG FPC_SHA256
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
 && curl -fL -o /fpc.tar.xz \
    "https://github.com/adryfish/fingerprint-chromium/releases/download/${FPC_VERSION}/ungoogled-chromium-${FPC_VERSION}-1-x86_64_linux.tar.xz" \
 && echo "${FPC_SHA256}  /fpc.tar.xz" | sha256sum -c - \
 && mkdir /fpc && tar -xJf /fpc.tar.xz -C /fpc --strip-components=1

# 固定基础镜像版本：下面用 sed 修改了它的启动脚本，升级后需实测
FROM lscr.io/linuxserver/chromium:05819f55-ls66
# 浏览器窗口被关掉后自动重新打开
ENV RESTART_APP=true
COPY --from=fetch /fpc /opt/fpc
COPY prelaunch.sh /usr/local/bin/aliasdock-prelaunch
# 让镜像自带的启动脚本改用 fingerprint-chromium；进程名检测同步修改，避免误删运行中的 profile 锁
RUN sed -i -e 's#^BIN=.*#BIN=/opt/fpc/chrome#' \
           -e 's#pgrep chromium#pgrep -f /opt/fpc/chrome#' \
           -e 's#^\${BIN} \\$#/usr/local/bin/aliasdock-prelaunch\n${BIN} \\#' /usr/bin/wrapped-chromium \
 && chmod 755 /usr/local/bin/aliasdock-prelaunch \
 && grep -q '^/usr/local/bin/aliasdock-prelaunch' /usr/bin/wrapped-chromium \
 && grep -q '/opt/fpc/chrome' /usr/bin/wrapped-chromium \
 && mkdir -p /etc/chromium/policies/managed
