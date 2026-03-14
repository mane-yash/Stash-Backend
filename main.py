import os
import requests
import uuid
import json
import tempfile
import time
import random
import base64
from collections import deque
from pydantic import BaseModel
from google import genai
from fastapi import FastAPI, Request, HTTPException, Response, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

# Load variables from .env file securely
load_dotenv()

app = FastAPI(title="Stash WhatsApp Bot - WAHA Edition")

# Add CORS so your React frontend can talk to the backend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Store OTPs temporarily in memory
otp_store = {}
user_registration_state = {}

class OTPRequest(BaseModel):
    phone: str

class OTPVerify(BaseModel):
    phone: str
    otp: str

# ==========================================
# SECURE CREDENTIALS (Pulled from .env)
# ==========================================
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_BUCKET = "stash-files"
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

WAHA_URL = os.getenv("WAHA_URL")
WAHA_SESSION = "default"
BOT_PHONE_NUMBER = os.getenv("BOT_PHONE_NUMBER")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=GEMINI_API_KEY)

processed_message_ids = deque(maxlen=500)

# ==========================================
# 1. CORE WHATSAPP FUNCTIONS
# ==========================================
def send_whatsapp_message(to_number: str, text_to_send: str):
    chat_id = f"{to_number}@c.us" if not to_number.endswith("@c.us") else to_number
    url = f"{WAHA_URL}/api/sendText"
    payload = {
        "chatId": chat_id, 
        "text": text_to_send, 
        "session": WAHA_SESSION
    }
    custom_headers = {
        "Content-Type": "application/json",
        "X-Api-Key": "stash-secret-key-123" 
    }
    try:
        res = requests.post(url, json=payload, headers=custom_headers)
        if res.status_code in [200, 201]:
            print(f"✅ Message sent to {to_number}")
        else:
            print(f"❌ WAHA Rejected it! Status: {res.status_code} | Reason: {res.text}")
    except Exception as e:
        print(f"❌ Network Error: {e}")

def send_whatsapp_media(to_number: str, media_url: str, file_name: str, caption: str):
    chat_id = f"{to_number}@c.us" if not to_number.endswith("@c.us") else to_number
    url = f"{WAHA_URL}/api/sendFile"
    payload = {
        "chatId": chat_id,
        "file": {"url": media_url},
        "caption": caption,
        "session": WAHA_SESSION
    }
    custom_headers = {
        "Content-Type": "application/json",
        "X-Api-Key": "stash-secret-key-123"
    }
    requests.post(url, json=payload, headers=custom_headers)

def send_whatsapp_interactive(to_number: str, text: str, buttons: list):
    menu_text = text + "\n\n*Reply with one of the exact commands below:*\n"
    for b in buttons:
        menu_text += f"👉 /{b['id']}\n"
    send_whatsapp_message(to_number, menu_text)

# ==========================================
# 2. SUPABASE DATABASE FUNCTIONS
# ==========================================
def get_user(phone: str):
    url = f"{SUPABASE_URL}/rest/v1/users?phone_number=eq.{phone}&select=*"
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    try:
        res = requests.get(url, headers=headers)
        if res.status_code == 200 and len(res.json()) > 0:
            return res.json()[0]
    except Exception:
        pass
    return None

def register_user(phone: str, name: str = None):
    url = f"{SUPABASE_URL}/rest/v1/users"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates"
    }
    data = {"phone_number": phone}
    if name:
        data["name"] = name
    try:
        requests.post(url, headers=headers, json=data)
    except Exception as e:
        print(f"Error saving user to DB: {e}")

def upload_to_supabase_storage(file_bytes: bytes, file_name: str, mime_type: str):
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{file_name}"
    headers = {
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": mime_type,
        "x-upsert": "true"
    }
    res = requests.post(url, headers=headers, data=file_bytes)
    if res.status_code in [200, 201]:
        return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/{file_name}"
    return None

def save_to_supabase_db(phone: str, file_url: str, file_name: str, subject: str, shared_by: str = None):
    url = f"{SUPABASE_URL}/rest/v1/files"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal"
    }
    data = {
        "phone_number": phone,
        "file_url": file_url,
        "file_name": file_name,
        "subject": subject
    }
    if shared_by:
        data["shared_by"] = shared_by
    requests.post(url, headers=headers, json=data)

def search_supabase_db(phone: str, query: str):
    url = f"{SUPABASE_URL}/rest/v1/files"
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    params = {
        "select": "file_name,file_url,subject,shared_by",
        "phone_number": f"eq.{phone}",
        "limit": "5",
        "or": f"(subject.ilike.*{query}*,shared_by.ilike.*{query}*)"
    }
    try:
        res = requests.get(url, headers=headers, params=params)
        if res.status_code == 200:
            return res.json()
    except Exception:
        pass
    return []

def create_pending_share(sender_phone: str, file_url: str, file_name: str, subject: str):
    share_id = uuid.uuid4().hex[:8]
    url = f"{SUPABASE_URL}/rest/v1/pending_shares"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json"
    }
    data = {
        "share_id": share_id,
        "sender_phone": sender_phone,
        "file_url": file_url,
        "file_name": file_name,
        "subject": subject
    }
    requests.post(url, headers=headers, json=data)
    return share_id

def get_pending_share(share_id: str):
    url = f"{SUPABASE_URL}/rest/v1/pending_shares?share_id=eq.{share_id}&select=*"
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    res = requests.get(url, headers=headers)
    if res.status_code == 200 and len(res.json()) > 0:
        return res.json()[0]
    return None

def check_friendship_status(user_phone: str, friend_phone: str):
    url = f"{SUPABASE_URL}/rest/v1/friendships?user_phone=eq.{user_phone}&friend_phone=eq.{friend_phone}&select=status"
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    res = requests.get(url, headers=headers)
    if res.status_code == 200 and len(res.json()) > 0:
        return res.json()[0].get("status")
    return None

def update_friendship_status(user_phone: str, friend_phone: str, status: str):
    url = f"{SUPABASE_URL}/rest/v1/friendships"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates"
    }
    data = {
        "user_phone": user_phone,
        "friend_phone": friend_phone,
        "status": status
    }
    requests.post(url, headers=headers, json=data)

# ==========================================
# 3. AI FUNCTIONS
# ==========================================
def extract_metadata_with_gemini(file_bytes: bytes, file_name: str, mime_type: str, caption: str = ""):
    if not file_bytes:
        return {"subject": "Uncategorized", "topic": "General"}
    prompt = f"""You are an AI assistant for students. Analyze the attached study document/image. 
    Identify the academic 'subject' (e.g., Physics) and 'topic' (e.g., Thermodynamics).
    User's optional caption: "{caption}"
    Respond ONLY with valid JSON. Format exactly like this: {{"subject": "Physics", "topic": "Thermodynamics"}}
    """
    try:
        ext = file_name.split('.')[-1]
        with tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}") as temp_file:
            temp_file.write(file_bytes)
            temp_path = temp_file.name

        uploaded_file = client.files.upload(file=temp_path, config={'mime_type': mime_type})
        while uploaded_file.state.name == "PROCESSING":
            time.sleep(3)
            uploaded_file = client.files.get(name=uploaded_file.name)

        if uploaded_file.state.name == "FAILED":
            os.remove(temp_path)
            return {"subject": "Uncategorized", "topic": "General"}

        response = client.models.generate_content(model='gemini-2.5-flash', contents=[prompt, uploaded_file])
        client.files.delete(name=uploaded_file.name)
        os.remove(temp_path)

        clean_text = response.text.replace("```json", "").replace("```", "").strip()
        return json.loads(clean_text)
    except Exception as e:
        print(f"🚨 AI ERROR IN METADATA: {e}") 
        return {"subject": "Uncategorized", "topic": "General"}

def analyze_text_intent(text: str):
    prompt = f"""You are 'Stash', a helpful AI study assistant on WhatsApp. Analyze this user's message: "{text}"
    1. Determine if the user is asking you to retrieve/search for notes.
    2. If YES: Set "is_search" to true, and extract the main subject/topic as "query" (1-2 words).
    3. If NO: Set "is_search" to false, and provide a friendly conversational "reply".
    Respond ONLY with valid JSON. Example: {{"is_search": true, "query": "Physics"}}
    """
    try:
        response = client.models.generate_content(model='gemini-2.5-flash', contents=prompt)
        clean_text = response.text.replace("```json", "").replace("```", "").strip()
        return json.loads(clean_text)
    except Exception as e:
        print(f"🚨 AI ERROR IN INTENT: {e}")
        return {
            "is_search": False,
            "reply": "I'm having trouble understanding. Try asking for a specific subject!"
        }

# ==========================================
# 4. BACKGROUND TASKS
# ==========================================
def process_text_command(sender_phone: str, message_text: str):
    try:
        user_data = get_user(sender_phone)

        # ONBOARDING: Waiting for their name
        if user_registration_state.get(sender_phone) == "awaiting_name":
            name = message_text.strip()
            register_user(sender_phone, name)
            del user_registration_state[sender_phone]
            send_whatsapp_message(
                sender_phone,
                f"Nice to meet you, {name}! 🎉 Your account is all set. You can now send me study materials to stash!"
            )
            return

        # ONBOARDING: Trigger registration if missing name
        if not user_data or not user_data.get("name"):
            user_registration_state[sender_phone] = "awaiting_name"
            send_whatsapp_message(
                sender_phone,
                "👋 Welcome to Stash, your AI study assistant! \n\nTo get started, what should I call you? (Reply with your first name)"
            )
            return

        text_lower = message_text.lower()

        # SEARCH
        if text_lower.startswith("/stash"):
            query_topic = message_text[6:].strip()
            is_search = True
            reply_msg = ""
        else:
            intent = analyze_text_intent(message_text)
            is_search = intent.get("is_search", False)
            query_topic = intent.get("query", "")
            reply_msg = intent.get("reply", "I didn't quite catch that.")

        if is_search and query_topic:
            send_whatsapp_message(sender_phone, f"Stash: Looking for '{query_topic}' notes now...")
            results = search_supabase_db(sender_phone, query_topic)

            if results:
                send_whatsapp_message(sender_phone, f"🔍 Found {len(results)} file(s). Sending them over...")
                for r in results:
                    caption = f"📚 Subject: {r.get('subject', 'Document')}\n📝 Match: {query_topic}"
                    send_whatsapp_media(sender_phone, r.get('file_url'), r.get('file_name', 'document.pdf'), caption)
            else:
                send_whatsapp_message(sender_phone, f"❌ I couldn't find any files matching '{query_topic}'.")
        else:
            send_whatsapp_message(sender_phone, f"Stash: {reply_msg}")

    except Exception as e:
        send_whatsapp_message(sender_phone, f"⚠️ Backend Crash Error: {str(e)}")

def process_media_file(sender_phone: str, message_id: str, caption: str, media_url: str, mime_type: str):
    user_data = get_user(sender_phone)
    if not user_data or not user_data.get("name"):
        user_registration_state[sender_phone] = "awaiting_name"
        send_whatsapp_message(
            sender_phone,
            "👋 Welcome to Stash! To save this file, what should I call you? (Reply with your first name)"
        )
        return

    if not media_url:
        send_whatsapp_message(sender_phone, "❌ Error: WhatsApp didn't provide a file link.")
        return

    # THE FIX 1: Solid translation of localhost to public Render URL
    public_download_url = media_url.replace("http://localhost:10000", WAHA_URL)

    custom_headers = {
        "X-Api-Key": "stash-secret-key-123"
    }
    res = requests.get(public_download_url, headers=custom_headers)

    if res.status_code != 200:
        send_whatsapp_message(sender_phone, f"❌ Failed to download the file from WAHA. Code: {res.status_code}")
        return

    file_bytes = res.content
    unique_id = uuid.uuid4().hex[:8]
    ext = mime_type.split("/")[-1] if "/" in mime_type else "bin"
    msg_type = "image" if "image" in mime_type else "document"
    file_name = f"{msg_type}-{unique_id}.{ext}"

    if len(file_bytes) / (1024 * 1024) >= 49.5:
        send_whatsapp_message(sender_phone, "❌ This file is too large! Please send a file under 50MB.")
        return

    # Send a quick loading message so you know AI is thinking
    send_whatsapp_message(sender_phone, "🤖 Scanning document...")

    metadata = extract_metadata_with_gemini(file_bytes, file_name, mime_type, caption)
    subject = metadata.get("subject", "Uncategorized")

    # Just to confirm AI worked before uploading
    print(f"🧠 AI Extracted Subject: {subject}")

    public_link = upload_to_supabase_storage(file_bytes, file_name, mime_type)
    if not public_link:
        send_whatsapp_message(sender_phone, "❌ Failed to upload file to Storage.")
        return

    save_to_supabase_db(sender_phone, public_link, file_name, subject)
    send_whatsapp_message(sender_phone, f"✅ Successfully Stashed and Scanned!\n📚 Subject: {subject}")


# ==========================================
# API ENDPOINTS
# ==========================================
@app.post("/api/send-otp")
async def send_otp(req: OTPRequest):
    phone = req.phone.replace("+", "").replace(" ", "")
    otp = str(random.randint(100000, 999999))
    otp_store[phone] = otp

    msg = f"🔐 Your Stash login code is: *{otp}*\n\nDo not share this code with anyone."
    send_whatsapp_message(phone, msg)
    return {"success": True, "message": "OTP sent via WhatsApp"}

@app.post("/api/verify-otp")
async def verify_otp(req: OTPVerify):
    phone = req.phone.replace("+", "").replace(" ", "")
    if otp_store.get(phone) == req.otp:
        del otp_store[phone]
        return {"success": True}
    return {"success": False, "message": "Invalid OTP code"}

@app.get("/")
@app.head("/")
async def root():
    return {"status": "Stash server is running!"}

@app.get("/webhook")
async def verify_webhook():
    return Response(content="Webhook is active", media_type="text/plain")

@app.post("/webhook")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    try:
        body = await request.json()
    except Exception:
        return Response(content="success", status_code=200)

    event = body.get("event")
    if event != "message":
        return Response(content="success", status_code=200)

    payload = body.get("payload", {})
    id_message = payload.get("id")

    if not id_message or id_message in processed_message_ids:
        return Response(content="success", status_code=200)

    processed_message_ids.append(id_message)

    raw_from = payload.get("from", "")
    alt_from = payload.get("_data", {}).get("key", {}).get("remoteJidAlt", "")
    sender_phone = alt_from.split("@")[0] if alt_from else raw_from.split("@")[0]

    if "@g.us" in raw_from or "@g.us" in alt_from:
        return Response(content="success", status_code=200)

    has_media = payload.get("hasMedia", False)
    text = payload.get("body") or ""

    if has_media:
        caption = text.strip() if text else ""
        media_info = payload.get("media", {})
        media_url = media_info.get("url", "")
        mime_type = media_info.get("mimetype", "image/jpeg")

        print(f"📎 Media received from {sender_phone} (URL: {media_url})")
        background_tasks.add_task(process_media_file, sender_phone, id_message, caption, media_url, mime_type)

    elif text:
        print(f"📩 Text received from {sender_phone}: {text}")
        background_tasks.add_task(process_text_command, sender_phone, text.strip())

    return Response(content="success", status_code=200)

# ==========================================
# SERVER LAUNCHER
# ==========================================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)