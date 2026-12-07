import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            headless=True
        )
        page = await browser.new_page(viewport={"width": 1440, "height": 900})
        
        console_msgs = []
        page.on("console", lambda msg: console_msgs.append(f"[{msg.type}] {msg.text}"))
        page.on("pageerror", lambda err: console_msgs.append(f"[PAGE ERROR] {err}"))
        
        failed_requests = []
        page.on("requestfailed", lambda req: failed_requests.append(f"FAILED: {req.url} - {req.failure}"))
        page.on("response", lambda resp: failed_requests.append(f"STATUS {resp.status}: {resp.url}") if resp.status >= 400 else None)
        
        try:
            print("Navigating to http://localhost:8001/index.html#conversations...")
            resp = await page.goto("http://localhost:8001/index.html#conversations", wait_until="networkidle", timeout=5000)
            print("Response status:", resp.status if resp else "None")
        except Exception as e:
            print("Navigation error:", e)
            
        await page.wait_for_timeout(1000)
        
        print("\n=== CONSOLE MESSAGES ===")
        for m in console_msgs:
            print(m)
            
        print("\n=== FAILED REQUESTS ===")
        for fr in failed_requests:
            print(fr)
            
        # Check DOM state
        dom_info = await page.evaluate("""() => {
            return {
                title: document.title,
                bodyHtml: document.body.innerHTML.substring(0, 500),
                dashboardClass: document.getElementById('dashboard')?.className,
                loginClass: document.getElementById('login-screen')?.className,
                loginDisplay: document.getElementById('login-screen')?.style.display,
                antiFlash: document.getElementById('anti-flash-style')?.innerHTML,
            };
        }""")
        print("\n=== DOM INFO ===")
        import pprint
        pprint.pprint(dom_info)
        
        screenshot_path = r"d:\ai_engineering\WRENNON\system\wrennon_1\oracle_test.png"
        await page.screenshot(path=screenshot_path)
        print("Saved screenshot to:", screenshot_path)
        
        await browser.close()

asyncio.run(main())
