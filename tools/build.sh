#!/bin/bash
# ============================================================================
# Flow — ISO builder.
#
# Usage (on any Debian/Ubuntu machine, root required):
#     sudo ./build.sh            # full build -> ../Flow-2.0-beta-amd64.iso
#     sudo ./build.sh --deps     # install host dependencies first (Debian)
#
# Requirements: debootstrap, squashfs-tools, xorriso, isolinux, syslinux,
#               mtools, dosfstools, grub-pc-bin, grub-efi-amd64-bin
# ============================================================================
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${OUT_DIR:-$PROJECT_DIR/out}"
WORK_DIR="${WORK_DIR:-$PROJECT_DIR/work}"
ISO_NAME="${ISO_NAME:-Flow-2.0-beta-amd64.iso}"
VOLUME_LABEL="FLOW"
SUITE="trixie"                       # Debian 13
MIRROR="https://deb.debian.org/debian"
ARCH="amd64"

if [ "${1:-}" = "--deps" ]; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y \
    debootstrap squashfs-tools xorriso isolinux syslinux-common syslinux-utils \
    mtools dosfstools grub-pc-bin grub-efi-amd64-bin curl rsync file
  exit 0
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Запустите от root: sudo $0" >&2
  exit 1
fi

mkdir -p "$OUT_DIR" "$WORK_DIR"
CHROOT="$WORK_DIR/chroot"
ISODIR="$WORK_DIR/isodir"

echo "=== [1/6] debootstrap $SUITE/$ARCH -> $CHROOT ==="
if [ ! -x "$CHROOT/bin/bash" ]; then
  rm -rf "$CHROOT"
  debootstrap --arch="$ARCH" --variant=minbase --components=main,contrib,non-free,non-free-firmware \
    --include=apt,ca-certificates,gnupg,dbus,dbus-x11,systemd-sysv,sudo "$SUITE" "$CHROOT" "$MIRROR"
fi

echo "=== [2/6] mounts & resolv.conf ==="
for fs in proc sys dev dev/pts; do
  mkdir -p "$CHROOT/$fs"
  mountpoint -q "$CHROOT/$fs" || mount --bind "/$fs" "$CHROOT/$fs"
done
# NOTE: keep the original exit status — a failing umount here once made a
# successful ISO build report failure (set -e punished the whole trap).
cleanup_mounts() {
  umount -Rl "$CHROOT/dev/pts" 2>/dev/null || true
  umount -Rl "$CHROOT/dev"     2>/dev/null || true
  umount -Rl "$CHROOT/sys"     2>/dev/null || true
  umount -Rl "$CHROOT/proc"    2>/dev/null || true
  return 0
}
trap cleanup_mounts EXIT
rm -f "$CHROOT/etc/resolv.conf"
cp /etc/resolv.conf "$CHROOT/etc/resolv.conf"

echo "=== [3/6] in-chroot configuration ==="
mkdir -p "$CHROOT/builder"
rsync -a --delete --exclude work --exclude out --exclude .git "$PROJECT_DIR/" "$CHROOT/builder/"
chroot "$CHROOT" /bin/bash /builder/config/setup.sh

echo "=== [4/6] squashfs ==="
# проверка, что ключевые компоненты действительно в системе
# Boot-critical tools: without these the installer claims success and the
# machine never boots (this is exactly what happened in build-9, where
# grub2-common was missing from the package list).
for f in usr/bin/Xorg usr/bin/openbox opt/tactos/tools/server.py \
         opt/tactos/shell/web/index.html usr/local/bin/tactos-launch \
         usr/local/bin/tactos-session usr/local/bin/tactos-greeter \
         usr/local/bin/tactos-install usr/sbin/grub-install usr/sbin/sgdisk \
         usr/bin/rsync usr/bin/sudo usr/bin/python3 usr/sbin/mkfs.vfat \
         usr/lib/xorg/Xorg.wrap usr/bin/startx; do
  if [ ! -e "$CHROOT/$f" ]; then
    echo "FATAL: в корневой системе отсутствует /$f — сборка прервана" >&2
    exit 1
  fi
done

# Экран входа: без страницы /login система останется без способа войти
for f in opt/tactos/shell/web/login.html opt/tactos/tools/server.py \
         usr/local/bin/tactos-greeter etc/systemd/system/tactos-session.service \
         etc/skel/.bash_profile etc/live/config.conf.d/tactos.conf; do
  if [ ! -e "$CHROOT/$f" ]; then
    echo "FATAL: в корневой системе отсутствует /$f — вход невозможен" >&2
    exit 1
  fi
done

# В образе не должно остаться зашитой учётки: именно она когда-то давала
# вход под чужим именем, а отсутствие записи в /etc/passwd при живом
# /home/<имя> ломало вход с «no such user».
for u in touch user; do
  if grep -q "^$u:" "$CHROOT/etc/passwd"; then
    echo "FATAL: в образе есть предустановленная учётка '$u'" >&2
    exit 1
  fi
done

# Юнит сеанса должен быть ВКЛЮЧЁН, а не просто существовать. Именно на этом
# сломался build-20: файл лежал на месте, ссылки автозапуска не было, и
# система доходила до multi-user с голым экраном.
for unit in tactos-session.service tactos-watchdog.service; do
  if [ ! -L "$CHROOT/etc/systemd/system/multi-user.target.wants/$unit" ]; then
    echo "FATAL: $unit существует, но не включён — сеанс не запустится" >&2
    exit 1
  fi
done

# Сеанс должен запускаться systemd, а не логин-скриптом удалённого пользователя
if [ ! -x "$CHROOT/usr/local/bin/tactos-launch" ]; then
  echo "FATAL: tactos-launch не исполняемый — рабочий стол не запустится" >&2
  exit 1
fi
if [ -d "$CHROOT/home/touch" ] || [ -d "$CHROOT/home/user" ]; then
  echo "FATAL: в образе остался /home зашитого пользователя" >&2
  exit 1
fi

# В меню загрузки обязательно должен быть splash, иначе Plymouth не стартует
if [ -f "$CHROOT/boot/grub/grub.cfg" ]; then
  if ! grep -q "splash" "$CHROOT/boot/grub/grub.cfg"; then
    echo "FATAL: в /boot/grub/grub.cfg нет 'splash' — заставка не запустится" >&2
    exit 1
  fi
  echo "  grub.cfg: splash есть"
fi

# Заставка должна не просто лежать, а быть рабочей: тема выбрана, картинки
# на месте, шрифт для процентов установлен (Plymouth рисует текст через
# label-freetype, и без шрифта молча остаётся без надписей).
if [ -f "$CHROOT/usr/bin/plymouth" ]; then
  # logo.png и кольцо — то, из чего скрипт рисует заставку. Раньше
  # проверялись кадры frames/, которых скрипт больше не использует:
  # отсутствие настоящих картинок проходило проверку незамеченным,
  # и Plymouth показывал стандартную тему.
  for f in usr/share/plymouth/themes/tactos/tactos.plymouth \
           usr/share/plymouth/themes/tactos/tactos.script \
           usr/share/plymouth/themes/tactos/logo.png \
           usr/share/plymouth/themes/tactos/ring-track.png \
           usr/share/plymouth/themes/tactos/ring-fill-50.png \
           usr/share/fonts/plymouth/OpenSans-Regular.ttf; do
    if [ ! -e "$CHROOT/$f" ]; then
      echo "FATAL: заставка неполная — нет /$f" >&2
      exit 1
    fi
  done
  THEME=$(cat "$CHROOT/etc/plymouth/plymouthd.conf" 2>/dev/null | sed -n 's/^Theme=//p')
  if [ "$THEME" != "tactos" ]; then
    echo "FATAL: тема Plymouth не tactos, а '$THEME' — заставка не появится" >&2
    exit 1
  fi
  FONT=$(chroot "$CHROOT" fc-match -f '%{file}' 2>/dev/null || true)
  case "$FONT" in
    *OpenSans*) : ;;
    *) echo "WARN: шрифт по умолчанию — $FONT, проценты могут не отрисоваться" >&2 ;;
  esac
  echo "  заставка: тема tactos, шрифт $FONT"
fi
# live-boot + live-config provide the Debian live system
# Три попытки: это единственный пакет, без которого образ не live-загрузочный.
_ok=0
for _n in 1 2 3; do
  if chroot "$CHROOT" apt-get install -y -q -o Acquire::Retries=5 \
       live-boot live-config live-config-systemd; then _ok=1; break; fi
  echo "WARN: live-boot/live-config не установились (попытка $_n), повторяю" >&2
  chroot "$CHROOT" apt-get -y -q --fix-missing update >/dev/null 2>&1 || true
  sleep 5
done
[ "$_ok" = 1 ] || { echo "FATAL: live-boot/live-config не установлены" >&2; exit 1; }
chroot "$CHROOT" apt-get clean

# --- автовход Flow, а не live-config ---------------------------------------
# live-config приносит systemd-генератор, который пишет в /run
# getty@tty1.service.d/live-config_autologin.conf с «--autologin user» и
# не смотрит live-config.nocomponents. Именно он показывал на экране
# «tactos login: user (automatic login) / Authentication failure».
# Отключаем генератор ЗДЕСЬ: setup.sh выполняется раньше, чем ставится
# live-config, и в нём этого файла ещё нет.
GEN=/usr/lib/systemd/system-generators/live-config-getty-generator
if [ -e "$CHROOT$GEN" ]; then
    mv "$CHROOT$GEN" "$CHROOT$GEN.disabled"
    echo "  автовход: генератор live-config отключён"
fi
# Пользователя по умолчанию у live-config быть не должно: автовхода нет,
# а имя учётной записи выбирает человек на экране входа. Если бы здесь
# осталось значение по умолчанию «user», live-config снова попытался бы
# войти под несуществующей учёткой — ровно та ошибка, от которой уходим.
mkdir -p "$CHROOT/etc/live/config.conf.d"
cat > "$CHROOT/etc/live/config.conf.d/tactos.conf" <<'LIVECONF'
# Flow: автовход не используется, имя пользователя задаётся при входе.
LIVE_HOSTNAME="tactos"
LIVECONF

chroot "$CHROOT" update-initramfs -u -k all || true
rm -rf "$CHROOT"/var/cache/apt/archives/*.deb "$CHROOT"/tmp/* "$CHROOT"/builder
rm -rf "$CHROOT"/var/lib/apt/lists/*
# live needs the initrd modules to see the CD
mkdir -p "$CHROOT/etc/initramfs-tools"
printf 'MODULES=most\nCOMPRESS=zstd\nRESUME=none\n' > "$CHROOT/etc/initramfs-tools/conf.d/live-boot.conf"
chroot "$CHROOT" update-initramfs -u -k all

# hostname is set by live-config at boot
rm -f "$CHROOT/etc/hostname"

# снять служебные монтирования и очистить каталоги-точки монтирования:
# в образе должны остаться пустые /proc /sys /dev /run, иначе live-boot не стартует
echo "  -> unmount proc/sys/dev"
for m in dev/pts dev sys proc; do
  mountpoint -q "$CHROOT/$m" && umount -Rl "$CHROOT/$m" || true
done
echo "  -> clean mountpoint dirs"
for d in proc sys dev run tmp var/tmp var/cache/apt var/lib/apt; do
  mkdir -p "$CHROOT/$d"
  find "$CHROOT/$d" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
done
rm -rf "$CHROOT/builder"

mkdir -p "$ISODIR/live"
echo "  -> squashfs (это самый долгий шаг)"
rm -f "$ISODIR/live/filesystem.squashfs"
mksquashfs "$CHROOT" "$ISODIR/live/filesystem.squashfs" \
  -comp zstd -Xcompression-level 9 -b 256K -noappend -processors 2 \
  -e var/cache/apt var/lib/apt var/tmp
echo "=== [5/6] kernel, initrd, boot loaders ==="
set -- "$CHROOT"/boot/vmlinuz-*
if [ ! -f "$1" ]; then
  echo "FATAL: ядро не найдено в $CHROOT/boot — установите linux-image-amd64" >&2
  exit 1
fi
cp "$1" "$ISODIR/live/vmlinuz"
set -- "$CHROOT"/boot/initrd.img-*
cp "$1" "$ISODIR/live/initrd.img"

mkdir -p "$ISODIR/boot/grub" "$ISODIR/boot/isolinux" "$ISODIR/EFI/boot"
cp "$PROJECT_DIR/config/boot/grub.cfg"       "$ISODIR/boot/grub/grub.cfg"

# Кириллица в меню GRUB. gfxterm рисует шрифтом .pf2, и стандартный
# unicode.pf2 из grub-common кириллицу содержит — но только если файл
# действительно положен рядом с конфигом. Без него русские пункты меню
# превращаются в ромбики, хотя сам GRUB UTF-8 понимает.
GRUB_FONT=""
for f in /usr/share/grub/unicode.pf2 /usr/share/grub2/unicode.pf2 \
         /boot/grub/fonts/unicode.pf2 "$CHROOT"/usr/share/grub/unicode.pf2; do
  if [ -f "$f" ]; then GRUB_FONT="$f"; break; fi
done
if [ -n "$GRUB_FONT" ]; then
  cp "$GRUB_FONT" "$ISODIR/boot/grub/unicode.pf2"
  echo "  шрифт GRUB с кириллицей: $GRUB_FONT"
else
  echo "  WARN: unicode.pf2 не найден — меню GRUB может показать кириллицу некорректно" >&2
fi
cp "$PROJECT_DIR/config/boot/isolinux.cfg"   "$ISODIR/boot/isolinux/isolinux.cfg"
cp "$PROJECT_DIR/config/persistence.conf"    "$ISODIR/persistence.conf"

# syslinux/isolinux binaries
for f in isolinux.bin ldlinux.c32 vesamenu.c32 menu.c32 libcom32.c32 libutil.c32; do
  cp "/usr/lib/ISOLINUX/$f" "$ISODIR/boot/isolinux/" 2>/dev/null || \
  cp "/usr/lib/syslinux/modules/bios/$f" "$ISODIR/boot/isolinux/" 2>/dev/null || true
done
cp "/usr/lib/syslinux/modules/bios/ldlinux.c32" "$ISODIR/boot/isolinux/" 2>/dev/null || true

# splash background for the menu (gradient PNG)
if [ ! -f "$ISODIR/boot/isolinux/splash.png" ]; then
  python3 - "$ISODIR/boot/isolinux/splash.png" <<'PY' || true
import struct, zlib, sys
w, h = 640, 480
rows = []
for y in range(h):
    row = bytearray([0])
    t = y / h
    for x in range(w):
        s = x / w
        r = int(7 + 17 * t + 40 * s)
        g = int(11 + 22 * t + 20 * s)
        b = int(20 + 45 * t + 90 * s * (0.4 + 0.6 * t))
        row += bytes((min(r, 40), min(g, 45), min(b, 80)))
    rows.append(bytes(row))
raw = b"".join(rows)
def chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
png = b"\x89PNG\r\n\x1a\n"
png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(raw, 9))
png += chunk(b"IEND", b"")
open(sys.argv[1], "wb").write(png)
PY
fi

# UEFI: grub standalone image in a FAT container
if command -v grub-mkimage >/dev/null; then
  grub-mkimage -O x86_64-efi -o "$WORK_DIR/BOOTX64.EFI" \
    -p "(memdisk)/boot/grub" \
    normal linux echo search configfile part_gpt part_msdos fat iso9660 png gfxterm serial all_video
  mkdir -p "$WORK_DIR/efiroot/boot/grub"
  cp "$PROJECT_DIR/config/boot/grub-embed.cfg" "$WORK_DIR/efiroot/boot/grub/grub.cfg"
  printf 'memdisk %s\n' "$WORK_DIR/efiroot" > "$WORK_DIR/efi-memdisk.cfg"
  # rebuild embedded image with the memdisk prefix
  grub-mkimage -O x86_64-efi -o "$WORK_DIR/BOOTX64.EFI" \
    -p "(memdisk)/boot/grub" -m "$WORK_DIR/efi-memdisk.cfg" \
    normal linux echo search configfile part_gpt part_msdos fat iso9660 png gfxterm all_video || true
  mkdir -p "$WORK_DIR/efi_fat"
  rm -f "$WORK_DIR/efi.img"
  dd if=/dev/zero of="$WORK_DIR/efi.img" bs=1M count=10 status=none
  mkfs.vfat -n EFIBOOT "$WORK_DIR/efi.img" >/dev/null
  mmd -i "$WORK_DIR/efi.img" ::/EFI ::/EFI/BOOT
  mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
  cp "$WORK_DIR/efi.img" "$ISODIR/boot/efi.img"
fi

echo "=== [6/6] xorriso -> $OUT_DIR/$ISO_NAME ==="
ISOROOT_OPTS=()
ISO_EXTRA=()
if [ -f "$ISODIR/boot/efi.img" ]; then
  ISO_EXTRA=(-append_partition 2 0xef "$ISODIR/boot/efi.img")
fi
if [ -f "$ISODIR/boot/efi.img" ]; then
  ISOROOT_OPTS=(-eltorito-alt-boot -e boot/efi.img -no-emul-boot)
fi
xorriso -as mkisofs \
  -iso-level 3 -rock -joliet \
  -volid "$VOLUME_LABEL" \
  -full-iso9660-filenames \
  -b boot/isolinux/isolinux.bin \
  -c boot/isolinux/boot.cat \
  -no-emul-boot -boot-load-size 4 -boot-info-table \
  -isohybrid-mbr /usr/lib/ISOLINUX/isohdpfx.bin \
  "${ISOROOT_OPTS[@]}" "${ISO_EXTRA[@]}" \
  -isohybrid-gpt-basdat \
  -output "$OUT_DIR/$ISO_NAME" \
  "$ISODIR"

echo "=== готово: $OUT_DIR/$ISO_NAME ($(du -h "$OUT_DIR/$ISO_NAME" | cut -f1)) ==="
echo "Проверка в QEMU:  qemu-system-x86_64 -m 2048 -cdrom \"$OUT_DIR/$ISO_NAME\""
echo "Запись на флешку: sudo dd if=\"$OUT_DIR/$ISO_NAME\" of=/dev/sdX bs=8M status=progress oflag=sync"
