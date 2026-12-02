# TactOS: auto-start the graphical touch session on a text console
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
    exec /usr/local/bin/tactos-launch
fi
