import sqlite3, shutil, os

src = r"C:\Users\User\AppData\Local\Google\Chrome\User Data\Default\History"
dst = r"d:\ai_engineering\WRENNON\system\wrennon_1\history_copy"

try:
    shutil.copy2(src, dst)
    con = sqlite3.connect(dst)
    cur = con.cursor()
    cur.execute("SELECT url, title, datetime(last_visit_time/1000000-11644473600, 'unixepoch') as vt FROM urls WHERE url LIKE '%localhost%' ORDER BY last_visit_time DESC LIMIT 15")
    for r in cur.fetchall():
        print(r)
    con.close()
    os.remove(dst)
except Exception as e:
    print("Error reading history:", e)
