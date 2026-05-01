import gspread
from oauth2client.service_account import ServiceAccountCredentials

scope = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive"
]

creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
client = gspread.authorize(creds)

sheet = client.open("Gym CRM").sheet1

sheet.append_row(["Test User", "9999999999", "123 Fitness Ave, NY", "Weight Loss"])

print("Data added successfully!")