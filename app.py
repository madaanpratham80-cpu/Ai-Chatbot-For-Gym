import os
import json
import gspread
from flask import Flask, request, jsonify
from groq import Groq
from oauth2client.service_account import ServiceAccountCredentials
from datetime import datetime
from dotenv import load_dotenv

# Load sensitive keys from .env
load_dotenv()
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

app = Flask(__name__)
client = Groq(api_key=GROQ_API_KEY)

# Load Client Configuration
def load_config():
    with open("config.json", "r") as f:
        return json.load(f)

CONFIG = load_config()
BUSINESS_NAME = CONFIG.get("business_name", "The Business")
SPREADSHEET_NAME = CONFIG.get("spreadsheet_name", "CRM")
AI_MODEL = CONFIG.get("model", "meta-llama/llama-4-scout-17b-16e-instruct")
STEPS = CONFIG.get("steps", [])
STEP_IDS = [s["id"] for s in STEPS]

# In-memory session store
sessions = {}

def get_ai_closing_message(collected_data):
    """Generate a custom closing message based on collected data."""
    try:
        summary = ", ".join([f"{k}: {v}" for k, v in collected_data.items()])
        response = client.chat.completions.create(
            model=AI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": CONFIG.get("system_prompt", "You are a helpful assistant.")
                },
                {
                    "role": "user",
                    "content": f"The user has provided the following details: {summary}. Please give a short, warm closing message."
                }
            ]
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"Groq API Error: {e}")
        return f"Thank you! We've received your details and the {BUSINESS_NAME} team will contact you shortly."

def save_to_sheet(data_dict):
    """Saves the dynamic data dictionary to Google Sheets."""
    try:
        scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
        creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
        gspread_client = gspread.authorize(creds)
        sheet = gspread_client.open(SPREADSHEET_NAME).sheet1
        
        # Prepare the row: Match order of STEP_IDS + Timestamp
        row = [data_dict.get(step_id, "N/A") for step_id in STEP_IDS]
        row.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        
        sheet.append_row(row)
        print(f"Data saved for {data_dict.get('name', 'Unknown user')}")
    except Exception as e:
        print(f"Sheet Error: {e}")

@app.route('/webhook', methods=['POST'])
def webhook():
    data = request.json
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON"}), 400

    user_id = data.get("user_id", "default_test_user")
    user_msg = str(data.get("message", "")).strip()

    # Initialize new session
    if user_id not in sessions:
        sessions[user_id] = {"step_index": 0, "data": {}}
        return jsonify({"reply": STEPS[0]["question"]})

    session = sessions[user_id]
    step_index = session["step_index"]

    # Record answer for current step
    current_step_id = STEPS[step_index]["id"]
    session["data"][current_step_id] = user_msg

    # Move to next step
    next_step_index = step_index + 1

    if next_step_index < len(STEPS):
        session["step_index"] = next_step_index
        return jsonify({"reply": STEPS[next_step_index]["question"]})
    else:
        # Conversation Finished
        collected_data = session["data"]
        save_to_sheet(collected_data)
        
        reply = get_ai_closing_message(collected_data)
        
        # Clean up session
        del sessions[user_id]
        
        return jsonify({"reply": reply})

if __name__ == '__main__':
    # Reload config on every start to catch changes
    print(f"Starting bot for: {BUSINESS_NAME}")
    app.run(port=5000, debug=True)