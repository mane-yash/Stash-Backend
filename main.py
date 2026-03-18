import os
import requests
import uuid
import json
import tempfile
import time
import random
from collections import deque
from pydantic import BaseModel
from google import genai
from fastapi import FastAPI, Request, HTTPException, Response, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Stash WhatsApp Bot - Green API Edition")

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
# HARDCODED CREDENTIALS
# ==========================================
SUPABASE_URL = "https://rxswplmwcfqfblfylrmy.supabase.co"
SUPABASE_BUCKET = "stash-files"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InJ4c3dwbG13Y2ZxZmJsZnlscm15Iiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImlhdCI6MTc3MjUyNDQxOSwiZXhwIjoyMDg4MTAwNDE5fQ.Qp_D3j7dcSkCd5ZuxnYtEPQErhIW7ONsAcrlhH-Lgvw"

GREEN_API_INSTANCE_ID = "7107547834" 
GREEN_API_TOKEN = "982e042296b349028d50ea19ba914b9f5645fb466eb14ec683"
BOT_PHONE_NUMBER = "917499680499" 

GEMINI_API_KEY = "AIzaSyAOhRAXXr5Y7o_DS6-AuTGJPgfv9nxNO6k"
client = genai.Client(api_key=GEMINI_API_KEY)

processed_message_ids = deque(maxlen=500)


# ==========================================
# 1. CORE WHATSAPP FUNCTIONS 
# ==========================================
def send_whatsapp_message(to_number: str, text_to_send: str):
    chat_id = f"{to_number}@c.us" if not to_number.endswith("@c.us") else to_number
    url = f"https://api.green-api.com/waInstance{GREEN_API_INSTANCE_ID}/sendMessage/{GREEN_API_TOKEN}"
    payload = {"chatId": chat_id, "message": text_to_send}
    requests.post(url, json=payload)

def send_whatsapp_media(to_number: str, media_url: str, file_name: str, caption: str):
    chat_id = f"{to_number}@c.us" if not to_number.endswith("@c.us") else to_number
    url = f"https://api.green-api.com/waInstance{GREEN_API_INSTANCE_ID}/sendFileByUrl/{GREEN_API_TOKEN}"
    payload = {
        "chatId": chat_id,
        "urlFile": media_url,
        "fileName": file_name,
        "caption": caption
    }
    requests.post(url, json=payload)

def send_whatsapp_interactive(to_number: str, text: str, buttons: list):
    menu_text = text + "\n\n*Reply with one of the exact commands below:*\n"
    for b in buttons:
        menu_text += f"👉 /{b['id']}\n"
    send_whatsapp_message(to_number, menu_text)

def download_green_api_media(download_url: str):
    response = requests.get(download_url)
    if response.status_code == 200:
        return response.content
    return None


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
    headers = {"Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": mime_type, "x-upsert": "true"}
    res = requests.post(url, headers=headers, data=file_bytes)
    if res.status_code in [200, 201]:
        return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/{file_name}"
    return None

# 🛑 UPDATED: Now requires and saves the topic to the database
def save_to_supabase_db(phone: str, file_url: str, file_name: str, subject: str, topic: str = "General", shared_by: str = None):
    url = f"{SUPABASE_URL}/rest/v1/files"
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json", "Prefer": "return=minimal"}
    data = {
        "phone_number": phone, 
        "file_url": file_url, 
        "file_name": file_name, 
        "subject": subject,
        "topic": topic
    }
    if shared_by:
        data["shared_by"] = shared_by
    requests.post(url, headers=headers, json=data)

def search_supabase_db(phone: str, query: str):
    url = f"{SUPABASE_URL}/rest/v1/files"
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    params = {
        "select": "file_name,file_url,subject,topic,shared_by", 
        "phone_number": f"eq.{phone}", 
        "limit": "5",
        "or": f"(subject.ilike.*{query}*,topic.ilike.*{query}*,shared_by.ilike.*{query}*)" 
    }
    try:
        res = requests.get(url, headers=headers, params=params)
        if res.status_code == 200:
            return res.json()
    except Exception:
        pass
    return []

def create_pending_share(sender_phone: str, file_url: str, file_name: str, subject: str, topic: str = "General"):
            share_id = uuid.uuid4().hex[:8]
            url = f"{SUPABASE_URL}/rest/v1/pending_shares"
            headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}
            data = {"share_id": share_id, "sender_phone": sender_phone, "file_url": file_url, "file_name": file_name, "subject": subject, "topic": topic}

            res = requests.post(url, headers=headers, json=data)

            # ADDED THIS: Print any database errors to the Replit console!
            if res.status_code not in [200, 201]:
                print(f"⚠️ ERROR SAVING SHARE LINK: {res.text}")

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
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"}
    data = {"user_phone": user_phone, "friend_phone": friend_phone, "status": status}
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
    except Exception:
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
    except Exception:
        return {"is_search": False, "reply": "I'm having trouble understanding. Try asking for a specific subject!"}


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
            send_whatsapp_message(sender_phone, f"Nice to meet you, {name}! 🎉 Your account is all set. You can now send me study materials to stash!")

            # Process pending invite if they had one
            pending_invite = user_registration_state.get(f"{sender_phone}_pending_invite")
            if pending_invite:
                del user_registration_state[f"{sender_phone}_pending_invite"]
                process_text_command(sender_phone, pending_invite)
            return

        # ONBOARDING: Trigger registration if missing name
        if not user_data or not user_data.get("name"):
            if message_text.startswith("/accept_share_"):
                user_registration_state[f"{sender_phone}_pending_invite"] = message_text

            user_registration_state[sender_phone] = "awaiting_name"
            send_whatsapp_message(sender_phone, "👋 Welcome to Stash, your AI study assistant! \n\nTo get started, what should I call you? (Reply with your first name)")
            return

        sender_name = user_data.get("name", "Your friend")
        text_lower = message_text.lower()

        # SHARE LINK ACCEPTANCE
        if message_text.startswith("/accept_share_"):
            share_id = message_text.replace("/accept_share_", "").strip()
            share = get_pending_share(share_id)

            if not share:
                send_whatsapp_message(sender_phone, "❌ Invalid or expired share link.")
                return

            original_sender = share.get("sender_phone")
            original_user = get_user(original_sender)
            original_name = original_user.get("name", "A friend") if original_user else "A friend"

            if original_sender == sender_phone:
                send_whatsapp_message(sender_phone, "😅 You can't accept your own share link!")
                return

            status = check_friendship_status(sender_phone, original_sender)

            if status == "blocked":
                return 

            elif status == "auto_accept":
                send_whatsapp_message(sender_phone, f"📥 Auto-accepting shared notes from {original_name}...")
                send_whatsapp_media(sender_phone, share["file_url"], share["file_name"], f"Shared Subject: {share['subject']}\n📌 Topic: {share.get('topic', 'General')}")
                save_to_supabase_db(sender_phone, share["file_url"], share["file_name"], share["subject"], share.get("topic", "General"), shared_by=original_sender)
                send_whatsapp_message(original_sender, f"✅ {sender_name} auto-received your notes!")

            else:
                buttons = [
                    {"id": f"ACCEPT_AUTO_{share_id}", "title": "Accept & Connect"},
                    {"id": f"ACCEPT_ONCE_{share_id}", "title": "Accept Once"},
                    {"id": f"BLOCK_{share_id}", "title": "Block User"}
                ]
                send_whatsapp_interactive(sender_phone, f"📬 {original_name} wants to share a *{share['subject']}* document with you! What would you like to do?", buttons)
            return

        # INTERACTIVE BUTTON PROCESSING
        if message_text.startswith("/ACCEPT_") or message_text.startswith("/BLOCK_"):
            parts = message_text.split("_")
            action = "_".join(parts[:-1]).replace("/", "") 
            share_id = parts[-1]

            share = get_pending_share(share_id)
            if not share:
                send_whatsapp_message(sender_phone, "❌ This share link is invalid.")
                return

            original_sender = share.get("sender_phone")
            original_user = get_user(original_sender)
            original_name = original_user.get("name", "Your friend") if original_user else "Your friend"

            if action == "ACCEPT_AUTO":
                update_friendship_status(sender_phone, original_sender, "auto_accept")
                send_whatsapp_message(sender_phone, f"✅ You are now connected! Future files from {original_name} will push directly to your Stash.")
                send_whatsapp_media(sender_phone, share["file_url"], share["file_name"], f"Shared Subject: {share['subject']}\n📌 Topic: {share.get('topic', 'General')}")
                save_to_supabase_db(sender_phone, share["file_url"], share["file_name"], share["subject"], share.get("topic", "General"), shared_by=original_sender)
                send_whatsapp_message(original_sender, f"✅ {sender_name} accepted your notes and connected with you!")

            elif action == "ACCEPT_ONCE":
                send_whatsapp_media(sender_phone, share["file_url"], share["file_name"], f"Shared Subject: {share['subject']}\n📌 Topic: {share.get('topic', 'General')}")
                save_to_supabase_db(sender_phone, share["file_url"], share["file_name"], share["subject"], share.get("topic", "General"), shared_by=original_sender)
                send_whatsapp_message(original_sender, f"✅ {sender_name} accepted your notes this time.")

            elif action == "BLOCK":
                update_friendship_status(sender_phone, original_sender, "blocked")
                send_whatsapp_message(sender_phone, f"🚫 You have blocked notes from {original_name}.")
            return

        # TEXT MANUAL SHARE
        if text_lower.startswith("/share ") and " to " in text_lower:
            clean_cmd = text_lower.replace("/share ", "", 1)
            parts = clean_cmd.split(" to ")

            if len(parts) >= 2:
                query_topic = parts[0].strip()
                friend_phone = parts[1].strip().replace("+", "").replace(" ", "")

                if check_friendship_status(friend_phone, sender_phone) == "blocked":
                    send_whatsapp_message(sender_phone, "❌ You cannot share files with this user.")
                    return

                send_whatsapp_message(sender_phone, f"Searching for '{query_topic}' to share...")
                results = search_supabase_db(sender_phone, query_topic)

                if not results:
                    send_whatsapp_message(sender_phone, f"❌ You don't have any notes for '{query_topic}'.")
                    return

                top_file = results[0]
                friend_status = check_friendship_status(friend_phone, sender_phone)
                friend_user = get_user(friend_phone)

                if friend_status == "auto_accept" and friend_user:
                    save_to_supabase_db(friend_phone, top_file['file_url'], top_file['file_name'], top_file['subject'], top_file.get('topic', 'General'), shared_by=sender_phone)
                    notify_msg = f"📬 Hey {friend_user.get('name', '')}! {sender_name} just pushed a *{top_file['subject']}* document directly into your Stash!"
                    send_whatsapp_message(friend_phone, notify_msg)
                    send_whatsapp_message(sender_phone, f"✅ Successfully pushed to {friend_user.get('name', friend_phone)}!")
                else:
                    share_id = create_pending_share(sender_phone, top_file['file_url'], top_file['file_name'], top_file['subject'], top_file.get('topic', 'General'))
                    share_text = f"Hey! I'm sharing my {top_file['subject']} notes with you via Stash. Click to open them: https://wa.me/{BOT_PHONE_NUMBER}?text=/accept_share_{share_id}"

                    if not friend_user:
                        send_whatsapp_message(sender_phone, f"⚠️ This number isn't on Stash yet! Forward them this invite link to send the file:\n\n{share_text}")
                    else:
                        send_whatsapp_message(sender_phone, f"⚠️ You aren't connected with {friend_user.get('name', friend_phone)} yet! Forward them this link so they can accept it:\n\n{share_text}")
            return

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
                    shared_name_text = ""
                    if r.get('shared_by'):
                        sender_user = get_user(r.get('shared_by'))
                        s_name = sender_user.get('name', r.get('shared_by')) if sender_user else r.get('shared_by')
                        shared_name_text = f" (From {s_name})"

                    caption = f"📚 Subject: {r.get('subject', 'Document')}{shared_name_text}\n📌 Topic: {r.get('topic', 'General')}\n📝 Match: {query_topic}"
                    send_whatsapp_media(sender_phone, r.get('file_url'), r.get('file_name', 'document.pdf'), caption)
            else:
                send_whatsapp_message(sender_phone, f"❌ I couldn't find any files matching '{query_topic}'.")
        else:
            send_whatsapp_message(sender_phone, f"Stash: {reply_msg}")

    except Exception as e:
        send_whatsapp_message(sender_phone, f"⚠️ Backend Crash Error: {str(e)}\n(Did you create the 'name' column in the users table?)")

def process_media_file(sender_phone: str, download_url: str, mime_type: str, caption: str):
    # Enforce Onboarding for media senders too!
    user_data = get_user(sender_phone)
    if not user_data or not user_data.get("name"):
        user_registration_state[sender_phone] = "awaiting_name"
        send_whatsapp_message(sender_phone, "👋 Welcome to Stash! To save this file, what should I call you? (Reply with your first name)")
        return

    file_bytes = download_green_api_media(download_url)
    if not file_bytes:
        send_whatsapp_message(sender_phone, "❌ Failed to download the file.")
        return

    unique_id = uuid.uuid4().hex[:8]
    ext = mime_type.split("/")[-1]
    msg_type = "image" if "image" in mime_type else "document"
    file_name = f"{msg_type}-{unique_id}.{ext}"

    if len(file_bytes) / (1024 * 1024) >= 49.5: 
        send_whatsapp_message(sender_phone, "❌ This file is too large! Please send a file under 50MB.")
        return

    metadata = extract_metadata_with_gemini(file_bytes, file_name, mime_type, caption)
    subject = metadata.get("subject", "Uncategorized")
    topic = metadata.get("topic", "General") # 🛑 EXTRACTING THE TOPIC

    public_link = upload_to_supabase_storage(file_bytes, file_name, mime_type)
    if not public_link:
        send_whatsapp_message(sender_phone, "❌ Failed to upload file to Storage.")
        return

    # 🛑 SAVING BOTH SUBJECT AND TOPIC TO SUPABASE
    save_to_supabase_db(sender_phone, public_link, file_name, subject, topic)

    caption_lower = (caption or "").lower().strip()

    # THE MAGIC "SHARE THIS" LOGIC
    if caption_lower.startswith("/share this to "):
        friend_phone = caption_lower.replace("/share this to ", "").strip().replace("+", "").replace(" ", "")
        send_whatsapp_message(sender_phone, f"✅ Successfully Stashed as '{subject}'!")

        # Trigger the normal share logic so it decides to push OR send an invite link
        process_text_command(sender_phone, f"/share {subject} to {friend_phone}")

    elif caption_lower.startswith("/"):
        send_whatsapp_message(sender_phone, f"✅ Successfully Stashed as '{subject}'!")
        process_text_command(sender_phone, caption_lower)

    else:
        # 🛑 UPDATED THE WHATSAPP REPLY TO SHOW BOTH!
        send_whatsapp_message(sender_phone, f"✅ Successfully Stashed and Scanned!\n📚 Subject: {subject}\n📌 Topic: {topic}")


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

    webhook_type = body.get("typeWebhook")
    if webhook_type != "incomingMessageReceived":
        return Response(content="success", status_code=200)

    id_message = body.get("idMessage")
    if not id_message or id_message in processed_message_ids:
        return Response(content="success", status_code=200)
    processed_message_ids.append(id_message)

    sender_data = body.get("senderData", {})
    sender_phone = sender_data.get("sender", "").replace("@c.us", "")

    msg_data = body.get("messageData", {})
    msg_type = msg_data.get("typeMessage")

    if not sender_phone or not msg_type: 
        return Response(content="success", status_code=200)

    if msg_type in ["textMessage", "extendedTextMessage"]:
        if msg_type == "textMessage":
            text = (msg_data.get("textMessageData", {}).get("textMessage") or "").strip()
        else:
            text = (msg_data.get("extendedTextMessageData", {}).get("text") or "").strip()

        if text:
            background_tasks.add_task(process_text_command, sender_phone, text)

    elif msg_type in ["imageMessage", "documentMessage"]:
        file_data = msg_data.get("fileMessageData", {})
        download_url = file_data.get("downloadUrl")
        caption = (file_data.get("caption") or "").strip()
        mime_type = file_data.get("mimeType", "")

        if download_url:
            background_tasks.add_task(process_media_file, sender_phone, download_url, mime_type, caption)

    return Response(content="success", status_code=200)

if __name__ == "__main__":
    import uvicorn
    import os
    # Let Replit pick the port, or default to 3000
    port = int(os.environ.get("PORT", 3000))
    uvicorn.run(app, host="0.0.0.0", port=port)