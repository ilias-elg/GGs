"""
joincount.py - press Join, wait until the game has loaded, grab the player count, leave fast.
UI automation of the normal Roblox client only (screenshots + mouse/keyboard + closing the process).

Setup (once):   pip install mss opencv-python numpy pyautogui psutil requests pytesseract
                (OCR mode also needs Tesseract installed: https://github.com/UB-Mannheim/tesseract/wiki)

1) python joincount.py snip join      -> drag a box around the Join button, press Enter
2) python joincount.py snip loaded    -> (while IN a server) box around something that only shows once loaded
3) python joincount.py snip count     -> box around the whole player list (Esc menu > People)
   python joincount.py snip row_icon  -> box around ONE magnifier icon in that list (used to count rows)
4) edit config.json (webhook, mode, whether to press Tab)
5) paste the VIP code in the game yourself, then:  python joincount.py run
"""
import sys, json, time, os, re
import cv2, numpy as np, mss, pyautogui, psutil

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
DEFAULT_CFG = {
    "webhook_url": "",
    "press_tab_first": True,         # open the player list (open_key) before the screenshot
    "count_mode": "icons",           # "icons" = count the magnifier icon in Esc>People list ; "ocr" = read 7/12 ; "rows"
    "open_key": "esc",               # key that opens the player list (Roblox menu: esc, or tab)
    "after_open_ms": 150,
    "scroll_clicks": 3,              # mouse-wheel notches per step; must move LESS than the visible list height
    "scroll_wait_ms": 60,            # wait after each scroll before the screenshot
    "max_pages": 14,                 # 60 players ~ 10 pages at 6 rows each
    "row_height_px": 68,             # height of one player row in the Esc menu
    "match_threshold": 0.85,
    "load_timeout_s": 60,
    "poll_ms": 40,
    "countdown_s": 3,
    "process_name": "RobloxPlayerBeta.exe",
}

def cfg():
    if not os.path.exists(CFG_PATH):
        json.dump(DEFAULT_CFG, open(CFG_PATH, "w"), indent=2)
    return {**DEFAULT_CFG, **json.load(open(CFG_PATH))}

def grab(sct, region=None):
    mon = sct.monitors[1] if region is None else {"left": region[0], "top": region[1], "width": region[2], "height": region[3]}
    return cv2.cvtColor(np.array(sct.grab(mon)), cv2.COLOR_BGRA2BGR)

def snip(name):
    print("Switch to the game. Capturing in 5s..."); time.sleep(5)
    with mss.mss() as sct:
        img = grab(sct)
    x, y, w, h = cv2.selectROI("drag a box, press Enter", img, False)
    cv2.destroyAllWindows()
    if w == 0: return print("cancelled")
    cv2.imwrite(os.path.join(HERE, f"{name}.png"), img[y:y+h, x:x+w])
    json.dump({"x": int(x), "y": int(y), "w": int(w), "h": int(h)}, open(os.path.join(HERE, f"{name}.json"), "w"))
    print(f"saved {name}.png / {name}.json")

def find(sct, name, thr):
    tpl = cv2.imread(os.path.join(HERE, f"{name}.png"))
    res = cv2.matchTemplate(grab(sct), tpl, cv2.TM_CCOEFF_NORMED)
    _, mx, _, loc = cv2.minMaxLoc(res)
    return (loc[0] + tpl.shape[1] // 2, loc[1] + tpl.shape[0] // 2) if mx >= thr else None

def kill(proc):
    for p in psutil.process_iter(["name"]):
        if p.info["name"] == proc:
            try: p.kill()
            except Exception: pass

def count_pages(frames, c):
    """Count unique player rows across overlapping scrolled screenshots (dedupe rows by their avatar+name crop)."""
    tpl = cv2.imread(os.path.join(HERE, "row_icon.png")); rh = c["row_height_px"]; seen = []
    for img in frames:
        res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
        ys, last = [], -999
        for y in sorted(np.where(res >= c["match_threshold"])[0]):
            if y - last > rh // 2: ys.append(y + tpl.shape[0] // 2)
            last = y
        for cy in ys:
            top, bot = max(0, cy - rh // 2 + 8), min(img.shape[0], cy + rh // 2 - 8)
            crop = img[top:bot, : int(img.shape[1] * 0.45)]
            if crop.shape[0] < rh - 24: continue            # row cut off by the list edge
            crop = cv2.resize(crop[:rh - 24], (96, 24)).astype(np.float32)
            if not any(np.abs(crop - o).mean() < 6 for o in seen): seen.append(crop)
    return len(seen)

def read_count(img, c):
    if c["count_mode"] == "icons":   # every row (incl. yours) has the same magnifier button
        tpl = cv2.imread(os.path.join(HERE, "row_icon.png"))
        res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
        ys = sorted(np.where(res >= c["match_threshold"])[0])
        rows, last = 0, -999
        for y in ys:
            if y - last > tpl.shape[0] // 2: rows += 1
            last = y
        return rows
    if c["count_mode"] == "rows":
        return max(1, round(img.shape[0] / c["row_height_px"]))
    import pytesseract
    g = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), None, fx=3, fy=3)
    txt = pytesseract.image_to_string(g, config="--psm 7 -c tessedit_char_whitelist=0123456789/")
    m = re.search(r"(\d+)\s*/\s*(\d+)", txt)
    return f"{m.group(1)}/{m.group(2)}" if m else f"unreadable ({txt.strip()!r})"

def run():
    c = cfg(); pyautogui.PAUSE = 0
    reg = json.load(open(os.path.join(HERE, "count.json")))
    creg = (reg["x"], reg["y"], reg["w"], reg["h"])
    print(f"Starting in {c['countdown_s']}s - don't touch the mouse"); time.sleep(c["countdown_s"])
    with mss.mss() as sct:
        pos = find(sct, "join", c["match_threshold"])
        if not pos: return print("Join button not found on screen")
        t0 = time.perf_counter(); pyautogui.click(*pos)
        while not find(sct, "loaded", c["match_threshold"]):          # wait for the in-server marker
            if time.perf_counter() - t0 > c["load_timeout_s"]:
                kill(c["process_name"]); return print("timed out waiting for load")
            time.sleep(c["poll_ms"] / 1000)
        t_in = time.perf_counter()
        if c["press_tab_first"]:
            pyautogui.press(c["open_key"]); time.sleep(c["after_open_ms"] / 1000)
        frames = [grab(sct, creg)]
        if c["count_mode"] == "icons":                                 # scroll the list, grab each page
            pyautogui.moveTo(creg[0] + creg[2] // 2, creg[1] + creg[3] // 2)
            for _ in range(c["max_pages"]):
                pyautogui.scroll(-c["scroll_clicks"]); time.sleep(c["scroll_wait_ms"] / 1000)
                frames.append(grab(sct, creg))
                if np.abs(frames[-1].astype(int) - frames[-2].astype(int)).mean() < 1: break   # hit the bottom
        kill(c["process_name"]); t_out = time.perf_counter()
    count = count_pages(frames, c) if c["count_mode"] == "icons" else read_count(frames[0], c)                                        # processing happens AFTER leaving
    print(f"count={count} | load {t_in-t0:.1f}s | in-server {t_out-t_in:.2f}s")
    if c["webhook_url"]:
        import requests
        requests.post(c["webhook_url"], json={"content": f"Server player count: **{count}**"}, timeout=10)

if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["snip"] and len(a) == 2: snip(a[1])
    elif a[:1] == ["run"]: run()
    else: print(__doc__)
