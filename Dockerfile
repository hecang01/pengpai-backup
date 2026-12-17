# 澎湃备份（小米 HyperOS「智能存储」备份接收端）— Unraid/Docker 移植
# 基础镜像自带 Samba（私有 smbd）、Python3、FUSE3 与 nginx 网关。
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
        samba \
        smbclient \
        fuse3 \
        python3 \
        python3-requests \
        python3-cryptography \
        nginx-light \
        apache2-utils \
        ca-certificates \
        tzdata \
        tini \
        passwd \
        procps \
    && rm -rf /var/lib/apt/lists/*

COPY app/ /opt/pengpai/app/
COPY rootfs/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY rootfs/auto_merge.py /usr/local/bin/auto_merge.py

RUN chmod 0755 \
        /usr/local/bin/entrypoint.sh \
        /usr/local/bin/auto_merge.py \
        /opt/pengpai/app/cmd/* \
        /opt/pengpai/app/install_storage.py \
        /opt/pengpai/app/uninstall_data.py \
        /opt/pengpai/app/guicang-console-amd64

VOLUME ["/data", "/vol1/backup"]
EXPOSE 8867/tcp 49520/udp 5353/udp

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
