#!/bin/bash
# ============================================================================
# Flow — in-chroot configuration script.
# Runs inside the freshly bootstrapped Debian rootfs (see build.sh).
# Expects the project copied to /builder inside the rootfs.
# ============================================================================
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C.UTF-8
export HOME=/root

ARCH="$(dpkg --print-architecture)"
BUILDER=/builder
OVERLAY=$BUILDER/rootfs-overlay

echo "=== [setup] architecture: $ARCH ==="

# не запускать сервисы во время сборки
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 755 /usr/sbin/policy-rc.d

# ---------------------------------------------------------------- apt config
# save space: no docs/man pages, no recommends
cat > /etc/dpkg/dpkg.cfg.d/99-tactos <<'EOF'
path-exclude=/usr/share/doc/*
path-exclude=/usr/share/man/*
path-exclude=/usr/share/help/*
path-exclude=/usr/lib/debug/*
EOF
cat > /etc/apt/apt.conf.d/99-tactos <<'EOF'
APT::Install-Recommends "false";
APT::Install-Suggests "false";
Acquire::Languages "none";
EOF

# HTTPS sources (also fixes the Debian trixie "missing newline" bug)
cat > /etc/apt/sources.list <<'EOF'
deb https://deb.debian.org/debian trixie main contrib non-free non-free-firmware
deb https://deb.debian.org/debian trixie-updates main contrib non-free non-free-firmware
deb https://security.debian.org/debian-security trixie-security main contrib non-free non-free-firmware
EOF
rm -f /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true
# важно: убрать системные репозитории с ISO (иначе apt зациклится на cdrom)
sed -i '/^deb cdrom/d' /etc/apt/sources.list 2>/dev/null || true

if [ "$ARCH" = "amd64" ]; then
  dpkg --add-architecture i386
fi

apt-get update -q

# ---------------------------------------------------------------- packages
CORE_PKGS=(
  ca-certificates openssl curl wget less nano htop file unzip zip rsync usbutils
  pciutils kmod udev uuid-runtime
  dbus dbus-x11 polkitd pkexec sudo
  locales tzdata console-setup kbd
  network-manager wpasupplicant rfkill iproute2 isc-dhcp-client
  ntfs-3g exfatprogs dosfstools udisks2 gvfs gvfs-backends
  pipewire pipewire-pulse wireplumber pulseaudio-utils alsa-utils
  bluez cups
  xinit xauth xserver-xorg xserver-xorg-core xserver-xorg-input-libinput
  xserver-xorg-legacy
  xserver-xorg-video-amdgpu xserver-xorg-video-intel xserver-xorg-video-nouveau
  xserver-xorg-video-vesa
  # Драйвер видеокарты VMware. Без него X поднимается на vesa/(EE) с единственным
  # режимом, и смена разрешения невозможна: в списке остаётся один пункт. Именно так
  # выглядел «список режимов» на виртуальной машине.
  xserver-xorg-video-vmware
  xserver-xorg-video-qxl
  x11-xserver-utils x11-xkb-utils xkb-data
  openbox
  python3 python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
  xterm pcmanfm firefox-esr e2fsprogs xdg-utils
  kdialog zenity xdotool
  # снимок экрана: оболочка зовёт `import` (ImageMagick). Без пакета
  # кнопка «Снимок» падала с «No such file or directory: import», и это
  # видел каждый, кто её нажимал. scrot — запасной вариант.
  imagemagick scrot
  fonts-dejavu-core fonts-noto-core
  linux-image-amd64 initramfs-tools
  openssh-server
  partclone gdisk parted dosfstools e2fsprogs util-linux coreutils
  grub-efi-amd64-bin grub-pc-bin grub2-common os-prober
  grub-efi-amd64 efibootmgr
  systemd-boot-efi
)
EXTRA_PKGS=(
  iw cifs-utils usb-modeswitch
  xserver-xorg-input-evdev xserver-xorg-video-radeon xserver-xorg-video-fbdev
  x11-utils onboard fonts-liberation2 fonts-terminus
  fonts-unifont
  cups-filters system-config-printer-udev
  firmware-iwlwifi firmware-realtek firmware-atheros firmware-brcm80211
  firmware-misc-nonfree firmware-amd-graphics firmware-linux-free
  plymouth plymouth-themes plymouth-label plymouth-x11
)
# deb.debian.org иногда рвёт соединение на середине скачивания (~500 МБ
# пакетов), и одна такая ошибка роняла всю сборку ISO. Три попытки с
# повтором загрузки того, что не дошло, — дешевле, чем пересобирать заново.
apt_install () {
  local n
  for n in 1 2 3; do
    if apt-get install -y -q -o Acquire::Retries=5 \
         -o Acquire::http::Timeout=60 -o Acquire::https::Timeout=60 "$@" ; then
      return 0
    fi
    echo "WARN: apt-get install не удался (попытка $n из 3), повторяю" >&2
    apt-get -y -q --fix-missing update >/dev/null 2>&1 || true
    sleep 5
  done
  return 1
}

apt_install "${CORE_PKGS[@]}" \
  || { echo "FATAL: основные пакеты не установлены — образ не соберётся" >&2; exit 1; }
apt_install "${EXTRA_PKGS[@]}" || echo "WARN: часть доп. пакетов недоступна (не критично)"

if [ "$ARCH" = "amd64" ]; then
  apt_install wine wine64 wine32 winetricks cabextract \
    || echo "WARN: wine install failed (continuing)"
fi

# syslinux: нужен для BIOS-загрузки живого образа
apt_install isolinux syslinux-common || true

# sanity checks: the build must contain these
for critical in /usr/bin/Xorg /usr/bin/openbox /usr/bin/python3 /usr/bin/xterm \
                /usr/lib/x86_64-linux-gnu/girepository-1.0/WebKit2-4.1.typelib \
                /usr/sbin/NetworkManager /boot/vmlinuz-*; do
  if ! ls $critical >/dev/null 2>&1; then
    echo "FATAL: missing critical component: $critical" >&2
    exit 1
  fi
done

# консоль: кириллица и крупный шрифт
cat > /etc/vconsole.conf <<'EOF'
KEYMAP=us
FONT=Uni2-Terminus16
EOF
mkdir -p /etc/systemd/system/console-setup.service.d
cat > /etc/systemd/system/console-setup.service.d/override.conf <<'EOF'
[Service]
Environment=LOADKEYS=1
EOF

# ---------------------------------------------------------------- users
# В образе НЕТ заранее созданного пользователя: имя выбирает человек на
# экране входа при первом запуске (и там же создаётся учётная запись).
# Раньше здесь создавался «touch», и это превращалось в зашитое имя по
# умолчанию: система входила под ним, не спрашивая, а сменить его можно было
# только установщиком. Теперь создавать нечего — только обязательные группы,
# чтобы useradd в greeter сразу добавил учётку куда надо.
#
# root остаётся с пустым паролем и без прямого входа: попасть в систему
# можно только через экран входа, а root — служебная учётка.
for grp in sudo audio video plugdev netdev input render; do
  getent group "$grp" >/dev/null || groupadd -f "$grp"
done
passwd -d root 2>/dev/null || true
# Экран входа завершается только вместе с сеансом; при отладке его можно
# выключить, создав /etc/tactos-skip-greeter.

# ---------------------------------------------------------------- hostname / locale
echo flow > /etc/hostname
cat > /etc/hosts <<'EOF'
127.0.0.1 localhost
127.0.1.1 tactos
::1       localhost ip6-localhost
EOF
cat > /etc/machine-info <<'EOF'
PRETTY_HOSTNAME="Flow"
EOF

sed -i 's/^# *ru_RU.UTF-8 UTF-8/ru_RU.UTF-8 UTF-8/; s/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen || true
echo "ru_RU.UTF-8 UTF-8" >> /etc/locale.gen
echo "en_US.UTF-8 UTF-8" >> /etc/locale.gen
locale-gen >/dev/null 2>&1 || true
cat > /etc/default/locale <<'EOF'
LANG=ru_RU.UTF-8
LANGUAGE=ru_RU:ru:en
LC_TIME=ru_RU.UTF-8
EOF
ln -sf /usr/share/zoneinfo/Europe/Moscow /etc/localtime
echo "Europe/Moscow" > /etc/timezone

# console keymap + X keyboard layouts (Win+Space toggles ru/en)
cat > /etc/default/keyboard <<'EOF'
XKBMODEL="pc105"
XKBLAYOUT="us,ru"
XKBVARIANT=","
XKBOPTIONS="grp:win_space_toggle"
BACKSPACE="guess"
EOF
cat > /etc/default/console-setup <<'EOF'
ACTIVE_CONSOLES="/dev/tty[1-6]"
CHARMAP="UTF-8"
CODESET="CyrSlav"
# Terminus есть в двух версиях: латинской и с кириллицей. Без префикса
# берётся латинская, и весь русский текст на консоли — /etc/issue при входе,
# сообщения сеанса, строки выключения — превращается в ромбики с вопросами.
# CyrSlav-Terminus содержит кириллицу, поэтому префикс обязателен.
FONTFACE="CyrSlav-Terminus"
FONTSIZE="16x32"
EOF

# console-setup переустанавливает шрифт при каждой загрузке. Проверяем, что
# выбранный шрифт существует в системе: если его нет, console-setup молча
# оставит дефолтный, и кириллица снова рассыплется.
if [ ! -e /usr/share/consolefonts/CyrSlav-Terminus16.psf.gz ] && \
   [ ! -e /usr/share/consolefonts/CyrSlav-Terminus16.psf ] && \
   [ -d /usr/share/consolefonts ]; then
    # шрифта может не быть только если console-setup-linux не встал;
    # тогда пакет доустанавливаем — без него русской консоли не будет
    apt_install console-setup-linux || echo "WARN: консольные шрифты недоступны" >&2
fi

# ---------------------------------------------------------------- fstab / boot
cat > /etc/fstab <<'EOF'
# Flow runs from the ISO image; the live system adds its own overlay.
proc  /proc  proc  defaults  0 0
sysfs /sys   sysfs defaults  0 0
EOF

# X-сессия Flow: подменяем системный xinitrc, чтобы любой startx/xinit
# открывал наш сенсорный интерфейс, а не fallback-оконный менеджер
if [ -f /etc/X11/xinit/xinitrc ] && [ ! -f /etc/X11/xinit/xinitrc.debian ]; then
  mv /etc/X11/xinit/xinitrc /etc/X11/xinit/xinitrc.debian
fi
cat > /etc/X11/xinit/xinitrc <<'EOF'
#!/bin/sh
exec /usr/local/bin/tactos-session
EOF
chmod 755 /etc/X11/xinit/xinitrc

# Личные ~/.xinitrc и ~/.xsession не нужны и раньше пачкали образ привязкой
# к имени: startx получает сеанс явным аргументом (см. tactos-launch).
# Шаблон кладём в /etc/skel — он достанется любой учётке, созданной позже.
mkdir -p /etc/skel
cat > /etc/skel/.xinitrc <<'EOF'
#!/bin/sh
exec /usr/local/bin/tactos-session
EOF
cp /etc/skel/.xinitrc /etc/skel/.xsession
chmod 755 /etc/skel/.xinitrc /etc/skel/.xsession

# Вход в консоли (tty2) под любой учёткой поднимает графический сеанс —
# ровно так же, как это делал старый ~/.bash_profile зашитого пользователя,
# но теперь шаблон достаётся каждому, кого создаст useradd -m.
cat > /etc/skel/.bash_profile <<'EOF'
# Flow: интерактивный вход на графической консоли поднимает сеанс
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
    exec /usr/local/bin/tactos-launch
fi
EOF

# Allow the unprivileged console user to start X. Without this Xorg refuses:
# "Only console users are allowed to run the X server".
mkdir -p /etc/X11
cat > /etc/X11/Xwrapper.config <<'EOF'
allowed_users=anybody
needs_root_rights=auto
EOF

# touch input defaults
mkdir -p /etc/X11/xorg.conf.d
cat > /etc/X11/xorg.conf.d/30-tactos-touch.conf <<'EOF'
Section "InputClass"
    Identifier "tactos-touchscreen"
    MatchIsTouchscreen "on"
    Driver "libinput"
    Option "Tapping" "on"
    Option "TappingButtonMap" "lrm"
    Option "AccelSpeed" "0"
EndSection

Section "InputClass"
    Identifier "tactos-touchpad"
    MatchIsTouchpad "on"
    Driver "libinput"
    Option "Tapping" "on"
    Option "NaturalScrolling" "false"
EndSection
EOF

cat > /etc/X11/xorg.conf.d/10-tactos-screens.conf <<'EOF'
Section "ServerFlags"
    Option "BlankTime" "0"
    Option "StandbyTime" "0"
    Option "SuspendTime" "0"
    Option "OffTime" "0"
EndSection

# Запасные режимы экрана.
#
# На виртуальной машине видеодрайвер может отдать ровно один режим — тогда в
# Параметрах выбрать нечего, и «смена разрешения» остаётся пустым обещанием.
# Эти строки добавляют к списку несколько обычных размеров: xrandr показывает
# их рядом с родным режимом, и выбрать есть из чего на любом адаптере.
Section "Monitor"
    Identifier "Flow"
    Option "PreferredMode" "1280x800"
    Modeline "1024x600"   49.00  1024 1064 1168 1312  600 601 604 622 -HSync +Vsync
    Modeline "1280x720"   74.48  1280 1336 1472 1664  720 721 724 746 -HSync +Vsync
    Modeline "1280x800"   83.50  1280 1352 1480 1680  800 803 809 831 -HSync +Vsync
    Modeline "1366x768"   85.25  1366 1436 1579 1792  768 771 774 798 +HSync +Vsync
    Modeline "1440x900"  106.50  1440 1528 1672 1904  900 903 909 934 -HSync +Vsync
    Modeline "1600x900"  118.25  1600 1696 1856 2112  900 903 908 934 -HSync +Vsync
    Modeline "1920x1080" 148.50  1920 2008 2052 2200 1080 1084 1089 1125 +HSync +Vsync
EndSection
EOF

# ---------------------------------------------------------------- systemd units
cat > /etc/systemd/system/actdbus.service <<'EOF'
[Unit]
Description=Flow system D-Bus broker
After=dbus.socket
DefaultDependencies=no
[Service]
ExecStart=/usr/bin/dbus-daemon --system --nofork
Type=simple
[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/tactos.service <<'EOF'
[Unit]
Description=Flow system service (touch UI backend)
# Без After=network.target: сервер слушает 127.0.0.1 и в сети не нуждается.
# С этой строкой на машине без сетевого адаптера запуск ждал сетевой
# таймаут, и загрузка выглядела зависшей на «инициализации устройств».
After=local-fs.target
Wants=actdbus.service
[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/tactos/tools/server.py
Restart=always
RestartSec=2
User=root
Environment=DISPLAY=:0
[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/tactos-wineboot.service <<'EOF'
[Unit]
Description=Flow: prepare Wine prefix for the touch user
After=multi-user.target
ConditionPathExists=/usr/bin/wine
[Service]
Type=oneshot
ExecStart=/usr/local/bin/tactos-wineboot
TimeoutStartSec=600
RemainAfterExit=yes
EOF
# run once on first boot
systemctl enable tactos-wineboot.service >/dev/null 2>&1 || true

# Загрузка: без `splash` Plymouth вообще не запускается — вместо заставки
# видна только текстовые сообщения ядра. loglevel=3 убирает лишний текст,
# vt.global_cursor_default=0 прячет мигающий курсор поверх заставки.
sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT=.*/GRUB_CMDLINE_LINUX_DEFAULT="quiet splash loglevel=3 vt.global_cursor_default=0"/' \
  /etc/default/grub 2>/dev/null || true
# закомментированный терминал: GRUB не должен рисовать свой текст поверх
sed -i 's/^GRUB_TERMINAL=.*/#GRUB_TERMINAL=/' /etc/default/grub 2>/dev/null || true
# и на всякий случай — тема GRUB в текстовый режим с минимальной задержкой
cat >> /etc/default/grub <<'GRUBTAIL' 2>/dev/null || true
GRUB_TIMEOUT=1
GRUB_TIMEOUT_STYLE=hidden
GRUB_RECORDFAIL_TIMEOUT=1
GRUBTAIL


# tty1 принадлежит сеансу Flow через собственный юнит (tactos-session.service),
# а не через getty+login+bash: раньше сеанс поднимался из ~/.bash_profile
# зашитого пользователя, то есть был жёстко привязан к имени. Теперь цепочки
# «agetty → login → bash → startx» нет вообще, а значит нечему и падать
# с «Authentication failure».
mkdir -p /etc/systemd/system/getty@tty1.service.d
# Пустой drop-in — страховка от чужого автовхода из /run/generator
# (его пишет live-config): getty@tty1 отключён, но если кто-то попытается
# его запустить, ExecStart перебит и консоль не отберут.
cat > /etc/systemd/system/getty@tty1.service.d/zz-tactos-autologin.conf <<'EOF'
[Service]
# tty1 занят графическим сеансом Flow; getty здесь не нужен.
ExecStart=
ExecStart=/bin/true
EOF
# tty2 keeps the stock Debian getty as a rescue console: typing a password
# works, so the user can always get in and repair the system.
systemctl enable getty@tty2.service >/dev/null 2>&1 || true

# --- вход и защита от чужого автовхода ---------------------------------------
# Раньше здесь был автовход под зашитым «touch». Теперь имени нет: getty
# остаётся обычным getty, а графический вход делает экран Flow (greeter)
# внутри X-сеанса. Поэтому автовход не нужен вообще — не нужен и agetty
# с --autologin, который до этого входил под несуществующей учёткой.
#
# live-config при этом всё равно приносит systemd-генератор, который пишет
# /run/systemd/generator/getty@tty1.service.d/live-config_autologin.conf
# с --autologin user. Генератор не смотрит live-config.nocomponents, а имя
# по умолчанию берёт из /etc/live/config.conf — поэтому:
#   1) говорим live-config правильное имя хоста (имя пользователя больше не
#      задаём: его выбирает человек при входе);
#   2) глушим генератор совсем (это делает build.sh после установки пакета);
#   3) на getty@tty1 не остаётся drop-in с автовходом — tty1 занимает сеанс
#      Flow, а консоль tty2 остаётся страховкой с обычным входом.
mkdir -p /etc/live/config.conf.d
cat > /etc/live/config.conf.d/tactos.conf <<'EOF'
# Flow: автовход не используется — вход выполняет экран Flow.
# Имя пользователя здесь намеренно не задано.
LIVE_HOSTNAME="tactos"
EOF

# tty2 — аварийная консоль с обычным входом: если экран входа не поднимется,
# всегда можно войти под своей учёткой и починить систему.
systemctl enable getty@tty2.service >/dev/null 2>&1 || true

# На всякий случай убираем генератор live-config из образа совсем:
# автовход у нас свой, а лишний генератор — источник таких сюрпризов.
if [ -e /usr/lib/systemd/system-generators/live-config-getty-generator ]; then
    mv /usr/lib/systemd/system-generators/live-config-getty-generator \
       /usr/lib/systemd/system-generators/live-config-getty-generator.disabled
fi
for d in /run/live/rootfs/home/* ; do :; done 2>/dev/null || true

# ---------------------------------------------------------------- сеть
# NetworkManager управляет всеми интерфейсами. Явная настройка нужна
# потому, что без неё в некоторых сборках NM считает проводной интерфейс
# «неуправляемым» (managed=false) и не поднимает DHCP — сеть есть на уровне
# ядра, а в системе её будто нет. Именно так выглядело «интернет не работает
# вообще» на виртуальной машине.
mkdir -p /etc/NetworkManager/conf.d
cat > /etc/NetworkManager/conf.d/99-flow.conf <<'NMCONF'
[main]
# Считать интерфейсы управляемыми, даже если их нет в /etc/network/interfaces
plugins=keyfile
dhcp=internal

[ifupdown]
managed=true

[device]
# Wi-Fi без явного указания бэкенда молча не сканирует сети
wifi.backend=wpa_supplicant
NMCONF

# Отдельно: автоподключение проводного интерфейса. Без этого NM видит
# eth0, но не создаёт профиль, и адрес по DHCP не запрашивается.
mkdir -p /etc/NetworkManager/system-connections
cat > /etc/NetworkManager/system-connections/flow-wired.nmconnection <<'WIRED'
[connection]
id=flow-wired
type=ethernet
autoconnect=true
autoconnect-priority=100

[ipv4]
method=auto

[ipv6]
method=auto

[ethernet]
WIRED
chmod 600 /etc/NetworkManager/system-connections/flow-wired.nmconnection
chown root:root /etc/NetworkManager/system-connections/flow-wired.nmconnection

systemctl enable NetworkManager >/dev/null 2>&1 || true
# Ждать сеть на загрузке не нужно: без адаптера systemd-networkd-wait-online
# и NetworkManager-wait-online держат загрузку до таймаута. Система должна
# дойти до экрана входа и без единого сетевого интерфейса.
systemctl disable systemd-networkd-wait-online.service >/dev/null 2>&1 || true
systemctl mask systemd-networkd-wait-online.service >/dev/null 2>&1 || true
systemctl mask NetworkManager-wait-online.service >/dev/null 2>&1 || true
systemctl enable bluetooth   >/dev/null 2>&1 || true
systemctl enable cups        >/dev/null 2>&1 || true
systemctl enable tactos.service >/dev/null 2>&1 || true
systemctl enable actdbus.service >/dev/null 2>&1 || true
systemctl disable getty@tty1.service >/dev/null 2>&1 || true
# tactos-session.service и tactos-watchdog.service лежат в rootfs-overlay:
# включать их здесь бессмысленно, файлов ещё нет. Ссылки автозапуска
# создаются в самом конце скрипта, после копирования overlay.

# Plymouth тянется почти каждым юнитом графической загрузки. Если он есть,
# но не работает (нет KMS, занят консольный вывод), его юниты должны просто
# завершиться, а не подвешивать очередь. Явно разрешаем им падать.
mkdir -p /etc/systemd/system/plymouth-quit-wait.service.d
cat > /etc/systemd/system/plymouth-quit-wait.service.d/soft.conf <<'EOF'
[Service]
# ждать не дольше 5 секунд — заставка не повод стоять загрузке
TimeoutStartSec=5
SuccessExitStatus=TIMEOUT
EOF
systemctl enable ssh.service >/dev/null 2>&1 || true
ssh-keygen -A >/dev/null 2>&1 || true
systemctl mask lightdm gdm3 sddm display-manager 2>/dev/null >/dev/null || true
# no first-boot wizard prompts
systemctl mask systemd-firstboot.service >/dev/null 2>&1 || true
systemctl disable apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true

# ---------------------------------------------------------------- overlay files
cp -a "$OVERLAY"/. /

# --- включение служб из overlay ---------------------------------------------
# Здесь и только здесь: юниты только что появились на своих местах.
# Раньше enable стоял до копирования и молча не срабатывал — из-за этого
# в build-20 сеанс не запускался вообще: юнит существовал, но не был включён.
# Ошибку глотало «|| true», и сборка выглядела успешной.
for unit in tactos-session.service tactos-watchdog.service; do
    if [ ! -f "/etc/systemd/system/$unit" ]; then
        echo "FATAL: юнит $unit не попал в систему" >&2
        exit 1
    fi
    systemctl enable "$unit" >/dev/null 2>&1 || true
    if [ ! -L "/etc/systemd/system/multi-user.target.wants/$unit" ]; then
        # systemctl в chroot иногда не может создать ссылку — делаем это сами.
        mkdir -p /etc/systemd/system/multi-user.target.wants
        ln -sf "/etc/systemd/system/$unit" \
               "/etc/systemd/system/multi-user.target.wants/$unit"
    fi
    if [ ! -L "/etc/systemd/system/multi-user.target.wants/$unit" ]; then
        echo "FATAL: не удалось включить $unit" >&2
        exit 1
    fi
done
systemctl disable getty@tty1.service >/dev/null 2>&1 || true
chmod 755 /usr/local/bin/tactos-*

# ---------------------------------------------------------------- plymouth
# Загрузочная заставка: тёмный экран, логотип Flow, прогресс-бар с процентами.
# Экран загрузки принадлежит Plymouth: пока он жив, текста на консоли не
# видно. show-splash/permissions — servce, который рисует заставку сразу
# после загрузки ядра и не отдаёт экран тексту.
cat > /etc/plymouth/plymouthd.conf <<'EOF'
[Daemon]
Theme=tactos
ShowDelay=0
DeviceTimeout=8
EOF
mkdir -p /etc/systemd/system/plymouth-start.service.d
cat > /etc/systemd/system/plymouth-start.service.d/override.conf <<'EOF'
[Service]
# не отдавать экран тексту, пока идёт загрузка
Environment=PLYMOUTH_SHOW_SPLASH=1
EOF

# Plymouth — украшение, а не необходимость. Если он не может показать
# заставку (нет KMS-драйвера в VMware, занят /dev/console, serial-консоль),
# systemd раньше ждал его в plymouth-quit-wait.service до бесконечности,
# и загрузка вставала насмерть на полпути.
#
# Между тем это не ошибка: система прекрасно доходит до рабочего стола и без
# заставки. Поэтому ограничиваем ожидание пятью секундами и разрешаем
# юнитам считаться успешными, если Plymouth решил не запускаться.
mkdir -p /etc/systemd/system/plymouth-quit-wait.service.d
cat > /etc/systemd/system/plymouth-quit-wait.service.d/override.conf <<'EOF'
[Service]
TimeoutStartSec=5
EOF
mkdir -p /etc/systemd/system/plymouth-quit.service.d
cat > /etc/systemd/system/plymouth-quit.service.d/override.conf <<'EOF'
[Service]
TimeoutStartSec=5
EOF
mkdir -p /etc/systemd/system/plymouth-start.service.d
cat > /etc/systemd/system/plymouth-start.service.d/timeout.conf <<'EOF'
[Service]
TimeoutStartSec=10
EOF

# Если Plymouth убит или не стартовал — не считать это сбоем загрузки.
mkdir -p /etc/systemd/system/plymouth-start.service.d
cat > /etc/systemd/system/plymouth-start.service.d/ignore.conf <<'EOF'
[Unit]
# Отсутствие заставки не должно валить загрузку: важнее дойти до экрана входа.
StartLimitBurst=0
EOF

if command -v plymouth-set-default-theme >/dev/null; then
  plymouth-set-default-theme -R tactos >/dev/null 2>&1 || \
    plymouth-set-default-theme tactos >/dev/null 2>&1 || true
  # тема должна попасть в initramfs, иначе первые секунды загрузки — текстовые
  if [ -f /etc/initramfs-tools/conf.d/tactos-theme.conf ]; then
    :
  else
    mkdir -p /etc/initramfs-tools/conf.d
    printf 'FRAMEBUFFER=y\n' > /etc/initramfs-tools/conf.d/tactos-splash.conf
  fi
  # убрать текстовый мусор с консоли: только заставка, без ядерных сообщений
  printf 'quiet splash loglevel=3 vt.global_cursor_default=0\n' \
    > /etc/kernel/cmdline 2>/dev/null || true

  # Plymouth рисует текст через label-freetype, а тот ищет шрифт через
  # fc-match и /usr/share/fonts/plymouth/. В минимальной системе туда ничего
  # не установлено — кладём собственные Open Sans, иначе проценты и строка
  # состояния просто не появятся.
  if command -v fc-match >/dev/null 2>&1; then
    mkdir -p /usr/share/fonts/plymouth
    for f in OpenSans-Regular.ttf OpenSans-Bold.ttf; do
      src="/usr/share/plymouth/themes/tactos/$f"
      [ -f "$src" ] && cp -f "$src" "/usr/share/fonts/plymouth/$f"
    done
    if [ -d /etc/fonts ]; then
      mkdir -p /etc/fonts/conf.d
      # 10-… — алиасы (Sans/monospace -> Open Sans),
      # 99-… — сам Open Sans делаем шрифтом по умолчанию. Это важно: хук
      # initramfs копирует в образ ровно один шрифт — тот, что вернёт fc-match.
      cat > /etc/fonts/conf.d/10-plymouth-tactos.conf <<'FONTCONF'
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <alias><family>Sans</family><prefer><family>Open Sans</family></prefer></alias>
  <alias><family>sans-serif</family><prefer><family>Open Sans</family></prefer></alias>
  <alias><family>monospace</family><prefer><family>Open Sans</family></prefer></alias>
</fontconfig>
FONTCONF
      cat > /etc/fonts/conf.d/99-plymouth-tactos-default.conf <<'FONTCONF2'
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <match target="pattern">
    <edit name="family" mode="prepend" binding="strong"><string>Open Sans</string></edit>
  </match>
</fontconfig>
FONTCONF2
    fi
    fc-cache -f >/dev/null 2>&1 || true
    # проверка: если fc-match не вернул Open Sans, заставка останется без текста
    DEFAULT_FONT=$(fc-match -f '%{file}' 2>/dev/null)
    echo "  plymouth: шрифт по умолчанию -> $DEFAULT_FONT"
  fi

  update-initramfs -u >/dev/null 2>&1 || true
  # переписать конфиг GRUB, чтобы splash оказался в реальных пунктах меню
  update-grub >/dev/null 2>&1 || grub-mkconfig -o /boot/grub/grub.cfg >/dev/null 2>&1 || true
fi

chmod 644 /opt/tactos/tools/*.py 2>/dev/null || true
chmod 755 /opt/tactos/tools/*.py
chown root:root /opt/tactos -R

# The wizard must be able to partition disks. The account does not exist yet
# (its name is chosen at login), so the rule is written as a template and
# filled in by create_account() when the account appears. A sudoers file with
# an unknown user would be rejected by visudo and break sudo for everyone.
mkdir -p /usr/share/tactos
cat > /usr/share/tactos/sudoers-install.tmpl <<'EOF'
# The wizard asks the backend to run the installer, and the backend calls
# `sudo -n python3 /usr/local/bin/tactos-install ...`. sudo matches the *command*
# (python3), not the script in its arguments, so that form has to be allowed too.
@USER@ ALL=(root) NOPASSWD: /usr/local/bin/tactos-install
@USER@ ALL=(root) NOPASSWD: /usr/bin/python3 /usr/local/bin/tactos-install *
Defaults!/usr/local/bin/tactos-install !requiretty
Defaults!/usr/bin/python3 !requiretty
EOF
chmod 644 /usr/share/tactos/sudoers-install.tmpl
# version marker read by the update centre
echo "2.0-beta" > /etc/tactos-version
chmod 644 /etc/tactos-version

# Стартовый набор домашнего каталога — в /etc/skel: useradd -m скопирует его
# в дом любой учётки, когда человек создаст её на экране входа.
mkdir -p /etc/skel/Desktop /etc/skel/Documents /etc/skel/Downloads /etc/skel/Pictures
rm -rf /etc/skel/.tactos
cat > /etc/skel/Desktop/README.txt <<'EOF'
Flow — быстрый старт
======================

1. Файлы:    встроенное приложение «Файлы» (домашняя папка, USB, C: после Wine)
2. .exe:     приложение «Установка программ» или двойной клик по .exe в «Файлах»
3. Wi-Fi:    «Настройки» → Wi-Fi
4. Терминал: консоль Debian (Ctrl+Alt+F2; пароль — тот, что вы задали при входе)
5. Кнопка питания на нижней панели: выключить / перезагрузить / выйти в консоль

Сменить пароль: Настройки → Администратор.
ISO-сборку и прошивку см. README проекта.
EOF
chmod 644 /etc/skel/Desktop/README.txt

cat > /etc/issue <<'EOF'

  Flow 2.0-beta — система, в которой всё течёт
  Учётная запись — та, которую вы создали при первом входе.

EOF
cat > /etc/motd <<'EOF'
Добро пожаловать в Flow.
Системные команды: tactos-sysupdate — обновить пакеты, tactos-launch — запустить интерфейс.
EOF

# ---------------------------------------------------------------- initramfs
cat > /etc/initramfs-tools/conf.d/tactos <<'EOF'
MODULES=most
COMPRESS=zstd
RESUME=none
EOF
mkdir -p /etc/initramfs-tools/hooks
cat > /etc/initramfs-tools/modules <<'EOF'
# storage / live boot
sr_mod
cdrom
isofs
overlay
loop
# input for touch panels
hid_multitouch
hid_generic
usbhid
# common usb
usb_storage
uas
# file systems
vfat
ntfs3
exfat
# graphics early KMS
i915
amdgpu
nouveau
EOF

# apt cleanup path used by the GUI updater
cat > /etc/apt/apt.conf.d/99tactos-hardening <<'EOF'
Acquire::http::Timeout "30";
Acquire::https::Timeout "30";
EOF

echo "=== [setup] done ==="
