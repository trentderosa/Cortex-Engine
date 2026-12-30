# The Linux desktop of Local Cortex, see core/desktop.py. Nothing in here listens on a network.
FROM docker.io/library/debian:trixie-slim
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      xvfb openbox tint2 x11vnc socat procps x11-utils x11-xserver-utils xdotool xclip python3-minimal libpython3-stdlib \
      chromium chromium-sandbox ca-certificates tzdata fonts-liberation fonts-noto-core fonts-noto-color-emoji \
 && useradd --uid 1000 --home-dir /data --no-create-home --shell /bin/sh desktop \
 && mkdir /data
COPY --chmod=755 cortex-start cortex-browser cortex-driver cortex-paste cortex-screen cortex-view /usr/local/bin/
COPY browser_rules.py /usr/local/lib/cortex/
COPY policies.json /etc/chromium/policies/managed/cortex.json
COPY menu.xml /etc/xdg/openbox/menu.xml
COPY tint2rc /etc/xdg/tint2/tint2rc
