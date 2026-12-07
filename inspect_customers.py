import sys
sys.path.insert(0, r"d:\ai_engineering\WRENNON\system\wrennon_oracle\backend")
from app.db.session import SessionLocal
from app.db.models import Customer, Order, Conversation
import sqlite3

con = sqlite3.connect(r"d:\ai_engineering\WRENNON\system\wrennon_oracle\backend\data\wrennon.db")
cur = con.cursor()

cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [r[0] for r in cur.fetchall()]
print("Tables:", tables)

if "customers" in tables:
    cur.execute("PRAGMA table_info(customers)")
    cols = [c[1] for c in cur.fetchall()]
    print("Customer columns:", cols)
    cur.execute("SELECT email, first_name, last_name, tenant_id FROM customers LIMIT 10")
    for r in cur.fetchall():
        print("  Customer:", r)

cur.execute("SELECT id, session_id, customer_email, tenant_id FROM conversations LIMIT 10")
for r in cur.fetchall():
    print("  Conv:", r)

con.close()
