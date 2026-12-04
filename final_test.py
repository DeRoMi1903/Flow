"""Полный прогон TactOS: оболочка, игры, браузер, приложения, фичи."""
from playwright.sync_api import sync_playwright

OK = "  ✓"
BAD = "  ✗"

results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print((OK if cond else BAD), name, extra)


with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 1280, "height": 800})
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.on("console", lambda m: errs.append("console: " + m.text) if m.type == "error" else None)

    print("\n═══ ОБОЛОЧКА ═══")
    pg.goto("http://127.0.0.1:8765/", wait_until="load")
    pg.wait_for_timeout(1500)
    check("рабочий стол загрузился", pg.locator(".dicon").count() >= 6,
          f"({pg.locator('.dicon').count()} значков)")
    check("плиток в Пуске", pg.evaluate("document.querySelectorAll('#pinned .pin').length") >= 12)

    print("\n═══ ИГРЫ ═══")
    pg.click("#tb-start")
    pg.wait_for_timeout(400)
    pg.locator(".pin[data-app='games']").click()
    pg.wait_for_timeout(800)
    check("центр игр", pg.locator(".game-card").count() == 7)

    for idx, nm in enumerate(["Тетрис", "Сапёр", "Гонки 3D", "Змейка", "Пятнашки", "2048", "Реакция"]):
        pg.locator(".game-card").nth(idx).click()
        pg.wait_for_timeout(1200)
        fr = pg.frame_locator("#game-frame")
        title = pg.evaluate("document.getElementById('game-title').textContent")
        ok = title == nm
        if nm == "Тетрис":
            fr.locator("#ov-b").click()
            pg.wait_for_timeout(200)
            for _ in range(5):
                pg.keyboard.press("Space")
                pg.wait_for_timeout(90)
            sc = int(fr.locator("#score").text_content())
            ok = ok and sc > 0
        elif nm == "Сапёр":
            fr.locator(".c").nth(40).click()
            pg.wait_for_timeout(300)
            ok = ok and fr.locator(".c.open").count() > 0
        elif nm == "Гонки 3D":
            fr.locator("#go").click()
            pg.wait_for_timeout(200)
            pg.keyboard.down("ArrowUp")
            pg.wait_for_timeout(1500)
            pg.keyboard.up("ArrowUp")
            kmh = int(fr.locator("#kmh").text_content())
            ok = ok and kmh > 50
        elif nm == "Змейка":
            fr.locator("#go").click()
            pg.wait_for_timeout(800)
            ok = ok and fr.locator("#score").count() == 1
        elif nm == "Пятнашки":
            ok = ok and fr.locator(".tile").count() == 16
        elif nm == "2048":
            pg.keyboard.press("ArrowLeft")
            pg.wait_for_timeout(400)
            ok = ok and fr.locator(".cell").count() == 16
        elif nm == "Реакция":
            fr.locator("#go").click()
            pg.wait_for_timeout(400)
            ok = ok and fr.locator("#hits").count() == 1

        check(f"игра «{nm}»", ok)
        pg.evaluate("document.getElementById('win-game').classList.remove('on')")
        pg.wait_for_timeout(200)

    print("\n═══ БРАУЗЕР ═══")
    pg.evaluate("openBrowser()")
    pg.wait_for_timeout(1500)
    bf = pg.frame_locator("#browser-frame")
    check("браузер открылся", pg.evaluate("document.getElementById('win-browser').classList.contains('on')"))
    check("закладок на стартовой", bf.locator("#quick .q").count() == 10)
    pg.evaluate("window.TactBrowser = document.querySelector('#browser-frame').contentWindow.TactBrowser")
    bf.locator("#addr").fill("example.com")
    bf.locator("#addr").press("Enter")
    pg.wait_for_timeout(2500)
    url = pg.evaluate("document.querySelector('#browser-frame').contentWindow.TactBrowser.getActive().url")
    check("навигация на сайт", url and "example.com" in url, f"→ {url}")
    pg.evaluate("document.getElementById('win-browser').classList.remove('on')")

    print("\n═══ ПРИЛОЖЕНИЯ И ФИЧИ ═══")
    pg.evaluate("openMonitor()")
    pg.wait_for_timeout(1800)
    mf = pg.frame_locator("#monitor-frame")
    cpu = mf.locator("#cpu-pct").text_content()
    check("монитор показывает CPU", "%" in cpu, cpu)
    check("график CPU нарисован", mf.locator("#cpu-canvas").count() == 1)
    check("список процессов", mf.locator("#proc-table tr").count() > 0)
    pg.evaluate("document.getElementById('win-monitor').classList.remove('on')")

    pg.evaluate("openWeather()")
    pg.wait_for_timeout(2000)
    wf = pg.frame_locator("#weather-frame")
    city = wf.locator("#city").text_content()
    check("погода загрузилась", "Москва" in city, city)
    check("прогноз на 4 дня", wf.locator(".day").count() == 4)

    pg.evaluate("document.querySelectorAll('.win.on').forEach(w=>w.classList.remove('on'))")
    pg.wait_for_timeout(600)
    pg.keyboard.press("Control+k")
    pg.wait_for_timeout(700)
    check("палитра Ctrl+K", pg.evaluate("document.getElementById('palette').classList.contains('on')"))
    pg.wait_for_selector("#pal-q", state="visible", timeout=5000)
    pg.fill("#pal-q", "гонк")
    pg.wait_for_timeout(400)
    first = pg.evaluate("document.querySelector('.pal-item.sel .nm')?.textContent || ''")
    check("палитра ищет игры", "Гонки" in first, first)
    pg.keyboard.press("Escape")
    pg.wait_for_timeout(300)

    print("\n═══ ЭКРАН-НОЖНИЦЫ ═══")
    pg.evaluate("openSnip()")
    pg.wait_for_timeout(1500)
    check("ножницы открылись", pg.evaluate("document.getElementById('win-snip').classList.contains('on')"))
    sf = pg.frame_locator("#snip-frame")
    check("инструменты рисования", sf.locator(".tools button").count() == 6)
    check("выбор цвета", sf.locator(".sw").count() == 5)
    check("кнопки снимок/сохранить", sf.locator("#shot").count() == 1 and sf.locator("#save").count() == 1)
    pg.evaluate("document.getElementById('win-snip').classList.remove('on')")

    print("\n═══ ЖИВЫЕ ОБОИ ═══")
    pg.evaluate("LiveWall.enable(true)")
    pg.wait_for_timeout(800)
    check("живые обои включились", pg.evaluate("document.body.classList.contains('live-wall')"))
    pg.evaluate("LiveWall.enable(false)")
    pg.wait_for_timeout(300)

    print("\n═══ ИТОГ ═══")
    check("ноль ошибок JS", len(errs) == 0)
    for e in errs[:8]:
        print("     ", e)

    passed = sum(1 for _, ok in results if ok)
    print(f"\n  ПРОЙДЕНО {passed} из {len(results)}")
    pg.evaluate("LiveWall.enable(true)")
    pg.wait_for_timeout(1400)
    pg.screenshot(path="/home/user/final-desktop.png")
    b.close()
