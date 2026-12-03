# TactOS — build helpers
# make iso     — собрать ISO (нужен root)
# make deps    — поставить зависимости сборки (Debian/Ubuntu)
# make qemu    — проверить собранный ISO в виртуальной машине
# make clean   — удалить артефакты сборки

ISO   ?= out/TactOS-2.0-beta-amd64.iso
WORK  ?= work

.PHONY: iso deps qemu clean

iso:
	sudo ./tools/build.sh

deps:
	sudo ./tools/build.sh --deps

qemu: $(ISO)
	qemu-system-x86_64 -enable-kvm -cpu host -smp 4 -m 4096 \
		-cdrom $(ISO) -boot d -device qemu-xhci,id=xhci -vga std

clean:
	rm -rf $(WORK) out
