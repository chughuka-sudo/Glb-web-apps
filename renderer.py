import base64
import html
import io
from pathlib import Path
from playwright.async_api import async_playwright

WIDTH, HEIGHT = 1600, 900


async def render_winners(rows, total, page_number, avatars=None):
    avatars = avatars or {}
    template = Path("templates/winners.html").read_text(encoding="utf-8")
    entries = []
    for row in rows:
        winner_id, chat_id, user_id, full_name, username, reward, status, created_at = row
        name = html.escape(full_name or "Без имени")
        nick = "@" + html.escape(username) if username else "нет username"
        reward_text = html.escape(reward)
        status_text = html.escape(status)
        avatar_bytes = avatars.get(user_id)
        if avatar_bytes:
            data = base64.b64encode(avatar_bytes).decode("ascii")
            avatar = f'<img class="avatar" src="data:image/jpeg;base64,{data}">'
        else:
            initial = html.escape((full_name or "?")[0].upper())
            avatar = f'<div class="avatar fallback">{initial}</div>'
        status_class = "done" if status == "Выдано" else "pending"
        entries.append(
            f'<div class="entry">{avatar}<div class="person">'
            f'<div class="name">{name}</div><div class="nick">{nick} · ID {user_id}</div></div>'
            f'<div class="prize">{reward_text}</div>'
            f'<div class="status {status_class}">{status_text}</div></div>'
        )
    body = "".join(entries) or '<div class="empty">Пока нет победителей. Первый выигрыш появится здесь.</div>'
    template = template.replace("{{ROWS}}", body)
    template = template.replace("{{TOTAL}}", str(total))
    template = template.replace("{{PAGE}}", str(page_number + 1))
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
        await page.set_content(template, wait_until="load")
        png = await page.screenshot(type="png", full_page=True)
        await browser.close()
    return io.BytesIO(png)
