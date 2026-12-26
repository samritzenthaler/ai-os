# Reproducible AI OS image builder toolchain.
#
# The image build itself needs privileged operations (debootstrap, chroot,
# mount), so this image is a *toolchain*: run it as a privileged container with
# the repository bind-mounted at /work.
#
#   docker build -t aios-image-builder image/
#   docker run --rm --privileged -v "$PWD":/work aios-image-builder \
#       --model-id qwen2.5-3b-instruct-q4km --output /work/image/out
#
# Note: plain Dockerfile builds usually lack mount privileges (debootstrap
# fails with "mount: permission denied").  Use the run command above or build
# on a privileged VM / CI runner.  BuildKit's `RUN --security=insecure` is not
# used here to keep the image portable.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8 LANG=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
        debootstrap \
        squashfs-tools \
        xorriso \
        grub-common \
        grub2-common \
        grub-pc-bin \
        grub-efi-amd64-bin \
        mtools \
        dosfstools \
        sbsigntool \
        efitools \
        ovmf \
        qemu-system-x86 \
        qemu-utils \
        python3 \
        python3-minimal \
        ca-certificates \
        curl \
        wget \
        gnupg \
        rsync \
        xz-utils \
        zstd \
        gzip \
        openssl \
        coreutils \
        findutils \
        gawk \
        sed \
        util-linux \
        kmod \
        file \
        git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work

ENTRYPOINT ["/work/image/build.sh"]
