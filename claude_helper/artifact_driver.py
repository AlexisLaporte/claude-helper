#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["patchright"]
# ///
"""Browser side of `claude-helper artifact share`: run by artifacts.py, never imported.

usage: artifact_driver.py <cdp port> invite <email> <id>…   (in the owner's window)
       artifact_driver.py <cdp port> accept <email> <id>…   (in the invitee's window)

Attaches to a Chrome already started, without a window, on the window's own profile; opens
one window, minimized, and keeps it so: a mouse click would raise it over the person's work,
so buttons are pressed with Enter. Prints one JSON line per artifact:
{"id", "status": ok|already|failed, "title", "detail"}, then closes the browser. The
claude.ai interface is read in French.
"""
import asyncio
import json
import sys

from patchright.async_api import async_playwright

BASE = "https://claude.ai/artifact/"


def emit(slug, status, title="", detail=""):
    print(json.dumps({"id": slug, "status": status, "title": title, "detail": detail}, ensure_ascii=False),
          flush=True)


async def minimized_page(b, cdp):
    context = b.contexts[0]
    if not context.pages:
        await cdp.send("Target.createTarget", {"url": "about:blank", "newWindow": True, "background": True})
    page = context.pages[0] if context.pages else await context.wait_for_event("page")
    session = await context.new_cdp_session(page)
    window = await session.send("Browser.getWindowForTarget")
    await session.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": "minimized"}})
    return page


async def press(locator, timeout=8000):
    await locator.press("Enter", timeout=timeout)


def button_or_link(page, name):
    """The control itself, not the text in it: Enter goes to what holds the focus."""
    return page.get_by_role("button", name=name).or_(page.get_by_role("link", name=name)).first


async def signed_in_as(page):
    await page.goto("https://claude.ai/"); await asyncio.sleep(4)
    return await page.evaluate(
        "async () => { const r = await fetch('/api/account'); return r.ok ? (await r.json()).email_address : null }")


async def share_button(page):
    """The visible one: a Claude Doc hides the page's button and shows its own, in the frame of the doc.
    « Partager… » becomes « Partagé. Partager, … » once the artifact is shared."""
    for _ in range(15):
        if (await page.title()).startswith("Page introuvable"):
            raise RuntimeError("page not found: deleted, or not of this account")
        for frame in page.frames:
            buttons = frame.locator('button[aria-label*="Partager"], button[aria-label^="Partagé"]')
            for i in range(await buttons.count()):
                if await buttons.nth(i).is_visible():
                    return buttons.nth(i)
        await asyncio.sleep(1)
    raise RuntimeError("no visible share button")


async def share_dialog(page):
    try:  # a "what's new" bubble also has role=dialog and sits on top
        await press(page.get_by_role("button", name="Compris"), 2000); await asyncio.sleep(1)
    except Exception:
        pass
    await press(await share_button(page)); await asyncio.sleep(2)
    return page.locator("[role=dialog]").filter(has_text="Personnes ayant accès").first


async def choose_editor(page, control):
    """Set this role list on « Éditeur ». The list follows the keyboard (aria-activedescendant): Enter on an
    option itself selects nothing, so Home goes to the first one, and is checked before Enter."""
    await press(control); await asyncio.sleep(1)
    await page.keyboard.press("Home"); await asyncio.sleep(0.5)
    active = await page.evaluate("""() => { const f = document.activeElement;
        const o = document.getElementById(f?.getAttribute('aria-activedescendant') || '') || f; return o?.innerText || '' }""")
    if not active.strip().startswith("Éditeur"):
        await page.keyboard.press("Escape")
        raise RuntimeError(f"« Éditeur » is not the first role of the list: {active.strip()[:40]!r}")
    await page.keyboard.press("Enter"); await asyncio.sleep(1.5)


def access_of(page, email):
    """The role list of a person already in the dialog; its label ends with the role."""
    return page.locator(f'[aria-label^="Accès pour {email}"]').first


async def role_of(page, email):
    try:
        label = await access_of(page, email).get_attribute("aria-label", timeout=5000)
    except Exception:
        return None
    return label.rsplit(",", 1)[-1].strip()


async def check_shared(page, email, slug):
    """What the page itself shows after a reload. A role it does not label (an invitation still waiting may
    not) was checked before sending; another role than editor is a failure."""
    await page.goto(BASE + slug); await asyncio.sleep(5)
    dialog = await share_dialog(page)
    role = await role_of(page, email)
    if email not in await dialog.inner_text() or role not in ("Éditeur", None):
        raise RuntimeError(f"shared as {role or 'nobody'}, « Éditeur » expected")


async def invite(page, email, slug):
    await page.goto(BASE + slug); await asyncio.sleep(6)
    title = await page.title()
    dialog = await share_dialog(page)
    if email in await dialog.inner_text():
        role = await role_of(page, email)
        if role == "Éditeur":
            return "already", title
        if role == "Aucun accès":  # its menu only offers « Supprimer »
            raise RuntimeError(f"{email} is listed with « Aucun accès »: remove it on the page, then share again")
        await choose_editor(page, access_of(page, email))
        if await role_of(page, email) != "Éditeur":
            raise RuntimeError(f"still {role or 'without a readable role'}, « Éditeur » expected")
    else:
        await dialog.get_by_placeholder("Ajoutez des adresses e-mail").first.fill(email, timeout=8000); await asyncio.sleep(1.5)
        await press(page.locator("[role=option]").filter(has_text="Inviter " + email).first); await asyncio.sleep(2)
        role = page.locator('button[role=combobox][aria-label^="Son accès"]')
        if "Éditeur" not in await role.inner_text(timeout=5000):
            await choose_editor(page, role)
            if "Éditeur" not in await role.inner_text(timeout=5000):
                raise RuntimeError("the role did not change to « Éditeur »: invitation not sent")
        await press(page.locator(f'button[aria-label="Envoyer une invitation à {email}"]'))
        await asyncio.sleep(3)
    await check_shared(page, email, slug)
    return "ok", title


async def settled_title(page, slug):
    """The artifact's title once its page is up: the invitation page may take a while to show."""
    await page.goto(BASE + slug); await asyncio.sleep(7)
    for _ in range(8):
        title = await page.title()
        if title and title != "Claude":
            return title
        await asyncio.sleep(1)
    return title


def is_open(title):
    """The artifact itself, not the sign-in, invitation or not-found page."""
    return bool(title) and title != "Claude" and not title.startswith(("Connexion", "Invitation", "Page introuvable"))


async def accept(page, slug):
    title = await settled_title(page, slug)
    if is_open(title):
        return "already", title
    if not title.startswith("Invitation"):
        raise RuntimeError(f"not the invitation page: {title}")
    await press(button_or_link(page, "Voir l’invitation")); await asyncio.sleep(5)
    await press(button_or_link(page, "Accepter et ouvrir"), 15000); await asyncio.sleep(8)
    title = await settled_title(page, slug)
    if not is_open(title):
        raise RuntimeError(f"still not open after accepting: {title}")
    return "ok", title


async def main(port, action, email, slugs):
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        cdp = await b.new_browser_cdp_session()
        try:
            page = await minimized_page(b, cdp)
            me = await signed_in_as(page)
            expected_ok = (me == email) if action == "accept" else bool(me)
            if not expected_ok:
                why = f"window signed in as {me or 'nobody'}" + (f", {email} expected" if action == "accept" else "")
                for slug in slugs:
                    emit(slug, "failed", detail=why)
                return
            for slug in slugs:
                try:
                    status, title = await (invite(page, email, slug) if action == "invite" else accept(page, slug))
                    emit(slug, status, title)
                except Exception as error:
                    emit(slug, "failed", detail=f"{action}: {str(error).splitlines()[0][:150]}")
        finally:
            await cdp.send("Browser.close")


if __name__ == "__main__":
    port, action, email, *slugs = sys.argv[1:]
    if action not in ("invite", "accept"):
        raise SystemExit(f"unknown action: {action}")
    asyncio.run(main(port, action, email, slugs))
