# TactOS — не установка, а «сборка из исходников»

Все файлы системы находятся в этом архиве. Чтобы получить загрузочный ISO,
его нужно собрать — в бесплатном облаке GitHub Actions (**рекомендуется**,
ничего не ставится на ваш ПК), на Linux-машине или в Docker Desktop/WSL2.

> **Если вы на Windows и не хотите ничего устанавливать** — сразу переходите
> к разделу «Сборка в облаке GitHub Actions». Это единственный путь, который
> вообще не требует установки WSL, Docker или Linux.

## Сборка на Linux (Debian/Ubuntu/любой apt-дистрибутив)

```bash
cd tactos
sudo ./tools/build.sh --deps     # только Debian/Ubuntu: доустановит инструменты
sudo ./tools/build.sh            # полная сборка ISO (или: make iso)
```

Результат: `out/TactOS-2.0-beta-amd64.iso` (~1.5–2.5 ГБ).
Время: 15–40 минут, в зависимости от канала.

Нужно ~8 ГБ свободного места. На других дистрибутивах поставьте пакеты:
`debootstrap squashfs-tools xorriso isolinux syslinux-common mtools dosfstools grub-pc-bin grub-efi-amd64-bin`.

## Сборка в облаке GitHub Actions — без своего ПК

1. Создайте пустой репозиторий на GitHub и загрузите туда эту папку:
   ```bash
   cd tactos
   git init && git add -A && git commit -m "TactOS"
   git remote add origin https://github.com/ВАШ_ЛОГИН/tactos.git
   git push -u origin main
   ```
2. В репозитории откройте **Actions → Build TactOS ISO → Run workflow**.
3. Через ~40 минут скачайте готовый ISO из раздела **Artifacts**
   (файл `TactOS-2.0-beta-amd64-iso`). Если ISO больше лимита артефакта,
   обрежьте его через форк-репозиторий с release/pages или запустите
   сборку на любой Linux-машине.

## Запись на флешку

```bash
sudo dd if=out/TactOS-2.0-beta-amd64.iso of=/dev/sdX bs=8M status=progress oflag=sync
```

`sdX` — ваша флешка (НЕ раздел `sdX1`; проверьте через `lsblk`).
Либо используйте **balenaEtcher / Rufus (режим DD) / Ventoy**.

## Загрузка

- **UEFI**: Secure Boot выключите (или через «Enroll MOK» — образ не подписан).
- **BIOS**: образ гибридный, грузится с любого ПК; меню с выбором режима.
- Пункт «Безопасный режим (nomodeset)» — если чёрный экран из-за видеокарты.

Учётные записи по умолчанию: `touch / touch`, root: `root / root`.
**Смените пароли**: Настройки → Администратор.

Всё остальное — в `README.md`.
