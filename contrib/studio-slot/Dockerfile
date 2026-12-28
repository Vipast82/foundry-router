# Studio slot: Roblox Studio (through Vinegar + Wine) on a headless Linux desktop you
# reach in a browser (noVNC). Proof of concept for Proxmox LXC slots on the mini PCs.
#
# Build:  on a slot host, `foundry-slot update` (proxmox/foundry-slot.sh) builds
#         foundry/studio-slot:v<release> from a checkout of that release, with
#         --build-arg FOUNDRY_RELEASE=<release>. By hand:
#         docker build -t foundry/studio-slot:v<release> --build-arg FOUNDRY_RELEASE=<release> contrib/studio-slot
# Run:    proxmox/docker-compose.yml (setup-host.sh); README.md for the local proof of concept

# ---- build Vinegar v1.9.4 from its release tarball (checksum verified) -------------
FROM golang:1.26-trixie AS vinegar
ARG VINEGAR_VERSION=v1.9.4
ARG VINEGAR_SHA256=b71f1868051ec99d05fb0e138b04939e2704f89ecc6f9ad3aa0e031b05bf6568
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl xz-utils make g++ pkg-config libvulkan-dev \
        libglib2.0-dev-bin gettext \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSLo vinegar.tar.xz \
        "https://github.com/vinegarhq/vinegar/releases/download/${VINEGAR_VERSION}/vinegar-${VINEGAR_VERSION}.tar.xz" \
    && echo "${VINEGAR_SHA256}  vinegar.tar.xz" | sha256sum -c - \
    && tar -xJf vinegar.tar.xz --strip-components=1 \
    && make && make DESTDIR=/out install

# ---- runtime: Debian 13 desktop + Vinegar ------------------------------------------
FROM debian:trixie-slim
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 DISPLAY=:1 \
    XDG_RUNTIME_DIR=/tmp/runtime-studio
RUN dpkg --add-architecture i386 && apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl xz-utils unzip procps dbus dbus-x11 \
        tigervnc-standalone-server tigervnc-tools novnc websockify openbox xterm \
        libgtk-4-1 libadwaita-1-0 gir1.2-adw-1 \
        libgl1-mesa-dri libglx-mesa0 libegl1 mesa-vulkan-drivers libvulkan1 vulkan-tools \
        mesa-vulkan-drivers:i386 libgl1-mesa-dri:i386 libvulkan1:i386 \
        libfreetype6 libfontconfig1 fonts-dejavu-core fonts-liberation \
        libx11-6 libxcomposite1 libxcursor1 libxi6 libxrandr2 libxinerama1 libxkbcommon0 \
        libgnutls30 libpulse0 libxkbregistry0 \
        firefox-esr xdg-utils desktop-file-utils shared-mime-info \
        pci.ids x11-xserver-utils \
        wine wine64 \
        git xdotool x11-utils imagemagick libicu76 \
        python3 python3-pil python3-numpy python3-venv ffmpeg \
        libxi6 libxxf86vm1 libxfixes3 libxrender1 libsm6 \
    && rm -rf /var/lib/apt/lists/*
# the lane agent's Python (Distributed Foundry phase b): the Foundry Client runs headless from
# /opt/foundry with these, the versions the workstation runs (requirements.txt for the first
# three). Used only when the slot holds lanes (SLOT_LANES=1, lane-agent.sh).
RUN python3 -m venv /opt/foundry-venv \
    && /opt/foundry-venv/bin/pip install --no-cache-dir -q \
        "fastapi==0.115.6" "uvicorn==0.34.0" "pydantic==2.10.4" "tomli-w==1.2.0" \
        "psutil==7.2.2" "msgpack==1.2.3" \
    && /opt/foundry-venv/bin/python -c "import fastapi, uvicorn, tomli_w, psutil"
# Blender 4.5 LTS, the same release as the build PC (docs/ENVIRONMENT.md: 4.5.12), for AU's
# asset pipeline (tools/blender/*.py run with `blender -b`); checksum from download.blender.org
ARG BLENDER_VERSION=4.5.12
ARG BLENDER_SHA256=95e3a2dfedba3bd32ca54fc355eac6b15a11986954ccb02815a07535d0120a25
RUN cd /tmp && curl -fsSLo blender.tar.xz \
        "https://download.blender.org/release/Blender${BLENDER_VERSION%.*}/blender-${BLENDER_VERSION}-linux-x64.tar.xz" \
    && echo "${BLENDER_SHA256}  blender.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/blender && tar -xJf blender.tar.xz -C /opt/blender --strip-components=1 \
    && ln -sf /opt/blender/blender /usr/local/bin/blender && rm -f blender.tar.xz \
    && blender -b --version | head -1
# PowerShell 7 (AU's tools/gate.ps1, the gate's host half) and rokit (AU's toolchain
# manager: lune, selene, stylua, wally from rokit.toml); digests from the GitHub releases
ARG PWSH_VERSION=7.6.9
ARG PWSH_SHA256=1da6d6d6035d651f20e70ddee7c4c15ac6ab8b9fb40ee92240d91263f28a884b
ARG ROKIT_VERSION=1.2.0
ARG ROKIT_SHA256=951a7f3ec3d2a5e021fd1867d32f69f010ee4c2927f644b759578afc59c65fc0
RUN cd /tmp && curl -fsSLo pwsh.tgz \
        "https://github.com/PowerShell/PowerShell/releases/download/v${PWSH_VERSION}/powershell-${PWSH_VERSION}-linux-x64.tar.gz" \
    && echo "${PWSH_SHA256}  pwsh.tgz" | sha256sum -c - \
    && mkdir -p /opt/microsoft/powershell/7 && tar -xzf pwsh.tgz -C /opt/microsoft/powershell/7 \
    && chmod 755 /opt/microsoft/powershell/7/pwsh && ln -sf /opt/microsoft/powershell/7/pwsh /usr/local/bin/pwsh \
    && curl -fsSLo rokit.zip \
        "https://github.com/rojo-rbx/rokit/releases/download/v${ROKIT_VERSION}/rokit-${ROKIT_VERSION}-linux-x86_64.zip" \
    && echo "${ROKIT_SHA256}  rokit.zip" | sha256sum -c - \
    && unzip -o rokit.zip -d /usr/local/bin && chmod 755 /usr/local/bin/rokit \
    && rm -f pwsh.tgz rokit.zip && pwsh -NoLogo -NoProfile -Command '$PSVersionTable.PSVersion.ToString()'
# Node 22 (Debian's 20 lacks Promise.withResolvers, which robloxstudio-mcp needs),
# checked against nodejs.org's SHASUMS256
ARG NODE_VERSION=22.21.0
RUN cd /tmp && curl -fsSLO "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
    && curl -fsSLO "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt" \
    && grep " node-v${NODE_VERSION}-linux-x64.tar.xz\$" SHASUMS256.txt | sha256sum -c - \
    && tar -xJf "node-v${NODE_VERSION}-linux-x64.tar.xz" -C /usr/local --strip-components=1 \
    && rm -f /tmp/node-* /tmp/SHASUMS256.txt && node -v
# the Studio MCP server (same one the Foundry gate uses) and its own Studio plugin
ARG MCP_VERSION=3.6.0
RUN npm install -g "@chrrxs/robloxstudio-mcp@${MCP_VERSION}" \
    && mkdir -p /opt/studio-slot/plugins \
    && cp "$(npm root -g)/@chrrxs/robloxstudio-mcp/studio-plugin/MCPPlugin.rbxmx" /opt/studio-slot/plugins/
# Both coding clients (docs/DISTRIBUTED_FOUNDRY.md §6, phase a): the lane agent (phase b) runs the
# one a project or lane names, `kilo serve` on 4096 / `opencode serve` on 4097, on 127.0.0.1 only.
# Nothing starts them yet. Pinned to the workstation's versions; the registry's integrity must
# match the pinned value (npm then checks each tarball, the platform package included, against it).
# Bump both lines together with the workstation's install.
ARG KILO_VERSION=7.8.40
ARG KILO_INTEGRITY=sha512-7Q2tfZfJoqrW2VcN7SdRTEO76z/n1qJYEtJKP5s4jH66YX5/ovp5e2v72JTgPBk0Hk0hyAVI8PAWrV+gMfgOVQ==
ARG OPENCODE_VERSION=2.5.1
ARG OPENCODE_INTEGRITY=sha512-vUWsKoDm+5NhctiJazpIweiMuGL0qRq/i5L7Q+/JZfYK0GOv1TFG63FlkSfbd2/gnM8F9CennMkUQ/aDo8XaMw==
RUN test "$(npm view "@kilocode/cli@${KILO_VERSION}" dist.integrity)" = "${KILO_INTEGRITY}" \
    && test "$(npm view "@opencode/cli@${OPENCODE_VERSION}" dist.integrity)" = "${OPENCODE_INTEGRITY}" \
    && npm install -g "@kilocode/cli@${KILO_VERSION}" "@opencode/cli@${OPENCODE_VERSION}" \
    && kilo --version && opencode --version
COPY --from=vinegar /out/ /
# Studio sign-in: the roblox-studio-auth link from the browser opens Vinegar
RUN update-desktop-database /usr/share/applications \
    && update-mime-database /usr/share/mime >/dev/null 2>&1 || true
# Rojo 7.7.1 + its matching Studio plugin. 7.6.1 can't read AU's newer .rbxm models
# ("MeshPart.Tags should be SharedString"). 7.7.x can miss new files / project-file edits
# while serving (rojo-rbx/rojo#1300): restart `rojo serve` after adding files.
ARG ROJO_VERSION=7.7.1
RUN curl -fsSLo /tmp/rojo.zip \
        "https://github.com/rojo-rbx/rojo/releases/download/v${ROJO_VERSION}/rojo-${ROJO_VERSION}-linux-x86_64.zip" \
    && unzip -o /tmp/rojo.zip -d /usr/local/bin && chmod 755 /usr/local/bin/rojo \
    && rm /tmp/rojo.zip && rojo --version \
    && curl -fsSLo /opt/studio-slot/plugins/Rojo.rbxm \
        "https://github.com/rojo-rbx/rojo/releases/download/v${ROJO_VERSION}/Rojo.rbxm"
RUN useradd -m -s /bin/bash studio && mkdir -p /tmp/runtime-studio \
    && chown studio:studio /tmp/runtime-studio && chmod 700 /tmp/runtime-studio
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY mcp-smoke.js studio-plugin-settings.js /opt/studio-slot/
COPY vinegar-config.toml /etc/studio-slot/vinegar-config.toml
COPY studio-auth-handler.sh /usr/local/bin/studio-auth-handler
COPY studio-mcp-official.sh /usr/local/bin/studio-mcp-official
COPY studio-reopen.sh /usr/local/bin/studio-reopen
COPY slot-checkout.sh /usr/local/bin/slot-checkout
COPY rojo-seed.sh /usr/local/bin/rojo-seed
# the lane agent (Distributed Foundry phase b): started by entrypoint.sh only with SLOT_LANES=1
COPY lane-agent.sh /usr/local/bin/lane-agent
# pulls this slot's secrets + settings from the router (Setup → Secrets) into /run/secrets
COPY slot-secrets.py /usr/local/bin/slot-secrets
COPY studio-auth.desktop /usr/share/applications/studio-auth.desktop
COPY openbox-studio.xml /etc/studio-slot/openbox-studio.xml
# http://<slot>:6080/ opens the desktop connected and scaled (vnc.html?autoconnect=1&resize=scale)
RUN rm -f /usr/share/novnc/index.html
COPY novnc-index.html /usr/share/novnc/index.html
RUN chmod 755 /usr/local/bin/entrypoint.sh /usr/local/bin/studio-auth-handler \
        /usr/local/bin/studio-mcp-official /usr/local/bin/studio-reopen /usr/local/bin/slot-checkout \
        /usr/local/bin/rojo-seed /usr/local/bin/slot-secrets /usr/local/bin/lane-agent \
    && update-desktop-database /usr/share/applications \
    && sed -i '/<\/applications>/e cat /etc/studio-slot/openbox-studio.xml' /etc/xdg/openbox/rc.xml \
    && grep -q 'title="Place1 - Roblox Studio"' /etc/xdg/openbox/rc.xml
USER studio
# the browser sign-in hand-back: our handler stops a running Studio first (the hand-off
# between two Studio copies hangs under Wine), then starts Studio with the code
RUN xdg-mime default studio-auth.desktop x-scheme-handler/roblox-studio-auth \
    && xdg-mime default org.vinegarhq.Vinegar.desktop x-scheme-handler/roblox-studio
WORKDIR /home/studio
# noVNC (browser desktop). Publish it on localhost, or on the LAN with a VNC password
# (proxmox/docker-compose.yml, SLOT_NOVNC_BIND).
EXPOSE 6080
# The Foundry release this image was built from (v0.181.300). The coordinator's slot upkeep reads
# it from the running container (foundry_coordinator/slotkeep.py) and the router's Fleet tab shows
# it as "image v<release>". Declared last, so a new release whose image files did not change
# rebuilds only this layer.
ARG FOUNDRY_RELEASE=dev
LABEL org.foundry.release="${FOUNDRY_RELEASE}"
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
