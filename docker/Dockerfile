# TactOS ISO builder in a container.
# Works on Windows (Docker Desktop / WSL2), macOS and any Linux.
#
#   docker build -t tactos-builder .
#   docker run --rm --privileged -v "$PWD/out:/build/out" tactos-builder
#
# --privileged is required for debootstrap + chroot mounts.
FROM debian:bookworm

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    debootstrap squashfs-tools xorriso isolinux syslinux-common syslinux-utils \
    mtools dosfstools grub-pc-bin grub-efi-amd64-bin grub-common \
    rsync file curl ca-certificates python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY . /build

VOLUME ["/build/out"]

CMD ["bash", "tools/build.sh"]
