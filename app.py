from flask import Flask, render_template, redirect, url_for, request, session, flash, abort, jsonify
import sqlite3, os, datetime
from datetime import timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)

# --- Session / cookie hardening ---
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or os.urandom(32)
app.config["SESSION_PERMANENT"] = False
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=1)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("SESSION_COOKIE_SECURE", "0") == "1")

DB_NAME = "auction.db"
UPLOAD_FOLDER = "static/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER


# -------------------- DB helpers --------------------
def get_db():
    con = sqlite3.connect(DB_NAME)
    con.row_factory = sqlite3.Row  # dict-like rows
    return con


def _add_column_if_missing(cur, table, column, coltype_default_sql):
    """Try to add columns if they don't exist. Ignore duplicates gracefully."""
    try:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype_default_sql}")
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e).lower():
            raise


def init_db():
    with get_db() as con:
        cur = con.cursor()
        # Users
        cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE,
            email TEXT UNIQUE,
            password TEXT,
            role TEXT
        )""")
        # Auctions
        cur.execute("""
        CREATE TABLE IF NOT EXISTS auctions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seller_id INTEGER,
            title TEXT,
            description TEXT,
            min_price REAL,
            image TEXT,
            start_time TEXT,
            end_time TEXT,
            winner_id INTEGER,
            winner_amount REAL,
            closed INTEGER DEFAULT 0,
            FOREIGN KEY(seller_id) REFERENCES users(id)
        )""")
        # Bids
        cur.execute("""
        CREATE TABLE IF NOT EXISTS bids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            auction_id INTEGER,
            bidder_id INTEGER,
            amount REAL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(auction_id) REFERENCES auctions(id),
            FOREIGN KEY(bidder_id) REFERENCES users(id)
        )""")
        # Messages
        cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            is_read INTEGER DEFAULT 0,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(sender_id) REFERENCES users(id),
            FOREIGN KEY(receiver_id) REFERENCES users(id)
        )""")
        # Notifications
        cur.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            type TEXT NOT NULL,          -- e.g., 'bid', 'win'
            ref_id INTEGER,              -- e.g., auction_id
            message TEXT NOT NULL,
            is_read INTEGER DEFAULT 0,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )""")

        # Backfill (idempotent) if table existed without these cols
        _add_column_if_missing(cur, "auctions", "winner_id", "INTEGER")
        _add_column_if_missing(cur, "auctions", "winner_amount", "REAL")
        _add_column_if_missing(cur, "auctions", "closed", "INTEGER DEFAULT 0")

        con.commit()


init_db()


# -------- No-cache headers (prevents ghost header after logout/back button) ------
@app.after_request
def add_no_cache_headers(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# -------------------- Utilities --------------------
def require_login():
    if not session.get("user_id"):
        flash("Please login first.")
        return False
    return True


def unread_counts(user_id):
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT COUNT(*) AS c FROM messages WHERE receiver_id=? AND is_read=0", (user_id,))
        msg_unread = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM notifications WHERE user_id=? AND is_read=0", (user_id,))
        notif_unread = cur.fetchone()["c"]
    return msg_unread, notif_unread


def parse_dt(value: str) -> datetime.datetime:
    """
    Accepts typical HTML <input type='datetime-local'> (YYYY-MM-DDTHH:MM)
    or ISO strings. Returns naive datetime in local time.
    """
    if not value:
        raise ValueError("empty datetime")
    try:
        return datetime.datetime.fromisoformat(value)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(value, fmt)
            except ValueError:
                continue
        raise


def seconds_until(end_time_str: str) -> int:
    """Return seconds from now until end_time (never negative)."""
    try:
        end_dt = parse_dt(end_time_str)
        now = datetime.datetime.now()
        delta = (end_dt - now).total_seconds()
        return int(delta) if delta > 0 else 0
    except Exception:
        return 0


def is_auction_ended(auction_row) -> bool:
    # auction_row can be sqlite3.Row or dict
    end_time = auction_row["end_time"]
    try:
        return seconds_until(end_time) <= 0
    except Exception:
        return True


def ensure_seller_owns_auction(auction_id: int, seller_id: int):
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT * FROM auctions WHERE id=?", (auction_id,))
        auction = cur.fetchone()
    if not auction:
        abort(404)
    if auction["seller_id"] != seller_id:
        abort(403)
    return auction


def add_timer_fields(row):
    """
    Convert sqlite Row -> dict and add:
      - seconds_left (int)
      - end_iso (str) normalized ISO for JS Date()
      - is_ended (bool) for templates
    """
    d = dict(row)
    d["seconds_left"] = seconds_until(d.get("end_time") or "")
    d["is_ended"] = (d["seconds_left"] == 0)
    try:
        end_dt = parse_dt(d.get("end_time") or "")
        d["end_iso"] = end_dt.replace(microsecond=0).isoformat()
    except Exception:
        d["end_iso"] = ""
    return d


def get_highest_bid_row(con, auction_id):
    """
    Returns Row with: amount, bidder_id, username (or None if no bids)
    """
    cur = con.cursor()
    cur.execute("""
        SELECT b.amount, b.bidder_id, u.username
        FROM bids b
        JOIN users u ON u.id=b.bidder_id
        WHERE b.auction_id=?
        ORDER BY b.amount DESC, b.timestamp ASC
        LIMIT 1
    """, (auction_id,))
    return cur.fetchone()


def finalize_auction_if_needed(auction_row):
    """
    If auction ended and not closed, lock in the winner (highest bid).
    Sets auctions.closed=1, winner_id, winner_amount.
    Sends notifications to seller and winner (if any).
    """
    if not auction_row:
        return

    closed_val = int(auction_row["closed"] or 0)
    if closed_val == 1:
        return  # already finalized

    if not is_auction_ended(auction_row):
        return  # not ended yet

    a_id = auction_row["id"]
    seller_id = auction_row["seller_id"]
    title = auction_row["title"]

    with get_db() as con:
        top = get_highest_bid_row(con, a_id)
        cur = con.cursor()
        if top:
            cur.execute(
                "UPDATE auctions SET winner_id=?, winner_amount=?, closed=1 WHERE id=?",
                (top["bidder_id"], top["amount"], a_id)
            )
            # Notify seller and winner
            cur.execute("""
                INSERT INTO notifications (user_id, type, ref_id, message)
                VALUES (?, 'win', ?, ?)
            """, (seller_id, a_id, f"'{title}' ended. Winner: @{top['username']} for ₹{top['amount']}"))
            cur.execute("""
                INSERT INTO notifications (user_id, type, ref_id, message)
                VALUES (?, 'win', ?, ?)
            """, (top["bidder_id"], a_id, f"Congrats! You won '{title}' for ₹{top['amount']}"))
        else:
            # No bids: just close
            cur.execute("UPDATE auctions SET closed=1 WHERE id=?", (a_id,))
            cur.execute("""
                INSERT INTO notifications (user_id, type, ref_id, message)
                VALUES (?, 'win', ?, ?)
            """, (seller_id, a_id, f"'{title}' ended with no bids."))
        con.commit()


# Make unread counts available in all templates (e.g., navbar badges)
@app.context_processor
def inject_counts():
    if "user_id" in session:
        msg_unread, notif_unread = unread_counts(session["user_id"])
        return dict(msg_unread=msg_unread, notif_unread=notif_unread)
    return dict(msg_unread=0, notif_unread=0)


# -------------------- Routes --------------------
@app.route("/")
def index():
    # Load auctions with seller and winner info
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   u.username AS seller_name,
                   u.username AS seller_username,
                   IFNULL((SELECT MAX(b.amount) FROM bids b WHERE b.auction_id=a.id), a.min_price) AS highest_bid,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            JOIN users u ON a.seller_id=u.id
            LEFT JOIN users w ON w.id=a.winner_id
            ORDER BY a.id DESC
        """)
        rows = cur.fetchall()

    # Auto-finalize any ended auctions
    for r in rows:
        if is_auction_ended(r) and int((r["closed"] or 0)) == 0:
            finalize_auction_if_needed(r)

    # Refresh after potential finalization so winner shows correctly
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   u.username AS seller_name,
                   u.username AS seller_username,
                   IFNULL((SELECT MAX(b.amount) FROM bids b WHERE b.auction_id=a.id), a.min_price) AS highest_bid,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            JOIN users u ON a.seller_id=u.id
            LEFT JOIN users w ON w.id=a.winner_id
            ORDER BY a.id DESC
        """)
        rows = cur.fetchall()

    auctions = [add_timer_fields(r) for r in rows]
    return render_template("index.html", auctions=auctions)


# ---------- AUTH ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form["username"].strip()
        email = request.form["email"].strip()
        password = request.form["password"]
        role = request.form["role"]

        if role not in ("seller", "bidder", "admin"):
            flash("⚠️ Invalid role.")
            return render_template("register.html")

        if not username or not email or not password:
            flash("⚠️ All fields are required.")
            return render_template("register.html")

        hashed_pw = generate_password_hash(password)

        try:
            with get_db() as con:
                cur = con.cursor()
                cur.execute(
                    "INSERT INTO users (username, email, password, role) VALUES (?, ?, ?, ?)",
                    (username, email, hashed_pw, role)
                )
                con.commit()
            flash("✅ Registration successful, please login!")
            return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            flash("⚠️ Username or Email already exists!")
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]

        with get_db() as con:
            cur = con.cursor()
            cur.execute("SELECT * FROM users WHERE username=?", (username,))
            user = cur.fetchone()

        if user and check_password_hash(user["password"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["role"] = user["role"]
            flash("✅ Logged in successfully!")

            if user["role"] == "seller":
                return redirect(url_for("dashboard_seller"))
            elif user["role"] == "bidder":
                return redirect(url_for("dashboard_bidder"))
            elif user["role"] == "admin":
                return redirect(url_for("dashboard_admin"))
        else:
            flash("❌ Invalid credentials!")
    return render_template("login.html")


@app.route("/logout")
def logout():
    # Clear everything in the session to avoid ghost users
    session.clear()
    flash("✅ Logged out successfully!")
    resp = redirect(url_for("index", logged_out=1))
    # Also drop the cookie explicitly
    resp.delete_cookie(app.config.get("SESSION_COOKIE_NAME", "session"))
    return resp


# ---------- SELLER ----------
@app.route("/dashboard_seller")
def dashboard_seller():
    if not require_login() or session.get("role") != "seller":
        return redirect(url_for("login"))

    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   IFNULL( (SELECT MAX(b.amount)
                            FROM bids b
                            WHERE b.auction_id = a.id), 0 ) AS highest_bid,
                   (
                     SELECT u.username
                     FROM bids b2
                     JOIN users u ON u.id = b2.bidder_id
                     WHERE b2.auction_id = a.id
                     ORDER BY b2.amount DESC, b2.timestamp ASC
                     LIMIT 1
                   ) AS highest_bidder,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            LEFT JOIN users w ON w.id = a.winner_id
            WHERE a.seller_id=?
            ORDER BY a.id DESC
        """, (session["user_id"],))
        rows = cur.fetchall()

    # Auto-finalize ended auctions that aren't closed yet
    for r in rows:
        if is_auction_ended(r) and int((r["closed"] or 0)) == 0:
            finalize_auction_if_needed(r)

    # Refresh after potential finalization
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   IFNULL( (SELECT MAX(b.amount)
                            FROM bids b
                            WHERE b.auction_id = a.id), 0 ) AS highest_bid,
                   (
                     SELECT u.username
                     FROM bids b2
                     JOIN users u ON u.id = b2.bidder_id
                     WHERE b2.auction_id = a.id
                     ORDER BY b2.amount DESC, b2.timestamp ASC
                     LIMIT 1
                   ) AS highest_bidder,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            LEFT JOIN users w ON w.id = a.winner_id
            WHERE a.seller_id=?
            ORDER BY a.id DESC
        """, (session["user_id"],))
        rows = cur.fetchall()

    auctions = [add_timer_fields(r) for r in rows]
    return render_template("dashboard_seller.html", auctions=auctions)


@app.route("/create_auction", methods=["GET", "POST"])
def create_auction():
    if not require_login() or session.get("role") != "seller":
        return redirect(url_for("login"))

    if request.method == "POST":
        title = request.form["title"].strip()
        desc = request.form["description"].strip()
        min_price_raw = request.form["min_price"].strip()
        start_raw = request.form["start_time"].strip()
        end_raw = request.form["end_time"].strip()

        try:
            min_price = float(min_price_raw)
            if min_price < 0:
                raise ValueError
        except ValueError:
            flash("⚠️ Minimum price must be a positive number.")
            return redirect(url_for("create_auction"))

        try:
            start_dt = parse_dt(start_raw)
            end_dt = parse_dt(end_raw)
        except ValueError:
            flash("⚠️ Invalid date/time format.")
            return redirect(url_for("create_auction"))

        if start_dt >= end_dt:
            flash("⚠️ End time must be after start time!")
            return redirect(url_for("create_auction"))

        image_file = request.files.get("image")
        filename = "no_image.png"
        if image_file and image_file.filename:
            safe_name = secure_filename(image_file.filename)
            if not safe_name:
                safe_name = f"img_{int(datetime.datetime.now().timestamp())}.dat"
            save_path = os.path.join(app.config["UPLOAD_FOLDER"], safe_name)
            image_file.save(save_path)
            filename = safe_name

        with get_db() as con:
            cur = con.cursor()
            cur.execute("""
                INSERT INTO auctions (seller_id, title, description, min_price, image, start_time, end_time)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (session["user_id"], title, desc, min_price, filename,
                  start_dt.isoformat(timespec="minutes"),
                  end_dt.isoformat(timespec="minutes")))
            con.commit()
        flash("✅ Auction created successfully!")
        return redirect(url_for("dashboard_seller"))

    return render_template("create_auction.html")


@app.route("/view_bids/<int:auction_id>")
def view_bids(auction_id):
    if not require_login() or session.get("role") != "seller":
        return redirect(url_for("login"))

    auction = ensure_seller_owns_auction(auction_id, session["user_id"])

    # Auto-finalize if ended and not closed
    finalize_auction_if_needed(auction)
    # Reload latest state
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT * FROM auctions WHERE id=?", (auction_id,))
        auction = cur.fetchone()

    a = add_timer_fields(auction)

    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT b.amount, b.timestamp, u.username AS bidder_name, u.id AS bidder_id
            FROM bids b
            JOIN users u ON u.id = b.bidder_id
            WHERE b.auction_id=?
            ORDER BY b.amount DESC, b.timestamp ASC
        """, (auction_id,))
        bids = cur.fetchall()
        cur.execute("SELECT MAX(amount) AS max_amt FROM bids WHERE auction_id=?", (auction_id,))
        row = cur.fetchone()
        highest = row["max_amt"] if row and row["max_amt"] is not None else None

        cur.execute("SELECT u.username FROM users u WHERE u.id = (SELECT winner_id FROM auctions WHERE id=?)",
                    (auction_id,))
        w_row = cur.fetchone()
        winner_username = w_row["username"] if w_row else None

    ended = is_auction_ended(auction)
    return render_template("view_bids.html",
                           auction=a,
                           bids=bids,
                           highest=highest,
                           ended=ended,
                           winner_username=winner_username,
                           winner_amount=auction["winner_amount"])


# ---------- BIDDER ----------
@app.route("/dashboard_bidder")
def dashboard_bidder():
    if not require_login() or session.get("role") != "bidder":
        return redirect(url_for("login"))

    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   u.username AS seller_name,
                   u.username AS seller_username,
                   IFNULL( (SELECT MAX(b.amount) FROM bids b WHERE b.auction_id = a.id), a.min_price ) AS highest_bid,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            JOIN users u ON a.seller_id=u.id
            LEFT JOIN users w ON w.id = a.winner_id
            ORDER BY a.id DESC
        """)
        rows = cur.fetchall()

    # Auto-finalize ended auctions visible to bidders as well
    for r in rows:
        if is_auction_ended(r) and int((r["closed"] or 0)) == 0:
            finalize_auction_if_needed(r)

    # Refresh after potential finalization
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   u.username AS seller_name,
                   u.username AS seller_username,
                   IFNULL( (SELECT MAX(b.amount) FROM bids b WHERE b.auction_id = a.id), a.min_price ) AS highest_bid,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            JOIN users u ON a.seller_id=u.id
            LEFT JOIN users w ON w.id = a.winner_id
            ORDER BY a.id DESC
        """)
        rows = cur.fetchall()

    auctions = [add_timer_fields(r) for r in rows]
    return render_template("dashboard_bidder.html", auctions=auctions)


@app.route("/auction/<int:auction_id>", methods=["GET", "POST"])
def auction_detail(auction_id):
    if not require_login() or session.get("role") != "bidder":
        return redirect(url_for("login"))

    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*, u.username AS seller_name, u.username AS seller_username, u.id AS seller_id,
                   w.username AS winner_username, w.username AS winner_name
            FROM auctions a
            JOIN users u ON a.seller_id=u.id
            LEFT JOIN users w ON w.id = a.winner_id
            WHERE a.id=?
        """, (auction_id,))
        auction = cur.fetchone()

        if not auction:
            flash("⚠️ Auction not found!")
            return redirect(url_for("dashboard_bidder"))

        # Auto-finalize if needed
        finalize_auction_if_needed(auction)

        # Re-fetch after possible finalize
        cur.execute("""
            SELECT a.*, u.username AS seller_name, u.username AS seller_username, u.id AS seller_id,
                   w.username AS winner_username, w.username AS winner_name
            FROM auctions a
            JOIN users u ON a.seller_id=u.id
            LEFT JOIN users w ON w.id = a.winner_id
            WHERE a.id=?
        """, (auction_id,))
        auction = cur.fetchone()

        cur.execute("SELECT amount FROM bids WHERE auction_id=? ORDER BY amount DESC LIMIT 1", (auction_id,))
        highest_bid = cur.fetchone()
        highest = auction["min_price"] if not highest_bid else highest_bid["amount"]

        if request.method == "POST":
            if is_auction_ended(auction):
                flash("⚠️ Auction has already ended!")
                return redirect(url_for("auction_detail", auction_id=auction_id))
            try:
                amount = float(request.form["amount"])
            except ValueError:
                flash("⚠️ Invalid bid amount.")
                return redirect(url_for("auction_detail", auction_id=auction_id))

            if amount > float(highest):
                cur.execute(
                    "INSERT INTO bids (auction_id, bidder_id, amount) VALUES (?, ?, ?)",
                    (auction_id, session["user_id"], amount),
                )
                cur.execute("""
                    INSERT INTO notifications (user_id, type, ref_id, message)
                    VALUES (?, 'bid', ?, ?)
                """, (auction["seller_id"], auction_id,
                      f"New bid ₹{amount} on '{auction['title']}' by @{session['username']}"))
                con.commit()
                flash("✅ Bid placed successfully!")
            else:
                flash("⚠️ Bid must be higher than current highest bid!")
            return redirect(url_for("auction_detail", auction_id=auction_id))

    a = add_timer_fields(auction)
    return render_template("auction_detail.html",
                           auction=a,
                           highest=highest,
                           winner_username=auction["winner_username"],
                           winner_amount=auction["winner_amount"],
                           )


# ---------- MESSAGING ----------
@app.route("/inbox")
def inbox():
    if not require_login():
        return redirect(url_for("login"))

    my_id = session["user_id"]
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT
                peer.id AS peer_id,
                peer.username AS peer_name,
                MAX(m.timestamp) AS last_time,
                SUM(CASE WHEN m.receiver_id=? AND m.is_read=0 THEN 1 ELSE 0 END) AS unread
            FROM messages m
            JOIN users me   ON (me.id=? AND (m.sender_id=me.id OR m.receiver_id=me.id))
            JOIN users peer ON (peer.id = CASE WHEN m.sender_id=me.id THEN m.receiver_id ELSE m.sender_id END)
            GROUP BY peer.id, peer.username
            ORDER BY last_time DESC
        """, (my_id, my_id))
        threads = cur.fetchall()

    return render_template("inbox.html", threads=threads)


@app.route("/messages/<username>", methods=["GET", "POST"])
def messages(username):
    if not require_login():
        return redirect(url_for("login"))

    my_id = session["user_id"]
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT * FROM users WHERE username=?", (username,))
        other = cur.fetchone()
        if not other:
            flash("⚠️ User not found!")
            return redirect(url_for("inbox"))

        other_id = other["id"]

        if request.method == "POST":
            content = request.form["content"].strip()
            if content:
                cur.execute("INSERT INTO messages (sender_id, receiver_id, content) VALUES (?, ?, ?)",
                            (my_id, other_id, content))
                con.commit()

        cur.execute("""
            UPDATE messages SET is_read=1
            WHERE sender_id=? AND receiver_id=? AND is_read=0
        """, (other_id, my_id))
        con.commit()

        cur.execute("""
            SELECT u.username AS sender, m.content, m.timestamp AS time
            FROM messages m
            JOIN users u ON u.id=m.sender_id
            WHERE (m.sender_id=? AND m.receiver_id=?)
               OR (m.sender_id=? AND m.receiver_id=?)
            ORDER BY m.timestamp ASC
        """, (my_id, other_id, other_id, my_id))
        msgs = cur.fetchall()

    return render_template("messages.html", msgs=msgs, receiver=other["username"])


# ---------- NOTIFICATIONS ----------
@app.route("/notifications")
def notifications():
    if not require_login():
        return redirect(url_for("login"))

    my_id = session["user_id"]
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT * FROM notifications
            WHERE user_id=?
            ORDER BY timestamp DESC
        """, (my_id,))
        items = cur.fetchall()
    return render_template("notifications.html", items=items)


@app.route("/notifications/read_all", methods=["POST"])
def notifications_read_all():
    if not require_login():
        return redirect(url_for("login"))
    with get_db() as con:
        cur = con.cursor()
        cur.execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (session["user_id"],))
        con.commit()
    flash("✅ Notifications marked as read.")
    return redirect(url_for("notifications"))


@app.route("/notifications/read/<int:notif_id>", methods=["POST"])
def notifications_read(notif_id):
    if not require_login():
        return redirect(url_for("login"))
    with get_db() as con:
        cur = con.cursor()
        cur.execute("UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?",
                    (notif_id, session["user_id"]))
        con.commit()
    return redirect(url_for("notifications"))


# ---------- ADMIN ----------
@app.route("/dashboard_admin")
def dashboard_admin():
    if not require_login() or session.get("role") != "admin":
        return redirect(url_for("login"))

    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT * FROM users ORDER BY id DESC")
        users = cur.fetchall()
        cur.execute("""
            SELECT a.*,
                   u.username AS seller_name,
                   u.username AS seller_username,
                   IFNULL((SELECT MAX(b.amount) FROM bids b WHERE b.auction_id=a.id), 0) AS highest_bid,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            JOIN users u ON u.id=a.seller_id
            LEFT JOIN users w ON w.id=a.winner_id
            ORDER BY a.id DESC
        """)
        auctions_rows = cur.fetchall()
        cur.execute("""
            SELECT b.*, a.title AS auction_title, u.username AS bidder_name
            FROM bids b
            JOIN auctions a ON a.id=b.auction_id
            JOIN users u ON u.id=b.bidder_id
            ORDER BY b.timestamp DESC
        """)
        bids = cur.fetchall()

    # Auto-finalize any ended auctions
    for r in auctions_rows:
        if is_auction_ended(r) and int((r["closed"] or 0)) == 0:
            finalize_auction_if_needed(r)

    # Refresh after possible finalize
    with get_db() as con:
        cur = con.cursor()
        cur.execute("""
            SELECT a.*,
                   u.username AS seller_name,
                   u.username AS seller_username,
                   IFNULL((SELECT MAX(b.amount) FROM bids b WHERE b.auction_id=a.id), 0) AS highest_bid,
                   w.username AS winner_username,
                   w.username AS winner_name
            FROM auctions a
            JOIN users u ON u.id=a.seller_id
            LEFT JOIN users w ON w.id=a.winner_id
            ORDER BY a.id DESC
        """)
        auctions_rows = cur.fetchall()

    auctions = [add_timer_fields(r) for r in auctions_rows]
    return render_template("dashboard_admin.html", users=users, auctions=auctions, bids=bids)


# --- Optional: JSON endpoint for polling countdown ---
@app.route("/api/auction_remaining/<int:auction_id>")
def api_auction_remaining(auction_id):
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT end_time FROM auctions WHERE id=?", (auction_id,))
        row = cur.fetchone()
    if not row:
        return jsonify({"ok": False, "seconds_left": 0}), 404
    return jsonify({"ok": True, "seconds_left": seconds_until(row["end_time"])})


if __name__ == "__main__":
    app.run(debug=True)
