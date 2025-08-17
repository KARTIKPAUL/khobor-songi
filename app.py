import os
import datetime
from bson import ObjectId
from flask import (
    Flask, render_template, request, redirect,
    url_for, flash, send_from_directory, abort
)
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from pymongo import MongoClient
from flask_login import (
    LoginManager, UserMixin, login_user,
    login_required, logout_user, current_user
)
from dotenv import load_dotenv

# ----------------------
# Config & Setup
# ----------------------
load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-change-me")

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017/")
client = MongoClient(MONGO_URI)
db = client["twitter_clone"]
users = db["users"]
posts = db["posts"]

# Create helpful indexes (safe to call repeatedly)
users.create_index("username", unique=True)
users.create_index("email", unique=True)
posts.create_index([("created_at", -1)])

UPLOAD_FOLDER = os.path.join("static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
ALLOWED_MIME_PREFIX = "image/"
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB max upload

login_manager = LoginManager(app)
login_manager.login_view = "login"

# ----------------------
# User model adapter
# ----------------------
class User(UserMixin):
    def __init__(self, doc):
        self.id = str(doc["_id"])  # Flask-Login requires str id
        self.username = doc["username"]
        self.email = doc.get("email")

    @staticmethod
    def get(user_id):
        doc = users.find_one({"_id": ObjectId(user_id)})
        return User(doc) if doc else None

@login_manager.user_loader
def load_user(user_id):
    return User.get(user_id)

# ----------------------
# Helpers
# ----------------------

def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

# ----------------------
# Error handlers
# ----------------------
@app.errorhandler(413)
def too_large(_e):
    flash("Image too large (max 5 MB).", "error")
    return redirect(request.referrer or url_for("home"))

@app.errorhandler(404)
def not_found(_e):
    return render_template("base.html", **{"_body": "Not found"}), 404

# ----------------------
# Routes: Auth
# ----------------------
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not username or not email or not password:
            flash("All fields are required.", "error")
            return redirect(url_for("signup"))

        if users.find_one({"$or": [{"username": username}, {"email": email}] }):
            flash("Username or email already exists.", "error")
            return redirect(url_for("signup"))

        password_hash = generate_password_hash(password)
        res = users.insert_one({
            "username": username,
            "email": email,
            "password_hash": password_hash,
            "created_at": datetime.datetime.utcnow(),
        })
        user = User({"_id": res.inserted_id, "username": username, "email": email})
        login_user(user)
        flash("Welcome! Your account is ready.", "success")
        return redirect(url_for("home"))

    return render_template("auth_signup.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        login_id = request.form.get("login", "").strip()
        password = request.form.get("password", "")

        doc = users.find_one({"$or": [{"username": login_id}, {"email": login_id.lower()}]})
        if not doc or not check_password_hash(doc.get("password_hash", ""), password):
            flash("Invalid credentials.", "error")
            return redirect(url_for("login"))

        login_user(User(doc))
        flash("Logged in successfully.", "success")
        return redirect(url_for("home"))

    return render_template("auth_login.html")

@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("Logged out.", "info")
    return redirect(url_for("login"))

# ----------------------
# Routes: Feed & Posting
# ----------------------
@app.route("/", methods=["GET"]) 
@login_required
def home():
    feed = list(posts.find().sort("created_at", -1))
    return render_template("index.html", feed=feed)

@app.route("/post", methods=["POST"]) 
@login_required
def create_post():
    text = request.form.get("text", "").strip()
    image = request.files.get("image")

    image_filename = None
    if image and image.filename:
        if not allowed_file(image.filename) or not image.mimetype.startswith(ALLOWED_MIME_PREFIX):
            flash("Unsupported image type.", "error")
            return redirect(url_for("home"))
        safe = secure_filename(image.filename)
        image_filename = f"{datetime.datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}_{current_user.id}_{safe}"
        image.save(os.path.join(app.config["UPLOAD_FOLDER"], image_filename))

    if not text and not image_filename:
        flash("Say something or attach an image.", "error")
        return redirect(url_for("home"))

    posts.insert_one({
        "user_id": ObjectId(current_user.id),
        "username": current_user.username,
        "text": text,
        "image": image_filename,
        "likes": [],  # list of user_id strings
        "comments": [],  # list of {user_id, username, text, created_at}
        "created_at": datetime.datetime.utcnow(),
    })
    return redirect(url_for("home"))

# ----------------------
# Routes: Likes, Comments, Profiles, Delete
# ----------------------
@app.route("/like/<post_id>", methods=["POST"]) 
@login_required
def toggle_like(post_id):
    try:
        _id = ObjectId(post_id)
    except Exception:
        abort(404)

    post = posts.find_one({"_id": _id})
    if not post:
        abort(404)

    uid = current_user.id
    likes = set(post.get("likes", []))
    if uid in likes:
        likes.remove(uid)
    else:
        likes.add(uid)

    posts.update_one({"_id": _id}, {"$set": {"likes": list(likes)}})
    return redirect(request.referrer or url_for("home"))

@app.route("/comment/<post_id>", methods=["POST"]) 
@login_required
def add_comment(post_id):
    text = request.form.get("comment", "").strip()
    if not text:
        return redirect(request.referrer or url_for("home"))
    try:
        _id = ObjectId(post_id)
    except Exception:
        abort(404)

    comment_doc = {
        "user_id": ObjectId(current_user.id),
        "username": current_user.username,
        "text": text,
        "created_at": datetime.datetime.utcnow(),
    }
    posts.update_one({"_id": _id}, {"$push": {"comments": comment_doc}})
    return redirect(request.referrer or url_for("home"))

@app.route("/delete/<post_id>", methods=["POST"]) 
@login_required
def delete_post(post_id):
    try:
        _id = ObjectId(post_id)
    except Exception:
        abort(404)
    post = posts.find_one({"_id": _id})
    if not post:
        abort(404)
    if str(post.get("user_id")) != current_user.id:
        abort(403)

    # remove image file if exists
    img = post.get("image")
    if img:
        try:
            os.remove(os.path.join(app.config["UPLOAD_FOLDER"], img))
        except OSError:
            pass

    posts.delete_one({"_id": _id})
    flash("Post deleted.", "info")
    return redirect(request.referrer or url_for("home"))

@app.route("/u/<username>")
@login_required
def profile(username):
    user_doc = users.find_one({"username": username})
    if not user_doc:
        abort(404)
    user_posts = list(posts.find({"user_id": user_doc["_id"]}).sort("created_at", -1))
    is_me = current_user.username == username
    return render_template("profile.html", profile_user=user_doc, posts=user_posts, is_me=is_me)

# ----------------------
# Serve uploads (optional explicit route)
# ----------------------
@app.route('/uploads/<path:filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

# ----------------------
# Main
# ----------------------
if __name__ == "__main__":
    # For production, use a real server (gunicorn/uwsgi) and set DEBUG=0
    app.run(debug=True)
